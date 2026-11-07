"""브릿지 자동 실행(launch.py)·client 연결 실패 봉투 테스트 — FreeCAD 없이 돈다 (M17).

    cd bridge && uv run python -m unittest discover -s ../tests/bridge -v

실제 프로세스 목록·실행 파일 탐색·소켓은 전부 모킹한다.
"""

import json
import os
import socket
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from cadxray import client, launch

FAKE_EXE = r"C:\FC\bin\freecad.exe"
FAKE_INFO = {"version": "1.1.3", "user_app_data": r"C:\U\FreeCAD\v1-1" + "\\", "console": None}


def _reset():
    launch._config.update({"mode": None, "exe": None, "startup_timeout": None})
    launch._info_cache.clear()
    launch._launching = False
    for k in ("CADXRAY_LAUNCH", "CADXRAY_FREECAD_EXE", "CADXRAY_STARTUP_TIMEOUT"):
        os.environ.pop(k, None)


class FakeProc:
    def __init__(self, rc=None):
        self.pid = 123
        self._rc = rc

    def poll(self):
        return self._rc


class Base(unittest.TestCase):
    """기본 상황: FreeCAD 꺼짐, 실행 파일 하나, 애드온 있음, Auto Start 켜짐."""

    def setUp(self):
        _reset()
        self.addCleanup(_reset)
        for target, kw in (
            ("process_running", {"return_value": False}),
            ("find_candidates", {"return_value": [FAKE_EXE]}),
            ("exe_info", {"return_value": dict(FAKE_INFO)}),
            ("addon_present", {"return_value": (True, r"C:\U\FreeCAD\v1-1\Mod\cadxray")}),
            ("autostart_enabled", {"return_value": True}),
        ):
            p = mock.patch.object(launch, target, **kw)
            p.start()
            self.addCleanup(p.stop)


class AssessTests(Base):
    def test_ask_default_can_launch(self):
        b = launch.assess("refused")
        self.assertEqual(b["mode"], "ask")
        self.assertTrue(b["can_launch"])
        self.assertEqual(b["grade"], "ok")
        self.assertEqual(b["reasons"], [])
        self.assertEqual(b["exe"], FAKE_EXE)
        self.assertEqual(b["freecad_version"], "1.1.3")
        self.assertIn("launch_freecad", b["how"])

    def test_mode_off_no_probe(self):
        os.environ["CADXRAY_LAUNCH"] = "off"
        b = launch.assess("refused")
        self.assertFalse(b["can_launch"])
        self.assertEqual(b["reasons"], [])
        self.assertIn("off", b["how"])
        launch.process_running.assert_not_called()

    def test_bad_env_mode_falls_back_to_ask(self):
        os.environ["CADXRAY_LAUNCH"] = "maybe"
        self.assertEqual(launch.mode(), "ask")

    def test_configure_overrides_env(self):
        os.environ["CADXRAY_LAUNCH"] = "on"
        launch.configure(mode="off", startup_timeout=5)
        self.assertEqual(launch.mode(), "off")
        self.assertEqual(launch.startup_timeout(), 5.0)

    def test_process_running_is_deny(self):
        launch.process_running.return_value = True
        b = launch.assess("refused")
        self.assertEqual(b["grade"], "deny")
        self.assertFalse(b["can_launch"])
        self.assertEqual(b["reasons"][0]["code"], "process_exists_port_closed")
        self.assertIn("Start Server", b["reasons"][0]["message"])

    def test_exe_not_found_is_deny(self):
        launch.find_candidates.return_value = []
        b = launch.assess("refused")
        self.assertEqual(b["grade"], "deny")
        self.assertEqual([r["code"] for r in b["reasons"]], ["exe_not_found"])
        self.assertIn("CADXRAY_FREECAD_EXE", b["reasons"][0]["message"])

    def test_two_installs_is_warn_without_exe(self):
        launch.find_candidates.return_value = [FAKE_EXE, r"C:\FC10\bin\freecad.exe"]
        b = launch.assess("refused")
        self.assertEqual(b["grade"], "warn")
        self.assertTrue(b["can_launch"])
        self.assertIsNone(b["exe"])
        self.assertEqual(b["reasons"][0]["code"], "exe_ambiguous")
        self.assertIn("exe=", b["how"])

    def test_explicit_missing_exe_is_deny(self):
        b = launch.assess("refused", exe=r"C:\nowhere\freecad.exe")
        self.assertEqual(b["reasons"][0]["code"], "exe_not_found")
        self.assertEqual(b["grade"], "deny")

    def test_addon_missing_is_deny(self):
        launch.addon_present.return_value = (False, r"C:\U\FreeCAD\v1-1\Mod")
        b = launch.assess("refused")
        self.assertEqual(b["grade"], "deny")
        self.assertEqual(b["reasons"][0]["code"], "addon_missing_in_exe")
        self.assertIn("cadxray install", b["reasons"][0]["message"])

    def test_autostart_off_is_warn(self):
        launch.autostart_enabled.return_value = False
        b = launch.assess("refused")
        self.assertEqual(b["grade"], "warn")
        self.assertTrue(b["can_launch"])
        self.assertEqual(b["reasons"][0]["code"], "autostart_off")

    def test_highest_grade_wins(self):
        launch.autostart_enabled.return_value = False
        launch.addon_present.return_value = (False, None)
        b = launch.assess("refused")
        self.assertEqual(b["grade"], "deny")
        self.assertEqual({r["code"] for r in b["reasons"]}, {"autostart_off", "addon_missing_in_exe"})

    def test_timeout_situation_is_deny(self):
        b = launch.assess("timeout", timeout=15)
        self.assertEqual(b["grade"], "deny")
        self.assertFalse(b["can_launch"])
        self.assertEqual(b["reasons"][0]["code"], "port_open_no_response")
        self.assertIn("15초", b["reasons"][0]["message"])


class ParsingTests(unittest.TestCase):
    def setUp(self):
        _reset()
        self.addCleanup(_reset)

    def test_dump_config(self):
        cfg = launch._parse_dump_config("AppHomePath=C:\\Program Files\\FreeCAD 1.1\\\nExeVersion=1.1.3\nRunMode=Exit\nUserAppData=C:\\U\\FreeCAD\\v1-1\\\n")
        self.assertEqual(cfg["ExeVersion"], "1.1.3")
        self.assertEqual(cfg["UserAppData"], "C:\\U\\FreeCAD\\v1-1\\")

    def test_autostart_from_user_cfg(self):
        off = ET.fromstring(
            '<FCParameters><FCParamGroup Name="Root"><FCParamGroup Name="BaseApp"><FCParamGroup Name="Preferences">'
            '<FCParamGroup Name="Mod"><FCParamGroup Name="CadXray"><FCBool Name="AutoStart" Value="0"/><FCInt Name="Port" Value="9877"/>'
            '</FCParamGroup></FCParamGroup></FCParamGroup></FCParamGroup></FCParamGroup></FCParameters>'
        )
        self.assertFalse(launch._autostart_from_tree(off))
        empty = ET.fromstring('<FCParameters><FCParamGroup Name="Mod"><FCParamGroup Name="CadXray"/></FCParamGroup></FCParameters>')
        self.assertTrue(launch._autostart_from_tree(empty))  # 항목 없음 = 기본 켜짐
        none = ET.fromstring('<FCParameters><FCParamGroup Name="Workbenches"><FCParamGroup Name="CadXrayWorkbench"/></FCParamGroup></FCParameters>')
        self.assertTrue(launch._autostart_from_tree(none))

    def test_autostart_reads_file(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "user.cfg"), "w", encoding="utf-8") as f:
                f.write('<FCParameters><FCParamGroup Name="CadXray"><FCBool Name="AutoStart" Value="0"/></FCParamGroup></FCParameters>')
            self.assertFalse(launch.autostart_enabled({"user_app_data": d}))
            self.assertIsNone(launch.autostart_enabled({"user_app_data": os.path.join(d, "nope")}))
            self.assertIsNone(launch.autostart_enabled({"user_app_data": None}))

    def test_addon_present_checks_mod_dir(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(launch.addon_present({"user_app_data": d}), (False, os.path.join(d, "Mod")))
            os.makedirs(os.path.join(d, "Mod", "cadxray"))
            ok, path = launch.addon_present({"user_app_data": d})
            self.assertTrue(ok)
            self.assertTrue(path.endswith("cadxray"))

    def test_find_candidates_with_configured_exe(self):
        with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as f:
            path = f.name
        try:
            launch.configure(exe=path)
            self.assertEqual(launch.find_candidates(), [path])
            launch.configure(exe=path + ".missing")
            self.assertEqual(launch.find_candidates(), [])
        finally:
            os.unlink(path)


class LaunchTests(Base):
    def setUp(self):
        super().setUp()
        self.spawn = mock.patch.object(launch, "_spawn", return_value=FakeProc()).start()
        self.addCleanup(mock.patch.stopall)
        self.ping = mock.patch.object(client, "call_raw", return_value={"ok": True, "data": {"freecad_version": "1.1.3", "documents": 0}}).start()

    def test_success(self):
        with mock.patch.object(launch, "port_open", side_effect=[False, True]):
            r = launch.launch()
        self.assertTrue(r["ok"], r)
        d = r["data"]
        self.assertTrue(d["launched"])
        self.assertTrue(d["addon_ready"])
        self.assertEqual(d["pid"], 123)
        self.assertEqual(d["exe"], FAKE_EXE)
        self.assertEqual(d["freecad_version"], "1.1.3")
        self.spawn.assert_called_once_with([FAKE_EXE])
        self.ping.assert_called_with("ping", timeout=15, allow_launch=False)

    def test_warn_reasons_become_warnings(self):
        launch.autostart_enabled.return_value = False
        with mock.patch.object(launch, "port_open", side_effect=[False, True]):
            r = launch.launch()
        self.assertTrue(r["ok"])
        self.assertIn("Auto Start", r["warnings"][0])

    def test_timeout_keeps_process(self):
        launch.configure(startup_timeout=0.6)
        with mock.patch.object(launch, "port_open", return_value=False):
            r = launch.launch()
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "launch_timeout")
        self.assertTrue(r["data"]["launched"])
        self.assertFalse(r["data"]["addon_ready"])
        self.assertIn("Auto Start", r["error"])

    def test_process_dies_early(self):
        self.spawn.return_value = FakeProc(rc=3)
        with mock.patch.object(launch, "port_open", return_value=False):
            r = launch.launch()
        self.assertEqual(r["error_code"], "launch_failed")
        self.assertEqual(r["data"]["exit_code"], 3)

    def test_already_running(self):
        with mock.patch.object(launch, "port_open", return_value=True):
            r = launch.launch()
        self.assertTrue(r["ok"])
        self.assertFalse(r["data"]["launched"])
        self.assertEqual(r["data"]["reason"], "already_running")
        self.spawn.assert_not_called()

    def test_port_open_but_no_response_is_busy(self):
        self.ping.return_value = {"ok": False, "error": "timeout"}
        with mock.patch.object(launch, "port_open", return_value=True):
            r = launch.launch()
        self.assertEqual(r["error_code"], "freecad_busy")
        self.assertEqual(r["launch"]["reasons"][0]["code"], "port_open_no_response")
        self.spawn.assert_not_called()

    def test_deny_does_not_spawn(self):
        launch.process_running.return_value = True
        with mock.patch.object(launch, "port_open", return_value=False):
            r = launch.launch()
        self.assertEqual(r["error_code"], "process_exists_port_closed")
        self.spawn.assert_not_called()

    def test_ambiguous_requires_exe(self):
        launch.find_candidates.return_value = [FAKE_EXE, r"C:\FC10\bin\freecad.exe"]
        with mock.patch.object(launch, "port_open", return_value=False):
            r = launch.launch()
        self.assertEqual(r["error_code"], "exe_ambiguous")
        self.spawn.assert_not_called()

    def test_explicit_exe_and_file(self):
        with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as f:
            exe = f.name
        with tempfile.NamedTemporaryFile(suffix=".FCStd", delete=False) as f:
            doc = f.name
        try:
            with mock.patch.object(launch, "port_open", side_effect=[False, True]):
                r = launch.launch(file=doc, exe=exe)
            self.assertTrue(r["ok"], r)
            cmd = self.spawn.call_args[0][0]
            self.assertEqual(cmd[0], exe)
            self.assertEqual(os.path.normcase(cmd[1]), os.path.normcase(os.path.abspath(doc)))
        finally:
            os.unlink(exe)
            os.unlink(doc)

    def test_missing_file(self):
        with mock.patch.object(launch, "port_open", return_value=False):
            r = launch.launch(file=r"C:\nowhere\x.FCStd")
        self.assertEqual(r["error_code"], "file_not_found")
        self.spawn.assert_not_called()

    def test_mode_off_disables_explicit_launch(self):
        os.environ["CADXRAY_LAUNCH"] = "off"
        with mock.patch.object(launch, "port_open", return_value=False):
            r = launch.launch()
        self.assertEqual(r["error_code"], "launch_disabled")
        self.spawn.assert_not_called()


class ClientEnvelopeTests(Base):
    """client.call_raw가 연결 실패 때 launch 블록을 붙이는지."""

    def _proxy(self, side_effect):
        p = mock.patch.object(client.xmlrpc.client, "ServerProxy")
        sp = p.start()
        self.addCleanup(p.stop)
        sp.return_value.call.side_effect = side_effect
        return sp.return_value.call

    def test_refused_attaches_launch(self):
        self._proxy(ConnectionRefusedError())
        r = client.call_raw("ping", timeout=5)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error_code"], "freecad_unreachable")
        self.assertTrue(r["launch"]["can_launch"])
        self.assertEqual(r["launch"]["exe"], FAKE_EXE)
        self.assertIn("연결할 수 없습니다", r["error"])

    def test_refused_without_launch_flag(self):
        self._proxy(ConnectionRefusedError())
        r = client.call_raw("ping", timeout=5, allow_launch=False)
        self.assertEqual(r["error_code"], "freecad_unreachable")
        self.assertNotIn("launch", r)

    def test_timeout_is_busy(self):
        self._proxy(socket.timeout())
        r = client.call_raw("ping", timeout=5)
        self.assertEqual(r["error_code"], "freecad_busy")
        self.assertEqual(r["launch"]["grade"], "deny")
        self.assertEqual(r["launch"]["reasons"][0]["code"], "port_open_no_response")

    def test_mode_on_launches_and_retries(self):
        os.environ["CADXRAY_LAUNCH"] = "on"
        call = self._proxy([ConnectionRefusedError(), json.dumps({"ok": True, "data": {"freecad_version": "1.1.3"}})])
        with mock.patch.object(launch, "launch", return_value={"ok": True, "data": {"launched": True, "pid": 1}}) as L:
            r = client.call_raw("ping", timeout=5)
        L.assert_called_once()
        self.assertTrue(r["ok"])
        self.assertEqual(r["auto_launched"]["pid"], 1)
        self.assertEqual(call.call_count, 2)

    def test_mode_on_warn_does_not_launch(self):
        os.environ["CADXRAY_LAUNCH"] = "on"
        launch.autostart_enabled.return_value = False
        self._proxy(ConnectionRefusedError())
        with mock.patch.object(launch, "launch") as L:
            r = client.call_raw("ping", timeout=5)
        L.assert_not_called()
        self.assertEqual(r["error_code"], "freecad_unreachable")
        self.assertEqual(r["launch"]["grade"], "warn")

    def test_mode_on_launch_failure_is_reported(self):
        os.environ["CADXRAY_LAUNCH"] = "on"
        self._proxy(ConnectionRefusedError())
        with mock.patch.object(launch, "launch", return_value={"ok": False, "error": "boom", "error_code": "launch_timeout"}):
            r = client.call_raw("ping", timeout=5)
        self.assertEqual(r["error_code"], "freecad_unreachable")
        self.assertEqual(r["launch"]["auto_launch_error"], "boom")

    def test_reentry_guard(self):
        self._proxy(ConnectionRefusedError())
        launch._launching = True
        r = client.call_raw("ping", timeout=5)
        self.assertEqual(r["error_code"], "freecad_unreachable")
        self.assertNotIn("launch", r)


if __name__ == "__main__":
    unittest.main()
