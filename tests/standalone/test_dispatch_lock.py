"""Tests for H06 cross-process single-writer lock and 7-check WriteGate."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.device_lock import UserWriterLock, WriterLockError
from standalone.engine.dispatch import PILOT_RETURN_HOME_PERMISSION, WriteGate, WriteIntent
from standalone.engine.steps import CancelToken


class DispatchLockTests(unittest.TestCase):
    def test_cross_process_lock_blocks_alias_and_recovers_after_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "writer.lock"
            lock1 = UserWriterLock(lock_path)
            lock1.acquire(session_id="s1", generation=1, serial="127.0.0.1:16384", adb_path=r"C:\adbA\adb.exe")
            try:
                # Spawn a second OS process using a different ADB path and emulator alias
                probe_code = (
                    f"import sys; sys.path.insert(0, {str(SRC)!r}); "
                    f"from pathlib import Path; "
                    f"from standalone.adapters.device_lock import UserWriterLock, WriterLockError; "
                    f"lk = UserWriterLock(Path({str(lock_path)!r})); "
                    f"lk.acquire(session_id='s2', generation=1, serial='emulator-5554', adb_path=r'D:\\adbB\\adb.exe'); "
                    f"print('ACQUIRED')"
                )
                proc = subprocess.run(
                    [sys.executable, "-c", probe_code],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertNotEqual(proc.returncode, 0, "Second OS process must NOT acquire held lock")
                self.assertIn("WriterLockError", proc.stderr)
            finally:
                lock1.release()

            # Spawn child that acquires and exits abruptly via os._exit -> lock must be re-acquirable
            holder_code = (
                f"import os, sys; sys.path.insert(0, {str(SRC)!r}); "
                f"from pathlib import Path; "
                f"from standalone.adapters.device_lock import UserWriterLock; "
                f"lk = UserWriterLock(Path({str(lock_path)!r})); "
                f"lk.acquire(session_id='crashed', generation=2, serial='emulator-5554', adb_path='adb.exe'); "
                f"os._exit(0)"
            )
            proc2 = subprocess.run(
                [sys.executable, "-c", holder_code],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(proc2.returncode, 0)

            lock3 = UserWriterLock(lock_path)
            info = lock3.acquire(session_id="s3", generation=3, serial="127.0.0.1:16384", adb_path="adb.exe")
            self.assertEqual(info.session_id, "s3")
            lock3.release()

    def test_write_gate_enforces_all_seven_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = UserWriterLock(Path(td) / "writer.lock")
            tok = CancelToken()
            emitted: list[WriteIntent] = []
            gate = WriteGate(
                lock=lock,
                bound_serial="DEV-A",
                expected_package="com.erolabs.kms.muvluvgg",
                generation=5,
                cancel_token=tok,
                write_cb=lambda intent: (emitted.append(intent) or True),
            )
            base_intent = WriteIntent("tap", 1084, 42, "nav_home", PILOT_RETURN_HOME_PERMISSION, 10, 5, "DEV-A")

            # 1. Lock not held
            r = gate.submit(base_intent, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=10, frame_valid=True)
            self.assertFalse(r.executed)
            self.assertEqual(r.reason, "writer_lock_not_held")

            lock.acquire(session_id="s", generation=5, serial="DEV-A", adb_path="adb.exe")
            try:
                # 2. Generation mismatch
                bad_gen = WriteIntent("tap", 1084, 42, "nav_home", PILOT_RETURN_HOME_PERMISSION, 10, 4, "DEV-A")
                self.assertEqual(gate.submit(bad_gen, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=10, frame_valid=True).reason, "generation_mismatch")
                # 3. Device changed
                self.assertEqual(gate.submit(base_intent, current_serial="DEV-B", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=10, frame_valid=True).reason, "device_serial_changed")
                # 4. Wrong foreground
                self.assertTrue(gate.submit(base_intent, current_serial="DEV-A", current_foreground="com.android.launcher", current_frame_id=10, frame_valid=True).reason.startswith("wrong_foreground:"))
                # 5. Stale frame
                self.assertEqual(gate.submit(base_intent, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=9, frame_valid=True).reason, "stale_or_invalid_frame")
                # 6. Unauthorized permission
                bad_perm = WriteIntent("tap", 1084, 42, "spend", "dig.rapid", 10, 5, "DEV-A")
                self.assertTrue(gate.submit(bad_perm, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=10, frame_valid=True).reason.startswith("permission_denied:"))
                self.assertEqual(len(emitted), 0)

                # All valid -> executes exactly once
                ok = gate.submit(base_intent, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=10, frame_valid=True)
                self.assertTrue(ok.executed)
                self.assertEqual(ok.write_count, 1)

                # 7. Cancel blocks any subsequent write
                tok.cancel("stop")
                stopped = gate.submit(base_intent, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=10, frame_valid=True)
                self.assertFalse(stopped.executed)
                self.assertTrue(stopped.reason.startswith("cancelled:"))
                self.assertEqual(len(emitted), 1)
            finally:
                lock.release()


if __name__ == "__main__":
    unittest.main(verbosity=2)
