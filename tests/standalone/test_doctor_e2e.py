"""Tests for G02/G03 offline doctor checks, AcceptanceGrant, and UI/CLI parity."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from standalone.adapters.adb import AdbDevice
from standalone.doctor import (
    AcceptanceDeniedError,
    AcceptanceGrant,
    run_doctor_observe,
    run_doctor_offline,
)
from standalone.studio.bridge import StudioBridge

REPO_ROOT = Path(__file__).resolve().parents[2]
RESOURCE_DIR = REPO_ROOT / "resource"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-I", "-m", "standalone", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )


class DoctorOfflineTests(unittest.TestCase):
    def test_doctor_offline_ok_via_cli(self) -> None:
        if not (RESOURCE_DIR / "model" / "ocr").is_dir():
            self.skipTest("repo OCR assets not present")
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger-live.sqlite3"
            proc = _run_cli(
                "doctor",
                "--offline",
                "--resource-dir",
                str(RESOURCE_DIR),
                "--db",
                str(db),
                "--json",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["mode"], "offline")
            self.assertEqual(payload["blocking_failures"], [])
            self.assertTrue(payload["checks"]["ocr_assets"]["ok"])
            self.assertTrue(payload["checks"]["replays"]["ok"])
            self.assertTrue(payload["checks"]["worker_ipc"]["ok"])
            self.assertTrue(payload["checks"]["ledger"]["ok"])

    def test_doctor_offline_fails_on_missing_ocr_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_res = Path(tmp) / "empty_resource"
            empty_res.mkdir()
            db = Path(tmp) / "ledger-live.sqlite3"
            proc = _run_cli(
                "doctor",
                "--offline",
                "--resource-dir",
                str(empty_res),
                "--db",
                str(db),
                "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertIn("ocr_assets", payload["blocking_failures"])

    def test_doctor_offline_fails_on_unwritable_ledger_directory(self) -> None:
        if not (RESOURCE_DIR / "model" / "ocr").is_dir():
            self.skipTest("repo OCR assets not present")
        with tempfile.TemporaryDirectory() as tmp:
            dir_as_db = Path(tmp) / "actually_a_dir"
            dir_as_db.mkdir()
            proc = _run_cli(
                "doctor",
                "--offline",
                "--resource-dir",
                str(RESOURCE_DIR),
                "--db",
                str(dir_as_db),
                "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertIn("ledger", payload["blocking_failures"])

    def test_doctor_observe_no_devices_does_not_fail_offline(self) -> None:
        if not (RESOURCE_DIR / "model" / "ocr").is_dir():
            self.skipTest("repo OCR assets not present")
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "ledger-live.sqlite3"
            with patch("standalone.doctor.discover_adb_paths", return_value=[Path("adb.exe")]), patch(
                "standalone.doctor.list_devices", return_value=[]
            ):
                report = run_doctor_observe(resource_dir=RESOURCE_DIR, ledger_path=db, serial="127.0.0.1:7555")
            self.assertTrue(report["offline_ok"])
            self.assertTrue(report["ok"])
            self.assertEqual(report["mode"], "observe")
            self.assertEqual(report["observe"]["device_count"], 0)
            self.assertFalse(report["observe"]["target_online"])

            with patch("standalone.doctor.discover_adb_paths", return_value=[Path("adb.exe")]), patch(
                "standalone.doctor.list_devices",
                return_value=[AdbDevice(serial="127.0.0.1:7555", state="device", model="MuMu")],
            ):
                report2 = run_doctor_observe(resource_dir=RESOURCE_DIR, ledger_path=db, serial="127.0.0.1:7555")
            self.assertTrue(report2["observe"]["target_online"])
            self.assertEqual(report2["observe"]["online_count"], 1)


class AcceptanceGrantTests(unittest.TestCase):
    def test_grant_enforces_all_dimensions(self) -> None:
        now_ms = int(time.time() * 1000)
        grant = AcceptanceGrant(
            serial="DEV-A",
            task="launch",
            session_id="sess-1",
            expires_at_ms=now_ms + 60_000,
            allowed_subactions=frozenset({"tap_title", "close_notice"}),
            migrated=True,
        )
        # Exact match passes
        grant.check(serial="DEV-A", task="launch", session_id="sess-1", subaction="tap_title", now_ms=now_ms)

        # Wrong device
        with self.assertRaises(AcceptanceDeniedError):
            grant.check(serial="DEV-B", task="launch", session_id="sess-1", subaction="tap_title", now_ms=now_ms)
        # Wrong task
        with self.assertRaises(AcceptanceDeniedError):
            grant.check(serial="DEV-A", task="dig", session_id="sess-1", subaction="tap_title", now_ms=now_ms)
        # Wrong session
        with self.assertRaises(AcceptanceDeniedError):
            grant.check(serial="DEV-A", task="launch", session_id="sess-2", subaction="tap_title", now_ms=now_ms)
        # Unauthorized subaction
        with self.assertRaises(AcceptanceDeniedError):
            grant.check(serial="DEV-A", task="launch", session_id="sess-1", subaction="spend_gem", now_ms=now_ms)
        # Expired
        with self.assertRaises(AcceptanceDeniedError):
            grant.check(serial="DEV-A", task="launch", session_id="sess-1", subaction="tap_title", now_ms=now_ms + 60_001)
        # Unmigrated
        unmigrated = AcceptanceGrant(
            serial="DEV-A",
            task="launch",
            session_id="sess-1",
            expires_at_ms=now_ms + 60_000,
            allowed_subactions=frozenset({"tap_title"}),
            migrated=False,
        )
        with self.assertRaises(AcceptanceDeniedError):
            unmigrated.check(serial="DEV-A", task="launch", session_id="sess-1", subaction="tap_title", now_ms=now_ms)


class UiCliParityTests(unittest.TestCase):
    def test_studio_and_cli_agree_on_digest_results_and_cancel(self) -> None:
        raw_plan = {
            "schema": 1,
            "mode": "replay",
            "case": "tasks_all_13",
            "recovery": {"mode": "wait", "max_retries": 2, "timeout_s": 180},
            "queue": [
                {"item_id": "step_1", "task": "launch", "params": {}},
                {"item_id": "step_2", "task": "daily", "params": {"allow_children": []}},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            plan_file = Path(tmp) / "plan.json"
            plan_file.write_text(json.dumps(raw_plan, ensure_ascii=False), encoding="utf-8")

            # CLI validate digest
            val_proc = _run_cli("validate", "--plan", str(plan_file), "--json")
            self.assertEqual(val_proc.returncode, 0, msg=val_proc.stderr)
            cli_frozen = json.loads(val_proc.stdout)

            # StudioBridge validate digest
            bridge = StudioBridge(data_dir=Path(tmp) / "studio_data", ledger_path=Path(tmp) / "ledger-live.sqlite3")
            ui_val = bridge.validate_plan(raw_plan)
            self.assertTrue(ui_val["ok"])
            self.assertEqual(ui_val["digest"], cli_frozen["digest"])

            # Run via StudioBridge worker and verify results parity
            started = bridge.start_run(raw_plan)
            self.assertTrue(started["ok"], msg=started)
            self.assertEqual(started["digest"], cli_frozen["digest"])

            deadline = time.monotonic() + 10.0
            state = bridge.poll_state(0)
            while state["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.05)
                state = bridge.poll_state(0)
            self.assertEqual(state["status"], "done", msg=state)
            self.assertEqual(set(state["results"].keys()), {"step_1", "step_2"})
            self.assertEqual(state["results"]["step_1"]["status"], "SUCCESS")
            self.assertEqual(state["results"]["step_2"]["status"], "SUCCESS")

            # Cancel idempotency & zero new writes after stop
            stop_res = bridge.stop_run("test_stop")
            self.assertTrue(stop_res["ok"])
            after_stop = bridge.poll_state(0)
            total_before = after_stop["total_events"]
            time.sleep(0.1)
            after_wait = bridge.poll_state(0)
            self.assertEqual(after_wait["total_events"], total_before)
            bridge.shutdown()

    def test_g03_fault_injections_slow_ocr_disconnect_focus_lock_and_stop(self) -> None:
        from standalone.adapters.device_lock import UserWriterLock, WriterLockError
        from standalone.engine.dispatch import PILOT_RETURN_HOME_PERMISSION, WriteGate, WriteIntent
        from standalone.engine.steps import CancelToken
        from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE, FrameObservation
        from standalone.games.ggx.pages.return_home import run_return_home

        # 1. Slow OCR + mid-flight stop -> zero writes
        tok = CancelToken()
        writes = []

        def slow_obs() -> FrameObservation:
            time.sleep(0.05)
            tok.cancel("slow_ocr_cancel")
            return FrameObservation(frame_id=1, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE)

        res_cancel = run_return_home(
            case_id="G03-slow-cancel",
            observe_fn=slow_obs,
            dispatch_cb=lambda _o, xy: (writes.append(xy) or True, "tap"),
            expected_serial="DEV-A",
            cancel_token=tok,
        )
        self.assertEqual(res_cancel["status"], "STOPPED")
        self.assertEqual(len(writes), 0)

        # 2. Multi-process / concurrent writer lock contention + focus/disconnect gate
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "writer.lock"
            l1 = UserWriterLock(lock_path)
            l2 = UserWriterLock(lock_path)
            l1.acquire(session_id="s1", generation=1, serial="DEV-A", adb_path="adb.exe")
            try:
                with self.assertRaises(WriterLockError):
                    l2.acquire(session_id="s2", generation=1, serial="DEV-A", adb_path="other_adb.exe")
                gate_writes: list[tuple[int, int]] = []
                gate = WriteGate(
                    lock=l1,
                    bound_serial="DEV-A",
                    expected_package=DEFAULT_GAME_PACKAGE,
                    generation=1,
                    cancel_token=CancelToken(),
                    granted_permissions=frozenset({PILOT_RETURN_HOME_PERMISSION}),
                    write_cb=lambda i: (gate_writes.append((i.x, i.y)) or True),
                )
                intent = WriteIntent("tap", 1092, 34, "home", PILOT_RETURN_HOME_PERMISSION, 1, 1, "DEV-A")
                # Focus changed -> rejected
                r_fg = gate.submit(intent, current_serial="DEV-A", current_foreground="app.lawnchair", current_frame_id=1, frame_valid=True)
                self.assertFalse(r_fg.executed)
                # Device disconnect / switched -> rejected
                r_dev = gate.submit(intent, current_serial="DEV-B", current_foreground=DEFAULT_GAME_PACKAGE, current_frame_id=1, frame_valid=True)
                self.assertFalse(r_dev.executed)
                self.assertEqual(gate_writes, [])
                # Post-submit stop blocks any subsequent write
                r_ok = gate.submit(intent, current_serial="DEV-A", current_foreground=DEFAULT_GAME_PACKAGE, current_frame_id=1, frame_valid=True)
                self.assertTrue(r_ok.executed)
                gate.cancel_token.cancel("after_submit_stop")
                r_after = gate.submit(intent, current_serial="DEV-A", current_foreground=DEFAULT_GAME_PACKAGE, current_frame_id=1, frame_valid=True)
                self.assertFalse(r_after.executed)
                self.assertEqual(len(gate_writes), 1)
            finally:
                l1.release()


if __name__ == "__main__":
    unittest.main()
