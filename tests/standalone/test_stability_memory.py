"""Stability, crash-isolation, handle-leak, and bounded-memory soak tests."""

from __future__ import annotations

import ctypes
import gc
import io
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import ReadonlyAdbProbe, decode_screencap_png, decode_screencap_raw
from standalone.adapters.ledger import LedgerStore
from standalone.adapters.live_driver import LiveVisionObserver
from standalone.adapters.vision.ocr import OcrEngine
from standalone.adapters.vision.template import clear_template_cache, match_template, template_cache_info
from standalone.adapters.vision.types import Box, Region, VisionResult, VisionStatus
from standalone.contracts import TaskStatus
from standalone.diagnostics import DiagnosticsLogger
from standalone.engine.runner import QueueRunner
from standalone.engine.session import ItemOutcome, RunSession
from standalone.games.ggx.catalog import GGX_CATALOG
from standalone.plan import validate_and_freeze
from standalone.protocol import EventStreamTracker, format_event
from standalone.studio.bridge import StudioBridge


def _win_handle_count() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.GetProcessHandleCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetProcessHandleCount.restype = ctypes.c_int
        count = ctypes.c_uint32(0)
        if k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(count)):
            return int(count.value)
    except Exception:
        return None
    return None


class StabilityMemoryTests(unittest.TestCase):
    def test_event_stream_tracker_bounded_50k_events(self) -> None:
        tracker = EventStreamTracker("soak", max_events=500)
        # Warmup
        for seq in range(1, 2001):
            res = tracker.ingest_line(format_event("soak", seq, "step", state=f"s{seq}"))
            self.assertTrue(res.accepted)
        gc.collect()
        tracemalloc.start()
        try:
            snap0 = tracemalloc.take_snapshot()
            for seq in range(2001, 50_001):
                res = tracker.ingest_line(format_event("soak", seq, "step", state=f"s{seq}"))
                self.assertTrue(res.accepted)
            # Dedup & out-of-order remain exact on recent window
            self.assertFalse(tracker.ingest_line(format_event("soak", 50_000, "step")).accepted)
            self.assertFalse(tracker.ingest_line(format_event("soak", 49_999, "step")).accepted)
            self.assertEqual(len(tracker.events), 500)
            self.assertEqual(len(tracker.seen_seqs), 500)
            gc.collect()
            cur, _peak = tracemalloc.get_traced_memory()
            snap1 = tracemalloc.take_snapshot()
            growth = sum(st.size_diff for st in snap1.compare_to(snap0, "lineno") if st.size_diff > 0)
            # Bounded deque growth should stay well under 256 KB
            self.assertLess(growth, 256 * 1024, f"EventStreamTracker grew by {growth} bytes (cur={cur})")
        finally:
            tracemalloc.stop()

    def test_mixed_queue_120_cycles_no_memory_or_handle_leak(self) -> None:
        all_tasks = [t.key for t in GGX_CATALOG.tasks]
        raw_plan = {
            "schema": 1,
            "mode": "replay",
            "case": "soak_120",
            "recovery": {"mode": "wait", "max_retries": 1, "timeout_s": 60},
            "queue": [{"item_id": f"i{i}", "task": k, "params": {}} for i, k in enumerate(all_tasks)],
        }
        frozen = validate_and_freeze(raw_plan, catalog=GGX_CATALOG)

        def _make_handlers(crash_on: str = ""):
            out = {}
            for k in all_tasks:
                def _fn(_sess, item, _k=k):
                    if _k == crash_on:
                        raise RuntimeError("injected_boom")
                    return ItemOutcome(item.item_id, _k, TaskStatus.SUCCESS, "ok", 1, 5)
                out[k] = _fn
            return out

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            diag = DiagnosticsLogger(d / "logs", max_bytes=8192, max_files=4)
            ledger_db = d / "ledger-replay.sqlite3"
            base_threads = threading.active_count()
            gc.collect()
            tracemalloc.start()
            try:
                snap_warm = None
                handles_warm = None
                for cycle in range(1, 121):
                    # Inject handler exception every 30th cycle to prove crash isolation
                    handlers = _make_handlers(crash_on="rank" if cycle % 30 == 0 else "")
                    runner = QueueRunner(handlers)
                    sess = RunSession(run_id=f"c{cycle}", plan=frozen)
                    results = runner.run(sess)
                    if cycle % 30 == 0:
                        self.assertTrue(any(r.status == TaskStatus.BLOCKED and "handler_exception" in r.reason for r in results))
                        self.assertTrue(any(r.status == TaskStatus.NOT_RUN for r in results))
                    else:
                        self.assertEqual(len(results), len(all_tasks))
                        self.assertTrue(all(r.status == TaskStatus.SUCCESS for r in results))
                    # Exercise ledger open/read/write/close + rapid log rotation
                    with LedgerStore(ledger_db, mode="replay") as store:
                        store.save_checkpoint(f"cp_{cycle % 5}", sess.run_id, "step", "ok")
                    for j in range(5):
                        ok = diag.emit("soak_tick", cycle=cycle, j=j, detail="token=secret@example.com " + ("x" * 160))
                        self.assertTrue(ok)
                    if cycle == 20:
                        gc.collect()
                        snap_warm = tracemalloc.take_snapshot()
                        handles_warm = _win_handle_count()

                gc.collect()
                snap_end = tracemalloc.take_snapshot()
                handles_end = _win_handle_count()
                assert snap_warm is not None
                growth = sum(st.size_diff for st in snap_end.compare_to(snap_warm, "lineno") if st.size_diff > 0)
                self.assertLess(growth, 512 * 1024, f"120-cycle memory growth too high: {growth} bytes")
                if handles_warm is not None and handles_end is not None:
                    self.assertLessEqual(handles_end - handles_warm, 16, f"Handle leak: {handles_warm} -> {handles_end}")
                self.assertLessEqual(threading.active_count(), base_threads + 1)
                log_files = list((d / "logs").glob("diagnostics*.jsonl"))
                self.assertLessEqual(len(log_files), 4, f"Log rotation leaked files: {log_files}")
                self.assertFalse(diag.log_write_error)
            finally:
                tracemalloc.stop()

    def test_worker_subprocess_churn_heavy_stderr_no_deadlock_or_leak(self) -> None:
        raw_plan = {
            "schema": 1,
            "mode": "replay",
            "case": "tasks_all_13",
            "recovery": {"mode": "wait", "max_retries": 0, "timeout_s": 30},
            "queue": [
                {"item_id": "a", "task": "launch", "params": {}},
                {"item_id": "b", "task": "dig", "params": {"rapid": False, "max_diamonds": 0}},
                {"item_id": "c", "task": "daily", "params": {"allow_children": []}},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            bridge = StudioBridge(data_dir=d, ledger_path=d / "ledger-live.sqlite3")
            base_threads = threading.active_count()
            try:
                for i in range(10):
                    started = bridge.start_run(raw_plan)
                    self.assertTrue(started["ok"], started)
                    if i % 3 == 0:
                        # Stress stderr drain pipe with protocol-error spam while running
                        proc = bridge._proc
                        if proc is not None and proc.stdin and not proc.stdin.closed:
                            try:
                                for _ in range(10):
                                    proc.stdin.write("not-json-stderr-stress\n")
                                proc.stdin.flush()
                            except OSError:
                                pass
                    if i % 4 == 1:
                        bridge.stop_run("soak_cancel")
                    else:
                        deadline = time.monotonic() + 8.0
                        snap = {}
                        while time.monotonic() < deadline:
                            snap = bridge.poll_state(0)
                            if snap["status"] in ("done", "error", "stopped"):
                                break
                            time.sleep(0.03)
                        self.assertEqual(snap.get("status"), "done", snap)
                hist = bridge.get_run_history()
                self.assertEqual(len(hist), 10)
                time.sleep(0.1)
                self.assertLessEqual(threading.active_count(), base_threads + 1)
            finally:
                bridge.shutdown()

    def test_vision_capture_template_200_frames_no_memory_leak(self) -> None:
        try:
            import numpy as np
            from PIL import Image
        except ImportError:
            self.skipTest("numpy/PIL not installed")

        clear_template_cache()
        w, h = 1280, 720
        rgba = np.full((h, w, 4), 120, dtype=np.uint8)
        rgba[:, :, 3] = 255
        raw_bytes = struct.pack("<4I", w, h, 1, 0) + rgba.tobytes()

        buf = io.BytesIO()
        Image.fromarray(rgba[:, :, :3]).save(buf, format="PNG")
        png_bytes = buf.getvalue()

        with tempfile.TemporaryDirectory() as td:
            tpl_path = Path(td) / "tpl.png"
            tpl_img = np.full((32, 32, 3), 120, dtype=np.uint8)
            Image.fromarray(tpl_img).save(tpl_path)

            bound = BoundDevice(adb_path=Path("adb"), serial="DEV", state="device", model="M", session_id="s")
            fake_probe = ReadonlyAdbProbe(
                bound,
                runner=lambda cmd, _t: (0, png_bytes if "-p" in cmd else raw_bytes, b""),
                capture_mode="adb_png",
            )
            fake_ocr = OcrEngine(Path(td), verify_sha256=False, runner_override=lambda _img: [])
            obs_drv = LiveVisionObserver(fake_probe, fake_ocr, nav_home_template=tpl_path, retain_last_frame=False)

            gc.collect()
            tracemalloc.start()
            try:
                snap0 = None
                for i in range(1, 201):
                    f_raw = decode_screencap_raw(raw_bytes)
                    f_png = decode_screencap_png(png_bytes)
                    _ = match_template(f_raw, tpl_path, frame_id=i, roi=Region(0, 0, 100, 100), threshold=0.8)
                    _ = obs_drv.observe_image(f_png, frame_id=i, serial="DEV", foreground_package="pkg")
                    self.assertIsNone(obs_drv.last_frame)
                    if i == 20:
                        gc.collect()
                        snap0 = tracemalloc.take_snapshot()
                gc.collect()
                snap1 = tracemalloc.take_snapshot()
                assert snap0 is not None
                growth = sum(st.size_diff for st in snap1.compare_to(snap0, "lineno") if st.size_diff > 0)
                self.assertLess(growth, 512 * 1024, f"Vision loop memory growth too high: {growth} bytes")
                info = template_cache_info()
                self.assertGreaterEqual(info.hits, 190, f"Template LRU cache not hitting: {info}")
            finally:
                fake_probe.close()
                tracemalloc.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
