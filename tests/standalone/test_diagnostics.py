"""Tests for K09 diagnostics redaction, rotation, ledger preservation, and export."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.diagnostics import DiagnosticsLogger, export_redacted_bundle, redact_sensitive


class DiagnosticsTests(unittest.TestCase):
    def test_redaction_rotation_preserves_ledger_and_bundle_filters(self) -> None:
        raw = r"user=bob@test.com password=pw123 token=tok999 endpoint=127.0.0.1:16384 path=C:\Users\Alice\foo serial=emulator-5554"
        out = redact_sensitive(raw)
        for leak in ("bob@test.com", "pw123", "tok999", "127.0.0.1:16384", "Alice", "emulator-5554"):
            self.assertNotIn(leak, out)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ledger = d / "ledger-live.sqlite3"
            ledger.write_bytes(b"SQLITE_KEEP")
            ocr_dump = d / "fullscreen_ocr.txt"
            ocr_dump.write_text("sensitive ocr", encoding="utf-8")

            log = DiagnosticsLogger(d, max_bytes=1024, max_files=2)
            self.assertFalse(log.screenshots_enabled)
            for i in range(40):
                self.assertTrue(log.emit("step", msg=f"i={i} password=secret{i} path=C:\\Users\\Bob\\x"))

            # Rotation MUST never delete ledger
            self.assertTrue(ledger.is_file())
            self.assertEqual(ledger.read_bytes(), b"SQLITE_KEEP")

            # Preview excludes ledger and fullscreen OCR
            diag_file = d / "diagnostics.jsonl"
            preview = export_redacted_bundle(d / "out.zip", files=[diag_file, ledger, ocr_dump], preview_only=True)
            self.assertEqual(preview["included"], ["diagnostics.jsonl"])
            self.assertCountEqual(preview["excluded"], ["ledger-live.sqlite3", "fullscreen_ocr.txt"])

            res = export_redacted_bundle(d / "out.zip", files=[diag_file, ledger, ocr_dump])
            with zipfile.ZipFile(res["zip_path"], "r") as zf:
                self.assertEqual(zf.namelist(), ["diagnostics.jsonl"])
                content = zf.read("diagnostics.jsonl").decode("utf-8")
                self.assertNotIn("secret0", content)
                self.assertNotIn("Bob", content)

    def test_unwritable_log_dir_sets_flag_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            blocker = Path(td) / "not_a_dir"
            blocker.write_text("file", encoding="utf-8")
            log = DiagnosticsLogger(blocker / "sub")
            self.assertFalse(log.emit("step", msg="hello"))
            self.assertTrue(log.log_write_error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
