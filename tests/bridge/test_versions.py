"""버전 표기가 서로 맞는지, 브릿지·애드온 버전이 어긋났을 때 안내가 나오는지 — FreeCAD 없이 돈다.

    cd bridge && uv run python -m unittest discover -s ../tests/bridge -v
"""

import json
import re
import unittest
from pathlib import Path

import cadxray
from cadxray import client

ROOT = Path(__file__).resolve().parents[2]


def _find(path, pattern):
    return re.search(pattern, (ROOT / path).read_text(encoding="utf-8")).group(1)


class VersionStrings(unittest.TestCase):
    def test_every_version_string_matches(self):
        """릴리스 때 올리는 곳이 여섯 군데다. 하나라도 빠지면 여기서 걸린다."""
        server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
        versions = {
            "bridge/src/cadxray/__init__.py": cadxray.__version__,
            "bridge/pyproject.toml": _find("bridge/pyproject.toml", r'(?m)^version = "([^"]+)"'),
            "package.xml": _find("package.xml", r"<version>([^<]+)</version>"),
            "freecad/cadxray/__init__.py": _find("freecad/cadxray/__init__.py", r'__version__ = "([^"]+)"'),
            "freecad/cadxray/handlers/util.py": _find("freecad/cadxray/handlers/util.py", r'ADDON_VERSION = "([^"]+)"'),
            "server.json": server["version"],
            "server.json packages": server["packages"][0]["version"],
        }
        self.assertEqual(len(set(versions.values())), 1, versions)


class VersionNote(unittest.TestCase):
    def test_same_version_is_silent(self):
        self.assertIsNone(client.version_note("0.14.1", "0.14.1"))
        self.assertIsNone(client.version_note(None, "0.14.1"))

    def test_old_addon_says_reinstall(self):
        note = client.version_note("0.12.1", "0.14.1")
        self.assertIn("애드온(0.12.1)", note)
        self.assertIn("cadxray install", note)
        self.assertIn("재시작", note)

    def test_old_bridge_says_refresh(self):
        note = client.version_note("0.14.1", "0.13.0")
        self.assertIn("브릿지(0.13.0)", note)
        self.assertIn("--refresh", note)

    def test_numeric_compare_not_string_compare(self):
        self.assertIn("애드온(0.9.0)", client.version_note("0.9.0", "0.14.1"))      # 문자열 비교면 "0.9" > "0.14"

    def test_annotate_adds_bridge_version_and_warning(self):
        r = client.annotate_versions({"ok": True, "data": {"addon_version": "0.12.1"}, "warnings": []})
        self.assertEqual(r["data"]["bridge_version"], cadxray.__version__)
        self.assertEqual(len(r["warnings"]), 1)
        r = client.annotate_versions({"ok": True, "data": {"addon_version": cadxray.__version__}, "warnings": []})
        self.assertEqual(r["warnings"], [])

    def test_no_duplicate_when_addon_already_warned(self):
        r = client.annotate_versions({"ok": True, "data": {"addon_version": "99.0.0"}, "warnings": ["이 요청을 보낸 브릿지(0.14.2)가 … 옛 버전입니다"]})
        self.assertEqual(len(r["warnings"]), 1)

    def test_every_request_carries_the_bridge_version(self):
        t = client._TimeoutTransport(5)
        self.assertIn(("X-Cadxray-Bridge", cadxray.__version__), list(t._headers))

    def test_annotate_leaves_errors_alone(self):
        r = {"ok": False, "error": "x", "error_code": "freecad_unreachable"}
        self.assertEqual(client.annotate_versions(dict(r)), r)


if __name__ == "__main__":
    unittest.main()
