"""Read-only binary screencap and foreground probe with strict command allowlist (H02)."""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
import hashlib
from dataclasses import dataclass
import io
import os
from pathlib import Path
import re
import struct
import subprocess
import time
from typing import Any, Callable, Sequence

from .adb import BoundDevice

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
EXPECTED_WIDTH = 1280
EXPECTED_HEIGHT = 720
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DEFAULT_GAME_PACKAGE = "com.erolabs.kms.muvluvgg"

_FOCUS_RE = re.compile(r"(?:mCurrentFocus|mFocusedApp)\s*=[^\r\n]*?\s([a-zA-Z0-9_.]+)/[a-zA-Z0-9_.$]+")


@contextmanager
def _capture_slot(serial: str, timeout_s: float):
    """Serialize only the screen read, never OCR, sleeps or device writes."""
    if os.name != "nt":
        yield
        return
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    key = hashlib.sha256(serial.encode()).hexdigest()[:24]
    handle = kernel.CreateMutexW(None, False, "Local\\MuvStudio.Capture." + key)
    if not handle:
        raise CaptureError("capture_mutex_unavailable")
    try:
        if kernel.WaitForSingleObject(handle, max(1, int(timeout_s * 1000))) not in (0, 0x80):
            raise CaptureError("capture_mutex_timeout")
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


class CaptureError(Exception):
    """Base error for read-only screenshot and probe failures."""


class CaptureTimeoutError(CaptureError):
    """Raised when screencap or probe times out."""


class InvalidFrameError(CaptureError):
    """Raised when bytes are empty, truncated, non-PNG, or wrong dimensions."""


class OrientationError(InvalidFrameError):
    """Raised when a captured frame is portrait (720x1280) instead of landscape."""


class ReadonlyViolationError(CaptureError):
    """Raised when any non-readonly command is attempted via the readonly probe."""


@dataclass(frozen=True)
class CapturedFrame:
    frame_id: int
    monotonic_ms: int
    width: int
    height: int
    image_bgr: Any
    foreground_package: str
    serial: str
    raw_size_bytes: int


BinaryRunnerFn = Callable[[list[str], float], tuple[int, bytes, bytes]]


def default_binary_runner(cmd: list[str], timeout_s: float) -> tuple[int, bytes, bytes]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_s,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise CaptureTimeoutError(f"只读命令超时 ({timeout_s}s): {' '.join(cmd)}") from exc
    except OSError as exc:
        raise CaptureError(f"只读命令执行失败: {exc}") from exc
    return proc.returncode, (proc.stdout or b""), (proc.stderr or b"")


def assert_readonly_args(args: Sequence[str]) -> None:
    """Strictly allowlist only non-mutating ADB subcommands."""
    cleaned = [str(a) for a in args]
    # Strip leading `<adb_path> [-s <serial>]`
    if cleaned and (cleaned[0].lower().endswith(("adb", "adb.exe")) or os.sep in cleaned[0] or "/" in cleaned[0]):
        cleaned = cleaned[1:]
    if len(cleaned) >= 2 and cleaned[0] == "-s":
        cleaned = cleaned[2:]

    allowed_exact = (
        ["devices", "-l"],
        ["get-state"],
        ["exec-out", "screencap"],
        ["exec-out", "screencap", "-p"],
        ["shell", "wm", "size"],
        ["shell", "wm", "density"],
    )
    if cleaned in allowed_exact:
        return
    if cleaned[:3] == ["shell", "dumpsys", "window"] and len(cleaned) <= 4:
        return
    raise ReadonlyViolationError(f"只读探针拒绝非白名单命令: {cleaned!r}")


def decode_screencap_png(raw_bytes: bytes) -> Any:
    """Strictly decode raw PNG bytes into (720, 1280, 3) BGR uint8 numpy array."""
    if not raw_bytes:
        raise InvalidFrameError("截图为空帧 (0 bytes)")
    if not raw_bytes.startswith(PNG_SIGNATURE):
        raise InvalidFrameError("截图不是有效 PNG 数据（缺少 PNG 文件头）")

    import numpy as np
    from PIL import Image, ImageFile

    prev_truncated = ImageFile.LOAD_TRUNCATED_IMAGES
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            w, h = img.size
            if (w, h) == (EXPECTED_HEIGHT, EXPECTED_WIDTH):
                raise OrientationError(f"画面方向错误：收到竖屏 {w}x{h}，要求横屏 {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}")
            if (w, h) != (EXPECTED_WIDTH, EXPECTED_HEIGHT):
                raise InvalidFrameError(f"画面分辨率不符：收到 {w}x{h}，要求 {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}")
            rgb = img.convert("RGB")
            arr_bgr = np.asarray(rgb, dtype=np.uint8)[:, :, ::-1].copy()
    except (OrientationError, InvalidFrameError):
        raise
    except Exception as exc:
        raise InvalidFrameError(f"PNG 解码失败（可能为半包或损坏帧）: {exc}") from exc
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = prev_truncated

    if arr_bgr.shape != (EXPECTED_HEIGHT, EXPECTED_WIDTH, 3):
        raise InvalidFrameError(f"解码数组形状异常: {arr_bgr.shape}")
    return arr_bgr


def decode_screencap_raw(raw_bytes: bytes) -> Any:
    """Decode Android raw `exec-out screencap` RGBA buffer into (720, 1280, 3) BGR uint8."""
    if not raw_bytes or len(raw_bytes) < 12:
        raise InvalidFrameError(f"原始截图过短 ({len(raw_bytes)} bytes)")
    w, h, _fmt = struct.unpack_from("<3I", raw_bytes, 0)
    if w == 0 or h == 0 or w > 8192 or h > 8192:
        raise InvalidFrameError(f"原始截图头尺寸非法: {w}x{h}")
    if (w, h) == (EXPECTED_HEIGHT, EXPECTED_WIDTH):
        raise OrientationError(f"画面方向错误：收到竖屏 {w}x{h}，要求横屏 {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}")
    if (w, h) != (EXPECTED_WIDTH, EXPECTED_HEIGHT):
        raise InvalidFrameError(f"画面分辨率不符：收到 {w}x{h}，要求 {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}")

    expected_payload = w * h * 4
    header_len = len(raw_bytes) - expected_payload
    if header_len not in (12, 16):
        raise InvalidFrameError(f"原始截图长度不匹配: got={len(raw_bytes)} expected={expected_payload + 16}")

    import numpy as np

    rgba = np.frombuffer(raw_bytes, dtype=np.uint8, count=expected_payload, offset=header_len).reshape((h, w, 4))
    bgr = rgba[:, :, 2::-1].copy()
    return bgr


_MUMU_DLL_REL_CANDIDATES: tuple[str, ...] = (
    r"nx_main\sdk\external_renderer_ipc.dll",
    r"nx_device\15.0\shell\sdk\external_renderer_ipc.dll",
    r"shell\sdk\external_renderer_ipc.dll",
)


def _discover_mumu_ipc(adb_path: Path) -> tuple[Path, Path] | None:
    """Locate (mumu_root, external_renderer_ipc.dll) across MuMu 12/15 ADB layouts."""
    resolved = adb_path.resolve()
    # Check up to 4 parent directories to cover nx_main/adb.exe, shell/adb.exe, and nx_device/15.0/shell/adb.exe
    candidates: list[Path] = list(resolved.parents[:4])
    for cand in candidates:
        for rel in _MUMU_DLL_REL_CANDIDATES:
            dll = cand / Path(rel.replace("\\", os.sep))
            if dll.is_file():
                return cand, dll
    return None


def _discover_mumu_root(adb_path: Path) -> Path | None:
    """Locate MuMuPlayer root directory containing external_renderer_ipc.dll."""
    found = _discover_mumu_ipc(adb_path)
    return found[0] if found is not None else None


class MuMuIpcCapturer:
    """Optional Windows MuMu shared-memory capturer (~1-16ms per 1280x720 BGR frame).

    Cleanly unavailable on non-Windows hosts or non-MuMu ADB paths.
    """

    def __init__(self, mumu_root: Path, vm_index: int = 0, dll_path: Path | None = None) -> None:
        self.mumu_root = Path(mumu_root)
        self.vm_index = int(vm_index)
        self.dll_path = Path(dll_path) if dll_path is not None else (self.mumu_root / "nx_main" / "sdk" / "external_renderer_ipc.dll")
        self._lib: Any = None
        self._cid: int = 0
        self._buf: Any = None
        self._buf_len: int = 0

    @property
    def connected(self) -> bool:
        return self._cid > 0 and self._lib is not None

    def connect(self) -> bool:
        if self.connected:
            return True
        if os.name != "nt" or not self.dll_path.is_file():
            return False
        try:
            lib = ctypes.WinDLL(str(self.dll_path))
            lib.nemu_connect.argtypes = [ctypes.c_wchar_p, ctypes.c_int]
            lib.nemu_connect.restype = ctypes.c_int
            lib.nemu_disconnect.argtypes = [ctypes.c_int]
            lib.nemu_capture_display.argtypes = [
                ctypes.c_int,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_void_p,
            ]
            lib.nemu_capture_display.restype = ctypes.c_int
            if hasattr(lib, "nemu_input_event_touch_down"):
                lib.nemu_input_event_touch_down.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
                lib.nemu_input_event_touch_down.restype = ctypes.c_int
            if hasattr(lib, "nemu_input_event_touch_up"):
                lib.nemu_input_event_touch_up.argtypes = [ctypes.c_int, ctypes.c_int]
                lib.nemu_input_event_touch_up.restype = ctypes.c_int
            cid = int(lib.nemu_connect(str(self.mumu_root), self.vm_index))
            if cid <= 0:
                return False
            self._lib = lib
            self._cid = cid
            return True
        except Exception:
            self._lib = None
            self._cid = 0
            return False

    def _capture_bgr_once(self) -> tuple[Any, bool]:
        if not self.connected and not self.connect():
            raise CaptureError("MuMu IPC 未连接")
        w = ctypes.c_int(0)
        h = ctypes.c_int(0)
        rc = int(self._lib.nemu_capture_display(self._cid, 0, 0, ctypes.byref(w), ctypes.byref(h), None))
        if rc != 0 or w.value <= 0 or h.value <= 0:
            return None, True
        if (w.value, h.value) == (EXPECTED_HEIGHT, EXPECTED_WIDTH):
            raise OrientationError(f"画面方向错误：收到竖屏 {w.value}x{h.value}，要求横屏 {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}")
        if (w.value, h.value) != (EXPECTED_WIDTH, EXPECTED_HEIGHT):
            raise InvalidFrameError(f"画面分辨率不符：收到 {w.value}x{h.value}，要求 {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}")

        needed = w.value * h.value * 4
        if self._buf is None or self._buf_len != needed:
            self._buf = (ctypes.c_ubyte * needed)()
            self._buf_len = needed
        rc2 = int(self._lib.nemu_capture_display(self._cid, 0, needed, ctypes.byref(w), ctypes.byref(h), self._buf))
        if rc2 != 0:
            return None, True

        import numpy as np

        arr = np.frombuffer(self._buf, dtype=np.uint8).reshape((h.value, w.value, 4))
        # MuMu shared memory returns bottom-up RGBA; flip vertically and convert RGBA -> BGR
        return arr[::-1, :, 2::-1].copy(), False

    def capture_bgr(self) -> Any:
        was_connected = self.connected
        img, failed = self._capture_bgr_once()
        if not failed:
            return img
        if was_connected:
            self.close()
            if self.connect():
                img2, failed2 = self._capture_bgr_once()
                if not failed2:
                    return img2
        raise CaptureError("MuMu IPC 抓帧失败（含重连尝试）")

    def tap_status(self, x: int, y: int) -> str:
        """Send touch down/up via MuMu IPC and return exact delivery state (S02).

        Returns:
          - "NOT_SENT": safe to fall back (not connected / missing symbol / touch_down never accepted)
          - "SENT_OK": both touch_down and touch_up returned 0
          - "SENT_UNKNOWN": touch_down may have fired before error; caller MUST NOT double-tap!
        """
        if not self.connected and not self.connect():
            return "NOT_SENT"
        if not (hasattr(self._lib, "nemu_input_event_touch_down") and hasattr(self._lib, "nemu_input_event_touch_up")):
            return "NOT_SENT"
        down_attempted = False
        try:
            down_attempted = True
            r1 = int(self._lib.nemu_input_event_touch_down(self._cid, 0, int(x), int(y)))
            if r1 != 0:
                return "NOT_SENT"
            time.sleep(0.03)
            r2 = int(self._lib.nemu_input_event_touch_up(self._cid, 0))
            return "SENT_OK" if r2 == 0 else "SENT_UNKNOWN"
        except Exception:
            return "SENT_UNKNOWN" if down_attempted else "NOT_SENT"

    def tap(self, x: int, y: int) -> bool:
        """Send touch down/up via MuMu IPC (caller MUST sit behind WriteGate)."""
        return self.tap_status(x, y) == "SENT_OK"

    def close(self) -> None:
        if self._cid > 0 and self._lib is not None:
            try:
                self._lib.nemu_disconnect(self._cid)
            except Exception:
                pass
        self._cid = 0
        self._lib = None
        self._buf = None
        self._buf_len = 0

    def __enter__(self) -> MuMuIpcCapturer:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def verify_mumu_vm_binding(bound: BoundDevice, vm_index: int = 0) -> tuple[bool, str]:
    """Verify MuMu VM index matches the bound ADB serial port (S02).

    MuMu 12/15 assigns ADB port 16384 + 32 * vm_index by default.
    """
    serial = str(bound.serial or "").strip()
    if ":" not in serial:
        return False, f"unverified_non_tcp_serial:{serial}"
    host, _, raw_port = serial.rpartition(":")
    if host.lower() not in ("127.0.0.1", "localhost"):
        return False, f"unverified_remote_serial:{serial}"
    try:
        port = int(raw_port)
    except ValueError:
        return False, f"unverified_port:{serial}"
    expected_port = 16384 + 32 * int(vm_index)
    if port == expected_port:
        return True, f"port_matches_vm_{vm_index}"
    return False, f"mumu_vm_mismatch:serial_port={port},expected={expected_port},vm={vm_index}"


def parse_foreground_package(dumpsys_text: str) -> str:
    for line in dumpsys_text.splitlines():
        if "mCurrentFocus" in line or "mFocusedApp" in line:
            m = _FOCUS_RE.search(line)
            if m:
                return m.group(1)
    return ""


class ReadonlyAdbProbe:
    """Read-only ADB probe guaranteed to never emit input, lifecycle, or stale cached frames."""

    def __init__(
        self,
        bound: BoundDevice,
        *,
        runner: BinaryRunnerFn | None = None,
        clock_ms: Callable[[], int] | None = None,
        capture_mode: str = "auto",
        mumu_vm_index: int = 0,
        mumu_ipc: MuMuIpcCapturer | None = None,
    ) -> None:
        self.bound = bound
        self._runner = default_binary_runner if runner is None else runner
        self._has_custom_runner = runner is not None
        self._clock_ms = (lambda: int(time.monotonic() * 1000)) if clock_ms is None else clock_ms
        self._frame_seq = 0
        self.capture_mode = capture_mode
        self._mumu_ipc = mumu_ipc
        self._last_backend = ""
        self._mumu_binding_verified = False
        if self._mumu_ipc is None and not self._has_custom_runner and capture_mode in ("auto", "mumu_ipc"):
            mumu_info = _discover_mumu_ipc(self.bound.adb_path)
            if mumu_info is not None:
                mumu_root, dll_path = mumu_info
                ok_bind, _bind_reason = verify_mumu_vm_binding(self.bound, mumu_vm_index)
                if ok_bind:
                    self._mumu_ipc = MuMuIpcCapturer(mumu_root, vm_index=mumu_vm_index, dll_path=dll_path)
                    self._mumu_binding_verified = True
                elif capture_mode == "mumu_ipc":
                    raise CaptureError(_bind_reason)
            elif capture_mode == "mumu_ipc":
                raise CaptureError("mumu_ipc_dll_missing")
        elif self._mumu_ipc is not None:
            self._mumu_binding_verified = True

    @property
    def mumu_ipc(self) -> MuMuIpcCapturer | None:
        return self._mumu_ipc

    @property
    def last_backend(self) -> str:
        return self._last_backend

    def close(self) -> None:
        if self._mumu_ipc is not None:
            self._mumu_ipc.close()

    def __enter__(self) -> ReadonlyAdbProbe:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _exec_readonly(self, sub_args: list[str], timeout_s: float) -> tuple[bytes, str]:
        assert_readonly_args(sub_args)
        cmd = [str(self.bound.adb_path), "-s", self.bound.serial, *sub_args]
        rc, stdout_bytes, stderr_bytes = self._runner(cmd, timeout_s)
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        if rc != 0:
            raise CaptureError(f"只读命令失败 (rc={rc}): {stderr_text or 'no stderr'}")
        return stdout_bytes, stderr_text

    def run_raw_readonly(self, sub_args: list[str], timeout_s: float = 5.0) -> tuple[bytes, str]:
        """Public helper enforcing allowlist for any extra read-only query."""
        return self._exec_readonly(sub_args, timeout_s)

    def foreground_package(self, timeout_s: float = 5.0) -> str:
        stdout_bytes, _ = self._exec_readonly(["shell", "dumpsys", "window"], timeout_s)
        text = stdout_bytes.decode("utf-8", errors="replace")
        return parse_foreground_package(text)

    def capture_frame(self, *, timeout_s: float = 8.0, read_foreground: bool = False) -> CapturedFrame:
        with _capture_slot(self.bound.serial, timeout_s):
            image_bgr: Any = None
            raw_size = 0
            mode = self.capture_mode
            if self._has_custom_runner and mode == "auto":
                mode = "adb_png"

            if mode in ("auto", "mumu_ipc") and self._mumu_ipc is not None:
                try:
                    image_bgr = self._mumu_ipc.capture_bgr()
                    raw_size = EXPECTED_WIDTH * EXPECTED_HEIGHT * 4
                    self._last_backend = "mumu_ipc"
                except (OrientationError, InvalidFrameError):
                    raise
                except CaptureError:
                    if mode == "mumu_ipc":
                        raise
                    image_bgr = None

            if image_bgr is None and mode in ("auto", "adb_raw"):
                try:
                    raw_bytes, _ = self._exec_readonly(["exec-out", "screencap"], timeout_s)
                    image_bgr = decode_screencap_raw(raw_bytes)
                    raw_size = len(raw_bytes)
                    self._last_backend = "adb_raw"
                except OrientationError:
                    raise
                except (InvalidFrameError, CaptureError):
                    if mode == "adb_raw":
                        raise
                    image_bgr = None

            if image_bgr is None:
                raw_bytes, _ = self._exec_readonly(["exec-out", "screencap", "-p"], timeout_s)
                # Strict decode; raises InvalidFrameError / OrientationError without ever returning an old frame
                image_bgr = decode_screencap_png(raw_bytes)
                raw_size = len(raw_bytes)
                self._last_backend = "adb_png"

        fg = self.foreground_package() if read_foreground else ""
        self._frame_seq += 1
        return CapturedFrame(
            frame_id=self._frame_seq,
            monotonic_ms=int(self._clock_ms()),
            width=EXPECTED_WIDTH,
            height=EXPECTED_HEIGHT,
            image_bgr=image_bgr,
            foreground_package=fg,
            serial=self.bound.serial,
            raw_size_bytes=raw_size,
        )
