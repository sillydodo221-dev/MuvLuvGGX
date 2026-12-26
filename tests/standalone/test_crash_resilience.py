"""Fault-injection and crash-resilience tests for monitor, preview channel, ledger, and worker."""

from __future__ import annotations

import io
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

try:
    import numpy as np
    from PIL import Image
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]

from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import CaptureError, CapturedFrame
from standalone.adapters.ledger import CorruptLedgerError, LedgerStore
from standalone.adapters.preview import SLOT_HEADER_SIZE, SharedPreviewChannel
from standalone.studio.monitor import DeviceMonitorService


def _make_jpeg(w: int = 320, h: int = 180) -> bytes:
    arr = np.full((h, w, 3), 100, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=70)
    return buf.getvalue()


class _FlakyProbe:
    def __init__(self, *, fail_first: int = 0, fg: str = "com.erolabs.kms.muvluvgg", blank: bool = False) -> None:
        self.fail_first = fail_first
        self.calls = 0
        self.fg = fg
        self.blank = blank
        self.closed = False
        self.last_backend = "flaky"

    def capture_frame(self, *, timeout_s: float = 5.0, read_foreground: bool = False) -> CapturedFrame:
        self.calls += 1
        if self.calls <= self.fail_first:
            raise CaptureError("transient adb disconnect")
        val = 0 if self.blank else ((self.calls * 11) % 255)
        arr = np.full((720, 1280, 3), val, dtype=np.uint8)
        return CapturedFrame(
            frame_id=self.calls,
            monotonic_ms=int(time.monotonic() * 1000),
            width=1280,
            height=720,
            image_bgr=arr,
            foreground_package=self.fg if read_foreground else "",
            serial="DEV-CRASH",
            raw_size_bytes=1280 * 720 * 4,
        )

    def close(self) -> None:
        self.closed = True


class CrashResilienceTests(unittest.TestCase):
    def test_adb_disconnect_backoff_recovers_online(self) -> None:
        if np is None or Image is None:
            self.skipTest("numpy/PIL not installed")
        probe = _FlakyProbe(fail_first=1)
        mon = DeviceMonitorService(probe_factory=lambda _b: probe, max_fps=30)
        try:
            mon.start(BoundDevice(adb_path=Path("adb.exe"), serial="DEV-CRASH", state="device", model="", session_id="c1"))
            time.sleep(0.15)
            snap_off = mon.snapshot(include_image=False)
            self.assertFalse(snap_off["device_online"])
            self.assertIn("disconnect", snap_off["error"])
            # Wait past 1s first backoff -> must recover cleanly
            deadline = time.monotonic() + 2.5
            recovered = False
            while time.monotonic() < deadline:
                snap_on = mon.snapshot(include_image=True, last_seq=0)
                if snap_on["device_online"] and snap_on["frames_captured"] >= 1:
                    recovered = True
                    break
                time.sleep(0.1)
            self.assertTrue(recovered, "monitor did not recover after transient CaptureError")
        finally:
            mon.close()
        self.assertTrue(probe.closed)

    def test_corrupted_preview_slot_fails_closed(self) -> None:
        if np is None or Image is None:
            self.skipTest("numpy/PIL not installed")
        ch = SharedPreviewChannel(use_shared_memory=False)
        try:
            ok, _ = ch.publish(_make_jpeg(), generation=1, frame_id=7, width=320, height=180)
            self.assertTrue(ok)
            # Flip one payload byte to simulate torn/corrupted buffer
            ch._slots[0][SLOT_HEADER_SIZE + 10] ^= 0xFF
            pkt = ch.read_latest(expected_generation=1)
            self.assertIsNotNone(pkt)
            assert pkt is not None
            self.assertTrue(pkt.corrupted)
            self.assertEqual(pkt.to_data_url(), "")
        finally:
            ch.close()

    def test_sensitive_foreground_masks_image_and_blocks_parse(self) -> None:
        if np is None or Image is None:
            self.skipTest("numpy/PIL not installed")
        mon = DeviceMonitorService(
            probe_factory=lambda _b: _FlakyProbe(fg="com.android.settings"),
            max_fps=30,
            resource_dir=Path("."),
        )
        try:
            mon.start(BoundDevice(adb_path=Path("adb.exe"), serial="DEV-SENS", state="device", model="", session_id="c2"))
            time.sleep(0.2)
            snap = mon.snapshot(include_image=True, last_seq=0)
            self.assertEqual(snap["foreground_state"], "sensitive")
            self.assertEqual(snap["image"], "")
            parsed = mon.parse_current_frame()
            self.assertFalse(parsed["ok"])
            self.assertEqual(parsed["error"], "no_frame_available")
        finally:
            mon.close()

    def test_ocr_exception_does_not_kill_monitor_stream(self) -> None:
        if np is None or Image is None:
            self.skipTest("numpy/PIL not installed")
        mon = DeviceMonitorService(
            probe_factory=lambda _b: _FlakyProbe(fg="com.erolabs.kms.muvluvgg"),
            max_fps=30,
            resource_dir=Path("."),
        )
        try:
            mon.start(BoundDevice(adb_path=Path("adb.exe"), serial="DEV-OCR", state="device", model="", session_id="c3"))
            time.sleep(0.2)
            with patch("standalone.adapters.vision.ocr.OcrEngine", side_effect=RuntimeError("onnx crash")):
                res = mon.parse_current_frame()
            self.assertFalse(res["ok"])
            self.assertIn("onnx crash", res["error"])
            self.assertEqual(res["device_writes"], 0)
            before = mon.snapshot(include_image=False)["frames_captured"]
            time.sleep(0.2)
            after = mon.snapshot(include_image=False)["frames_captured"]
            self.assertGreater(after, before)
        finally:
            mon.close()

    def test_rapid_start_stop_switch_churn_closes_all_probes_and_threads(self) -> None:
        if np is None or Image is None:
            self.skipTest("numpy/PIL not installed")
        probes: list[_FlakyProbe] = []
        base_threads = threading.active_count()

        def _factory(_b: BoundDevice) -> _FlakyProbe:
            p = _FlakyProbe(fg="com.erolabs.kms.muvluvgg")
            probes.append(p)
            return p

        mon = DeviceMonitorService(probe_factory=_factory, max_fps=30)
        try:
            for i in range(20):
                mon.start(BoundDevice(adb_path=Path("adb.exe"), serial=f"DEV-{i}", state="device", model="", session_id=f"c{i}"))
                if i % 3 == 0:
                    mon.set_paused(True)
                    mon.set_paused(False)
                if i % 2 == 0:
                    mon.stop()
            mon.stop()
        finally:
            mon.close()
        time.sleep(0.1)
        self.assertTrue(all(p.closed for p in probes))
        self.assertLessEqual(threading.active_count(), base_threads + 1)

    def test_corrupt_ledger_blocks_spend(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "ledger.json"
            lp.write_text("{corrupt json", encoding="utf-8")
            with self.assertRaises(CorruptLedgerError):
                LedgerStore(lp).load()


if __name__ == "__main__":
    unittest.main()
