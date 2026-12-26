"""Tests for H02 read-only binary capture and command allowlist."""

from __future__ import annotations

import io
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import (
    CaptureTimeoutError,
    InvalidFrameError,
    OrientationError,
    ReadonlyAdbProbe,
    ReadonlyViolationError,
    assert_readonly_args,
    decode_screencap_png,
    parse_foreground_package,
)


def _make_png(w: int, h: int, color=(10, 20, 30)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


class CaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bound = BoundDevice(Path("adb.exe"), "TEST-SERIAL", "device", "Test", "sess1")

    def test_decode_valid_half_empty_non_png_portrait_and_wrong_size(self) -> None:
        try:
            import numpy as np  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("numpy/pillow not installed")

        valid = _make_png(1280, 720, (255, 0, 0))  # pure RGB red
        arr = decode_screencap_png(valid)
        self.assertEqual(arr.shape, (720, 1280, 3))
        # BGR order check: red pixel should have B=0, G=0, R=255
        self.assertEqual(tuple(int(x) for x in arr[0, 0]), (0, 0, 255))

        with self.assertRaises(InvalidFrameError):
            decode_screencap_png(b"")
        with self.assertRaises(InvalidFrameError):
            decode_screencap_png(b"not a png at all")
        with self.assertRaises(InvalidFrameError):
            decode_screencap_png(valid[: len(valid) // 2])
        with self.assertRaises(OrientationError):
            decode_screencap_png(_make_png(720, 1280))
        with self.assertRaises(InvalidFrameError):
            decode_screencap_png(_make_png(800, 600))

    def test_failure_never_returns_stale_frame_and_foreground_parsing(self) -> None:
        try:
            import numpy as np  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("numpy/pillow not installed")

        good_png = _make_png(1280, 720)
        seq = {"n": 0}

        def fake_runner(cmd: list[str], timeout_s: float):
            seq["n"] += 1
            if "dumpsys" in cmd:
                return 0, b"  mCurrentFocus=Window{123 u0 com.erolabs.kms.muvluvgg/MainActivity}\n", b""
            if seq["n"] == 1:
                return 0, good_png, b""
            if seq["n"] == 3:
                return 0, b"corrupt", b""
            raise CaptureTimeoutError("timed out")

        probe = ReadonlyAdbProbe(self.bound, runner=fake_runner, clock_ms=lambda: seq["n"] * 100)
        frame1 = probe.capture_frame(read_foreground=True)
        self.assertEqual(frame1.frame_id, 1)
        self.assertEqual(frame1.foreground_package, "com.erolabs.kms.muvluvgg")
        with self.assertRaises(InvalidFrameError):
            probe.capture_frame()
        with self.assertRaises(CaptureTimeoutError):
            probe.capture_frame()
        self.assertEqual(
            parse_foreground_package("mFocusedApp=AppWindowToken{abc com.example.app/.Home}"),
            "com.example.app",
        )

    def test_readonly_allowlist_blocks_all_mutations(self) -> None:
        for ok in (
            ["devices", "-l"],
            ["get-state"],
            ["exec-out", "screencap"],
            ["exec-out", "screencap", "-p"],
            ["shell", "dumpsys", "window"],
            ["shell", "wm", "size"],
            ["shell", "wm", "density"],
        ):
            assert_readonly_args(ok)

    def test_decode_screencap_raw_rgba_and_errors(self) -> None:
        import struct
        from standalone.adapters.capture import decode_screencap_raw

        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")

        # 16-byte header (w=1280, h=720, fmt=1, colorspace=1) + pure RGBA red
        header = struct.pack("<4I", 1280, 720, 1, 1)
        payload = np.zeros((720, 1280, 4), dtype=np.uint8)
        payload[:, :, 0] = 255  # R
        payload[:, :, 3] = 255  # A
        arr = decode_screencap_raw(header + payload.tobytes())
        self.assertEqual(arr.shape, (720, 1280, 3))
        self.assertEqual(tuple(int(x) for x in arr[0, 0]), (0, 0, 255))

        with self.assertRaises(InvalidFrameError):
            decode_screencap_raw(b"short")
        with self.assertRaises(InvalidFrameError):
            decode_screencap_raw(header + payload.tobytes()[:100])
        with self.assertRaises(OrientationError):
            p_hdr = struct.pack("<4I", 720, 1280, 1, 1)
            decode_screencap_raw(p_hdr + b"\x00" * (720 * 1280 * 4))

        probe = ReadonlyAdbProbe(self.bound, runner=lambda c, t: (0, b"", b""))
        for bad in (
            ["shell", "input", "tap", "100", "200"],
            ["shell", "input", "swipe", "0", "0", "100", "100"],
            ["shell", "input", "keyevent", "4"],
            ["shell", "am", "start", "-n", "com.erolabs.kms.muvluvgg/Main"],
            ["shell", "am", "force-stop", "com.erolabs.kms.muvluvgg"],
            ["shell", "monkey", "-p", "com.erolabs.kms.muvluvgg", "1"],
            ["connect", "127.0.0.1:16384"],
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ReadonlyViolationError):
                    probe.run_raw_readonly(bad)


    def test_mumu_ipc_discovery_layouts_and_auto_raw_fallback(self) -> None:
        import tempfile
        from standalone.adapters.capture import _discover_mumu_ipc

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # MuMu 15 nx_device layout
            adb15 = root / "nx_device" / "15.0" / "shell" / "adb.exe"
            dll15 = root / "nx_device" / "15.0" / "shell" / "sdk" / "external_renderer_ipc.dll"
            adb15.parent.mkdir(parents=True)
            dll15.parent.mkdir(parents=True)
            adb15.write_bytes(b"")
            dll15.write_bytes(b"")
            found15 = _discover_mumu_ipc(adb15)
            self.assertIsNotNone(found15)
            assert found15 is not None
            self.assertEqual(found15[1].resolve(), dll15.resolve())

            # MuMu 12 shell layout
            root12 = Path(td) / "m12"
            adb12 = root12 / "shell" / "adb.exe"
            dll12 = root12 / "shell" / "sdk" / "external_renderer_ipc.dll"
            adb12.parent.mkdir(parents=True)
            dll12.parent.mkdir(parents=True)
            adb12.write_bytes(b"")
            dll12.write_bytes(b"")
            found12 = _discover_mumu_ipc(adb12)
            self.assertIsNotNone(found12)
            assert found12 is not None
            self.assertEqual(found12[1].resolve(), dll12.resolve())

        try:
            import numpy as np  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("numpy/pillow not installed")

        good_png = _make_png(1280, 720, (0, 255, 0))

        def raw_invalid_runner(cmd: list[str], timeout_s: float):
            if cmd[-1] == "-p":
                return 0, good_png, b""
            return 0, b"bad-raw-header", b""

        # auto mode falls back from adb_raw InvalidFrameError -> adb_png
        probe_auto = ReadonlyAdbProbe(self.bound, runner=raw_invalid_runner, capture_mode="auto")
        probe_auto._has_custom_runner = False
        frame = probe_auto.capture_frame()
        self.assertEqual(probe_auto.last_backend, "adb_png")
        self.assertEqual((frame.width, frame.height), (1280, 720))

        # explicit adb_raw mode still raises InvalidFrameError
        probe_raw = ReadonlyAdbProbe(self.bound, runner=raw_invalid_runner, capture_mode="adb_raw")
        with self.assertRaises(InvalidFrameError):
            probe_raw.capture_frame()


if __name__ == "__main__":
    unittest.main(verbosity=2)
