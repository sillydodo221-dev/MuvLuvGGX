"""Tests for G01 standalone boundary checker including bad-sample injection."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import check_standalone


class CheckStandaloneTests(unittest.TestCase):
    def test_real_standalone_tree_passes_scan(self) -> None:
        violations = check_standalone.scan_tree(ROOT / "src" / "standalone", ROOT / "tests" / "standalone")
        self.assertEqual(violations, [], f"Unexpected violations: {violations}")

    def test_injected_bad_samples_fail_scan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_src = Path(td) / "src"
            bad_src.mkdir()
            (bad_src / "bad_import.py").write_text("import importlib\nm = importlib.import_module('muv.params')\n", encoding="utf-8")
            (bad_src / "bad_res.py").write_text("PATH = 'interface.json'\n", encoding="utf-8")
            (bad_src / "bad_agent.py").write_text("CMD = ['python', 'agent/main.py']\n", encoding="utf-8")

            violations = check_standalone.scan_tree(bad_src)
            codes = {v["code"] for v in violations}
            details = {v["detail"] for v in violations}
            self.assertIn("forbidden_dynamic_import", codes)
            self.assertIn("forbidden_legacy_reference", codes)
            self.assertIn("muv.params", details)
            self.assertIn("interface.json", details)
            self.assertIn("agent/main.py", details)


if __name__ == "__main__":
    unittest.main(verbosity=2)
