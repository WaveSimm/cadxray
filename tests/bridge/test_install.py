"""cadxray install / doctor 의 설치 대상 선택 테스트 — FreeCAD 없이, 임시 폴더에서만 돈다.

    cd bridge && uv run python -m unittest discover -s ../tests/bridge -v
"""

import argparse
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cadxray import cli


def _fake_src(root: Path, version: str) -> Path:
    src = root / "src"
    (src / "freecad" / "cadxray").mkdir(parents=True)
    (src / "freecad" / "cadxray" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (src / "package.xml").write_text(f"<package><version>{version}</version></package>", encoding="utf-8")
    (src / "LICENSE").write_text("x", encoding="utf-8")
    return src


def _run_install(src, cands, dest=None, dev=False):
    buf = io.StringIO()
    with mock.patch.object(cli, "mod_candidates", return_value=cands), \
         mock.patch.object(cli, "bundled_addon_dir", return_value=src), \
         mock.patch.object(cli, "repo_addon_dir", return_value=src), \
         contextlib.redirect_stdout(buf):
        code = cli.cmd_install(argparse.Namespace(dev=dev, dest=dest))
    return code, buf.getvalue()


class InstallTargets(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.base = self.root / "FreeCAD"
        self.src = _fake_src(self.root, "9.9.9")

    def tearDown(self):
        self._tmp.cleanup()

    def _mods(self, *names, make=True):
        out = []
        for n in names:
            p = (self.base / n / "Mod") if n else (self.base / "Mod")
            if make:
                p.mkdir(parents=True, exist_ok=True)
            out.append(p)
        return out

    def test_installs_into_every_versioned_folder(self):
        new, old = self._mods("v26-3", "v1-1")
        legacy = self._mods("")[0]                      # 버전 없는 Mod 는 버전별 폴더가 있으면 건드리지 않는다
        (old / "cadxray" / "freecad" / "cadxray").mkdir(parents=True)
        (old / "cadxray" / "freecad" / "cadxray" / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
        code, out = _run_install(self.src, [new, old, legacy])
        self.assertEqual(code, 0, out)
        for mod in (new, old):
            self.assertEqual(cli.addon_version(mod / "cadxray"), "9.9.9", out)
        self.assertFalse((legacy / "cadxray").exists())
        self.assertIn("2개", out)

    def test_single_folder_and_missing_folders_skipped(self):
        new = self._mods("v26-3")[0]
        missing = self._mods("v1-1", make=False)[0]
        code, out = _run_install(self.src, [new, missing])
        self.assertEqual(code, 0, out)
        self.assertTrue((new / "cadxray" / "package.xml").is_file())
        self.assertFalse(missing.exists())

    def test_unversioned_only_falls_back_to_first_existing(self):
        legacy = self._mods("")[0]
        code, out = _run_install(self.src, [self.base / "v26-3" / "Mod", legacy])
        self.assertEqual(code, 0, out)
        self.assertTrue((legacy / "cadxray" / "package.xml").is_file())

    def test_dest_installs_only_there(self):
        new, old = self._mods("v26-3", "v1-1")
        code, out = _run_install(self.src, [new, old], dest=str(old))
        self.assertEqual(code, 0, out)
        self.assertTrue((old / "cadxray").is_dir())
        self.assertFalse((new / "cadxray").exists())

    def test_no_folder_reports_candidates(self):
        code, out = _run_install(self.src, self._mods("v26-3", make=False))
        self.assertEqual(code, 1)
        self.assertIn("후보", out)

    @unittest.skipUnless(os.name == "nt", "junction은 Windows 전용")
    def test_existing_junction_is_unlinked_not_emptied(self):
        mod = self._mods("v26-3")[0]
        repo = self.root / "repo"
        repo.mkdir()
        keep = repo / "keep.txt"
        keep.write_text("소스", encoding="utf-8")
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(mod / "cadxray"), str(repo)], capture_output=True)
        if r.returncode != 0:
            self.skipTest("junction을 만들 수 없음")
        code, out = _run_install(self.src, [mod])
        self.assertEqual(code, 0, out)
        self.assertTrue(keep.is_file(), "junction 대상 폴더의 파일이 지워졌다")
        self.assertEqual(cli.addon_version(mod / "cadxray"), "9.9.9")
        self.assertFalse(cli._is_link(mod / "cadxray"))


class DoctorHelpers(unittest.TestCase):
    def test_addon_for_running_version(self):
        found = [(Path("X/FreeCAD/v26-3/Mod/cadxray"), "0.14.0", False), (Path("X/FreeCAD/v1-1/Mod/cadxray"), "0.12.1", False)]
        self.assertEqual(cli._addon_for_version(found, "1.1.3")[1], "0.12.1")
        self.assertEqual(cli._addon_for_version(found, "26.3.0")[1], "0.14.0")
        self.assertEqual(cli._addon_for_version(found, "27.1.0")[1], "0.14.0")     # 모르는 버전 → 첫 번째
        self.assertIsNone(cli._addon_for_version([], "26.3.0"))


if __name__ == "__main__":
    unittest.main()
