"""Tests for the zero-dependency environment and WebView2 diagnostic probe."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone import cli, env_probe


class EnvProbeTests(unittest.TestCase):
    def test_missing_webview2_reports_guidance_and_cli_works(self) -> None:
        report = env_probe.probe_environment(_webview2_reader=lambda: None)
        self.assertFalse(report["webview2"]["available"])
        self.assertIn("WebView2", report["webview2"]["guidance"])
        self.assertIn("CLI", report["webview2"]["guidance"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["--version"])
        self.assertEqual(code, 0)
        self.assertIn("muv-standalone", buf.getvalue())

    def test_present_webview2_reports_version(self) -> None:
        report = env_probe.probe_environment(
            _webview2_reader=lambda: ("159.0.4402.72", "machine_wow64")
        )
        self.assertTrue(report["webview2"]["available"])
        self.assertEqual(report["webview2"]["version"], "159.0.4402.72")
        self.assertEqual(report["webview2"]["guidance"], "")

    def test_ocr_asset_verification_detects_missing_and_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            res_dir = Path(td)
            missing = env_probe.verify_ocr_assets(res_dir)
            self.assertFalse(missing["ok"])
            self.assertFalse(missing["files"]["det.onnx"]["exists"])

            ocr_dir = res_dir / "model" / "ocr"
            ocr_dir.mkdir(parents=True)
            for name in env_probe.EXPECTED_OCR_SHA256:
                (ocr_dir / name).write_bytes(b"wrong-content")
            bad = env_probe.verify_ocr_assets(res_dir)
            self.assertFalse(bad["ok"])
            for name in env_probe.EXPECTED_OCR_SHA256:
                self.assertTrue(bad["files"][name]["exists"])
                self.assertFalse(bad["files"][name]["ok"])

    def test_cli_env_check_json(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["env-check", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("python", data)
        self.assertIn("webview2", data)
        self.assertIn("packages", data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
