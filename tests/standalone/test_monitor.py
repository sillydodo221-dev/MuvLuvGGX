"""Tests for SharedPreviewChannel and DeviceMonitorService (W01-W07, W-A..W-I)."""

from __future__ import annotations

import io
from pathlib import Path
import time
import unittest

try:
    import numpy as np
    from PIL import Image
except ImportError:  # pragma: no cover - optional dep on minimal Python 3.15
    np = None  # type: ignore[assignment]
    Image = None  # type: ignore[assignment]

from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import CaptureError, CapturedFrame
from standalone.adapters.preview import MAX_JPEG_BYTES, SharedPreviewChannel
from standalone.studio.monitor import DeviceMonitorService


def _make_jpeg_bytes(w: int = 384, h: int = 216) -> bytes:
    arr = np.full((h, w, 3), 120, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=65)
    return buf.getvalue()


class _FakeProbe:
    def __init__(self, *, fg: str = "com.erolabs.kms.muvluvgg", fail: bool = False) -> None:
        self.fg = fg
        self.fail = fail
        self.fid = 0
        self.closed = False
        self.last_backend = "fake"

    def capture_frame(self, *, timeout_s: float = 5.0, read_foreground: bool = False) -> CapturedFrame:
        if self.fail:
            raise CaptureError("device offline")
        self.fid += 1
        arr = np.full((720, 1280, 3), (self.fid * 7) % 255, dtype=np.uint8)
        arr[:360, :, :] = (arr[:360, :, :] + 60) % 255
        return CapturedFrame(
            frame_id=self.fid,
            monotonic_ms=int(time.monotonic() * 1000),
            width=1280,
            height=720,
            image_bgr=arr,
            foreground_package=self.fg if read_foreground else "",
            serial="DEV-A",
            raw_size_bytes=1280 * 720 * 4,
        )

    def close(self) -> None:
        self.closed = True


class MonitorTests(unittest.TestCase):
    def test_preview_channel_integrity_limits_and_generation(self) -> None:
        if np is None or Image is None:
            self.skipTest("numpy/PIL not installed")
        ch = SharedPreviewChannel(use_shared_memory=False)
        try:
            jpg = _make_jpeg_bytes()
            ok, reason = ch.publish(jpg, generation=2, frame_id=10, backend="fake")
            self.assertTrue(ok, reason)
            # Wrong generation returns None
            self.assertIsNone(ch.read_latest(expected_generation=1))
            pkt = ch.read_latest(expected_generation=2)
            self.assertIsNotNone(pkt)
            assert pkt is not None
            self.assertFalse(pkt.corrupted)
            self.assertEqual(pkt.frame_id, 10)
            # Reject invalid header and oversize payload
            ok_bad, _ = ch.publish(b"not-a-jpeg", generation=2, frame_id=11)
            self.assertFalse(ok_bad)
            ok_big, _ = ch.publish(b"\xff\xd8" + b"\x00" * (MAX_JPEG_BYTES + 10), generation=2, frame_id=12)
            self.assertFalse(ok_big)
        finally:
            ch.close()

    def test_monitor_static_frames_sensitive_mask_and_generation_switch(self) -> None:
        if np is None or Image is None:
            self.skipTest("numpy/PIL not installed")
        probes: list[_FakeProbe] = []

        def _factory(bound: BoundDevice) -> _FakeProbe:
            p = _FakeProbe(fg="com.android.settings" if "SENS" in bound.serial else "com.erolabs.kms.muvluvgg")
            probes.append(p)
            return p

        mon = DeviceMonitorService(probe_factory=_factory, max_fps=5)
        try:
            b1 = BoundDevice(adb_path=Path("adb.exe"), serial="DEV-A", state="device", model="", session_id="s1")
            mon.start(b1)
            time.sleep(0.35)
            snap = mon.snapshot(include_image=True, last_seq=0)
            self.assertTrue(snap["active"])
            self.assertTrue(snap["device_online"])
            self.assertGreaterEqual(snap["frame_id"], 1)
            self.assertTrue(snap["image"].startswith("data:image/jpeg;base64,"))

            # Pause preview keeps monitor active & online
            mon.set_paused(True)
            self.assertTrue(mon.snapshot(include_image=False)["paused"])
            mon.set_paused(False)

            # Switch to sensitive foreground device -> MUST mask image & bump generation
            gen_before = mon.generation
            b2 = BoundDevice(adb_path=Path("adb.exe"), serial="DEV-SENS", state="device", model="", session_id="s2")
            mon.start(b2)
            time.sleep(0.35)
            snap2 = mon.snapshot(include_image=True, last_seq=0)
            self.assertGreater(mon.generation, gen_before)
            self.assertEqual(snap2["foreground_state"], "sensitive")
            self.assertEqual(snap2["image"], "")
            self.assertTrue(probes[0].closed)
        finally:
            mon.close()
        self.assertTrue(all(p.closed for p in probes))

    def test_parse_current_frame_uses_classify_frame_and_box(self) -> None:
        if np is None or Image is None:
            self.skipTest("numpy/PIL not installed")
        from unittest.mock import patch
        from standalone.adapters.vision.types import Box, TextMatch, VisionResult, VisionStatus

        mon = DeviceMonitorService(
            probe_factory=lambda _b: _FakeProbe(fg="com.erolabs.kms.muvluvgg"),
            max_fps=5,
            resource_dir=Path("."),
        )
        try:
            b = BoundDevice(adb_path=Path("adb.exe"), serial="DEV-A", state="device", model="", session_id="sp")
            mon.start(b)
            time.sleep(0.25)
            fake_tm = TextMatch(text="主线关卡", box=Box(100, 120, 80, 30), score=0.98)
            fake_res = VisionResult(frame_id=1, status=VisionStatus.HIT, matches=(fake_tm,))
            with patch("standalone.adapters.vision.ocr.OcrEngine") as mock_ocr_cls:
                mock_ocr_cls.return_value.recognize.return_value = fake_res
                out = mon.parse_current_frame()
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["device_writes"], 0)
            self.assertEqual(len(out["boxes"]), 1)
            self.assertEqual(out["boxes"][0]["box"], [100, 120, 80, 30])
            self.assertEqual(out["boxes"][0]["label"], "主线关卡")
        finally:
            mon.close()


if __name__ == "__main__":
    unittest.main()
