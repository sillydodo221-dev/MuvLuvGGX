"""Regression tests for M01-M04 (privacy masking, explicit IPC error, pagination, sharding)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import CaptureError, CapturedFrame, ReadonlyAdbProbe
from standalone.business_log import BusinessLogStore
from standalone.engine.cadence import CadenceScheduler
from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE
from standalone.games.ggx.pages.page_reader import read_page_snapshot
from standalone.games.ggx.shared.task_base import TaskFrame
from standalone.studio.app import _PopoutMonitorApi
from standalone.studio.bridge import StudioBridge
from standalone.studio.monitor import DeviceMonitorService


class _FakeProbe:
    def __init__(self, pkgs: list[str]) -> None:
        self._pkgs = list(pkgs)
        self._idx = 0
        self.last_backend = "fake"

    def capture_frame(self, timeout_s: float = 5.0, read_foreground: bool = False) -> CapturedFrame:
        pkg = self._pkgs[min(self._idx, len(self._pkgs) - 1)]
        self._idx += 1
        img = np.full((720, 1280, 3), 120, dtype=np.uint8)
        return CapturedFrame(
            frame_id=self._idx,
            monotonic_ms=int(time.monotonic() * 1000),
            width=1280,
            height=720,
            image_bgr=img,
            foreground_package=pkg,
            serial="DEV-A",
            raw_size_bytes=1280 * 720 * 3,
        )

    def close(self) -> None:
        pass


class MonitorLogM01ToM04Tests(unittest.TestCase):
    def test_m01_only_game_foreground_publishes_and_clears_on_unknown_or_non_game(self) -> None:
        bound = BoundDevice(Path("adb.exe"), "DEV-A", "device", "MuMu", "s1")
        for bad_pkg, expected_state in [
            ("com.android.settings", "sensitive"),
            ("com.example.otherapp", "non_game"),
            ("", "unknown"),
        ]:
            with self.subTest(pkg=bad_pkg):
                mon = DeviceMonitorService(probe_factory=lambda _b, p=bad_pkg: _FakeProbe([DEFAULT_GAME_PACKAGE, p]))  # type: ignore[arg-type]
                try:
                    mon.start(bound, max_fps=10)
                    dl = time.monotonic() + 2.0
                    snap = {}
                    while time.monotonic() < dl:
                        snap = mon.snapshot(include_image=True)
                        if snap.get("foreground_state") == expected_state:
                            break
                        time.sleep(0.05)
                    self.assertEqual(snap.get("foreground_state"), expected_state)
                    self.assertEqual(snap.get("image"), "")
                    self.assertEqual(snap.get("boxes"), [])
                    self.assertIsNone(snap.get("last_parse"))
                finally:
                    mon.close()

    def test_m01_popout_api_is_least_privilege(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = StudioBridge(data_dir=Path(td), ledger_path=Path(td) / "ledger-live.sqlite3")
            try:
                api = _PopoutMonitorApi(bridge)
                self.assertTrue(hasattr(api, "poll_monitor"))
                self.assertTrue(hasattr(api, "set_monitor_paused"))
                self.assertTrue(hasattr(api, "close_popout_monitor"))
                self.assertFalse(hasattr(api, "start_run"))
                self.assertFalse(hasattr(api, "resolve_pending"))
            finally:
                bridge.shutdown()

    def test_m02_explicit_mumu_ipc_missing_dll_raises(self) -> None:
        bound = BoundDevice(Path(r"C:\nonexistent_emulator\adb.exe"), "127.0.0.1:16384", "device", "x", "s1")
        with self.assertRaises(CaptureError) as ctx:
            ReadonlyAdbProbe(bound, capture_mode="mumu_ipc", mumu_vm_index=0)
        self.assertIn("mumu_ipc_dll_missing", str(ctx.exception))

    def test_m03_cadence_scheduler_wakes_immediately_on_speedup(self) -> None:
        sched = CadenceScheduler(1000)
        t0 = int(time.monotonic() * 1000)
        done = threading.Event()
        elapsed: list[float] = []

        def _waiter() -> None:
            s = time.perf_counter()
            sched.wait_until_next(cycle_start_ms=t0)
            elapsed.append(time.perf_counter() - s)
            done.set()

        th = threading.Thread(target=_waiter, daemon=True)
        th.start()
        time.sleep(0.08)
        sched.set_interval_ms(150, version=1)
        self.assertTrue(done.wait(timeout=0.5))
        self.assertLess(elapsed[0], 0.45)

    def test_m04_bridge_poll_state_returns_earliest_unread_page_no_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge = StudioBridge(data_dir=Path(td), ledger_path=Path(td) / "ledger-live.sqlite3")
            try:
                with bridge._lock:
                    for i in range(1, 405):
                        bridge._events.append({"seq": i, "type": "step", "msg": f"e{i}"})
                    bridge._total_events = 404
                p1 = bridge.poll_state(since_seq=100)
                self.assertEqual(len(p1["events"]), 300)
                self.assertEqual(p1["events"][0]["seq"], 101)
                self.assertEqual(p1["next_seq"], 400)
                self.assertTrue(p1["has_more"])
                self.assertFalse(p1["gap_detected"])

                p2 = bridge.poll_state(since_seq=p1["next_seq"])
                self.assertEqual([e["seq"] for e in p2["events"]], [401, 402, 403, 404])
                self.assertFalse(p2["has_more"])
            finally:
                bridge.shutdown()

    def test_m04_business_log_sharding_enforces_total_cap_same_day(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = BusinessLogStore(Path(td) / "logs", max_total_bytes=8192, max_file_bytes=2048)
            for i in range(250):
                store.append({"run_id": "r1", "type": "step", "text": "x" * 100, "seq": i})
            files = sorted((Path(td) / "logs").glob("business_*.jsonl"))
            self.assertGreater(len(files), 1)
            total_size = sum(f.stat().st_size for f in files)
            # Pruned strictly below or near cap (only last active write burst allowed)
            self.assertLessEqual(total_size, 10240)

    def test_m04_page_reader_event_fields(self) -> None:
        fr = TaskFrame(
            frame_id=7,
            texts=("活动", "挑战任务"),
            page_tag="event_challenge",
            extra={"event_name": "限定活动", "difficulty": "hard", "stage": "1-3", "challenge_remaining": 2, "missions_claimable": True},
        )
        snap = read_page_snapshot(fr, task_hint="event")
        keys = {f.key for f in snap.fields}
        self.assertTrue({"event_name", "event_difficulty", "event_stage", "event_challenge_remaining", "event_missions_claimable"} <= keys)


if __name__ == "__main__":
    unittest.main(verbosity=2)
