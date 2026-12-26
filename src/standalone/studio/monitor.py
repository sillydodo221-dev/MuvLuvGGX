"""Read-only always-on emulator live monitor service (W01-W07)."""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import io
from pathlib import Path
import threading
import time
from typing import Any, Callable

from ..adapters.adb import BoundDevice
from ..adapters.capture import CaptureError, CapturedFrame, ReadonlyAdbProbe
from ..adapters.preview import SharedPreviewChannel
from ..games.ggx.pages.home import DEFAULT_GAME_PACKAGE

BACKOFF_SCHEDULE_S: tuple[int, ...] = (1, 2, 4, 8, 15)
STALE_COVER_MS = 3_000
STALE_CLEAR_MS = 10_000
DEFAULT_HEARTBEAT_S = 2.0
PREVIEW_WIDTH = 1280
PREVIEW_HEIGHT = 720
PREVIEW_JPEG_QUALITY = 80
MAX_PREVIEW_FPS = 30
DEFAULT_PREVIEW_FPS = 30
_PREVIEW_TARGET_CAP_BYTES = 768 * 1024

_SENSITIVE_PACKAGES = (
    "com.android.settings",
    "com.google.android.gms",
    "com.android.chrome",
    "com.tencent.mm",
    "com.tencent.mobileqq",
    "org.telegram",
)


def encode_preview_jpeg(image_bgr: Any, *, width: int = PREVIEW_WIDTH, height: int = PREVIEW_HEIGHT, quality: int = PREVIEW_JPEG_QUALITY) -> bytes:
    """Keep the native 720p resolution and encode fast JPEG via OpenCV (PIL fallback)."""
    q = max(40, min(92, int(quality)))
    try:
        import cv2

        h, w = image_bgr.shape[:2]
        frame = (
            cv2.resize(image_bgr, (int(width), int(height)), interpolation=cv2.INTER_LINEAR)
            if (w != int(width) or h != int(height))
            else image_bgr
        )
        ok, enc = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), q])
        if ok:
            data = enc.tobytes()
            if len(data) > _PREVIEW_TARGET_CAP_BYTES and q > 65:
                ok2, enc2 = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
                if ok2:
                    data = enc2.tobytes()
            if len(data) > _PREVIEW_TARGET_CAP_BYTES:
                ok3, enc3 = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 50])
                if ok3:
                    data = enc3.tobytes()
            return data
    except ImportError:
        pass

    from PIL import Image

    rgb = image_bgr[:, :, ::-1]
    img = Image.fromarray(rgb)
    resized = img if img.size == (int(width), int(height)) else img.resize((int(width), int(height)), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    resized.save(buf, format="JPEG", quality=q, optimize=False)
    data = buf.getvalue()
    if len(data) > _PREVIEW_TARGET_CAP_BYTES and q > 55:
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=55, optimize=False)
        data = buf.getvalue()
    return data


def _is_sensitive_foreground(pkg: str) -> bool:
    if not pkg:
        return False
    low = pkg.lower()
    if any(p in low for p in _SENSITIVE_PACKAGES):
        return True
    return False


ProbeFactory = Callable[[BoundDevice], ReadonlyAdbProbe]


class DeviceMonitorService:
    """Single-owner read-only monitor streaming 16:9 JPEG previews without touching game input."""

    def __init__(
        self,
        *,
        preview_channel: SharedPreviewChannel | None = None,
        probe_factory: ProbeFactory | None = None,
        max_fps: int = DEFAULT_PREVIEW_FPS,
        expected_package: str = DEFAULT_GAME_PACKAGE,
        resource_dir: Path | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self.channel = SharedPreviewChannel() if preview_channel is None else preview_channel
        self._probe_factory = probe_factory
        self._capture_mode = "auto"
        self._vm_index = 0
        self.expected_package = expected_package
        self.resource_dir = Path(resource_dir) if resource_dir is not None else None
        self._clock_ms = (lambda: int(time.monotonic() * 1000)) if clock_ms is None else clock_ms
        self._lock = threading.Lock()
        self._published = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._probe: ReadonlyAdbProbe | None = None
        self._bound: BoundDevice | None = None
        self._generation = 0
        self._active = False
        self._paused = False
        self._max_fps = max(1, min(MAX_PREVIEW_FPS, int(max_fps)))
        self._script_interval_ms: int | None = None
        self._device_online = False
        self._foreground_pkg = ""
        self._foreground_state = "unknown"  # "game" | "non_game" | "sensitive" | "unknown"
        self._last_frame_mono_ms = 0
        self._last_frame_id = 0
        self._last_error = ""
        self._last_backend = ""
        self._last_capture_ms = 0
        self._last_encode_ms = 0
        self._frames_captured = 0
        self._frames_dropped = 0
        self._stale_count = 0
        self._backoff_idx = 0
        self._last_heartbeat_mono = 0.0
        self._last_heartbeat_mono_ms = 0
        self._last_snapshot_frame: CapturedFrame | None = None
        self._last_boxes: list[dict[str, Any]] = []
        self._last_boxes_frame_id = 0
        self._last_parse: dict[str, Any] = {}
        self._frame_times: deque[float] = deque(maxlen=64)
        self._ocr: Any = None
        self._ocr_threads = 0
        self._ocr_fast = True
        self._ocr_lock = threading.Lock()
        self._mode_label = "monitor_readonly"

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def set_max_fps(self, max_fps: int) -> int:
        clamped = max(1, min(MAX_PREVIEW_FPS, int(max_fps)))
        with self._lock:
            self._max_fps = clamped
        return clamped

    def set_paused(self, paused: bool) -> bool:
        with self._lock:
            if self._paused != bool(paused):
                self._clear_preview_state_unlocked("", fg="", fg_state="unknown")
                self._last_frame_mono_ms = 0
                self._last_heartbeat_mono = 0.0
                self._last_heartbeat_mono_ms = 0
            self._paused = bool(paused)
            return self._paused

    def follow_script(self, interval_ms: int | None) -> None:
        """Limit preview work during a run without changing the idle FPS setting."""
        with self._lock:
            self._script_interval_ms = interval_ms

    def configure_ocr(self, *, threads: int, fast: bool) -> None:
        with self._ocr_lock:
            if threads != self._ocr_threads:
                self._ocr = None
                self._ocr_threads = threads
            self._ocr_fast = fast

    def start(self, bound: BoundDevice, *, max_fps: int | None = None,
              capture_mode: str = "auto", mumu_vm_index: int = 0) -> dict[str, Any]:
        """Start (or atomically switch) monitoring for a single bound device."""
        self.stop()
        with self._lock:
            self._generation += 1
            gen = self._generation
            self._bound = bound
            self._capture_mode = capture_mode
            self._vm_index = mumu_vm_index
            if max_fps is not None:
                self._max_fps = max(1, min(MAX_PREVIEW_FPS, int(max_fps)))
            self._stop_event = threading.Event()
            self._active = True
            self._paused = False
            self._device_online = False
            self._foreground_pkg = ""
            self._foreground_state = "unknown"
            self._last_frame_mono_ms = 0
            self._last_frame_id = 0
            self._last_error = ""
            self._last_backend = ""
            self._backoff_idx = 0
            self._last_heartbeat_mono = 0.0
            self._last_heartbeat_mono_ms = 0
            self._clear_preview_state_unlocked("", fg="", fg_state="unknown")
            t = threading.Thread(target=self._run_loop, args=(bound, gen, capture_mode, mumu_vm_index),
                                 daemon=True, name=f"muv-monitor-g{gen}")
            self._thread = t
            t.start()
        return self.snapshot(include_image=False)

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            t = self._thread
            self._active = False
            self._thread = None
            self._generation += 1
            self._probe = None
            self._last_frame_mono_ms = 0
            self._last_heartbeat_mono = 0.0
            self._last_heartbeat_mono_ms = 0
            self._clear_preview_state_unlocked("", fg="", fg_state="unknown")
        if t is not None and t.is_alive():
            t.join(timeout=2.0)
        # The capture thread owns the native handle and closes it in its finally block.
        self.channel.clear()

    def close(self) -> None:
        self.stop()
        with self._ocr_lock:
            self._ocr = None
        self.channel.close()

    def _clear_preview_state_unlocked(self, reason: str = "", *, fg: str = "", fg_state: str = "unknown") -> None:
        self.channel.clear()
        self._frame_times.clear()
        self._foreground_pkg = fg
        self._foreground_state = fg_state
        self._last_error = reason
        self._last_snapshot_frame = None
        self._last_boxes = []
        self._last_boxes_frame_id = 0
        self._last_parse = {}

    def _clear_sensitive_unlocked(self, reason: str, *, fg: str = "", fg_state: str = "sensitive") -> None:
        self._clear_preview_state_unlocked(reason, fg=fg, fg_state=fg_state)

    def _run_loop(self, bound: BoundDevice, gen: int, capture_mode: str, vm_index: int) -> None:
        probe: ReadonlyAdbProbe | None = None
        heartbeat = ThreadPoolExecutor(max_workers=1, thread_name_prefix="monitor-focus")
        focus = None
        try:
            try:
                probe = (self._probe_factory(bound) if self._probe_factory else
                         ReadonlyAdbProbe(bound, capture_mode=capture_mode, mumu_vm_index=vm_index))
            except Exception as exc:
                with self._lock:
                    if self._generation == gen:
                        self._active = False
                        self._last_error = f"{type(exc).__name__}: {exc}"[:180]
                return
            with self._lock:
                if self._generation != gen:
                    return
                self._probe = probe
                stop_event = self._stop_event

            next_tick = time.perf_counter()
            while not stop_event.is_set():
                with self._lock:
                    if self._generation != gen:
                        break
                    paused = self._paused
                    fps = self._max_fps
                    cur_fg_state = self._foreground_state
                    if self._script_interval_ms:
                        fps = min(fps, 1000 / self._script_interval_ms)

                if paused:
                    stop_event.wait(0.2)
                    continue

                now_mono = time.monotonic()
                cycle_started = time.perf_counter()

                # Capture one read-only frame; always verify foreground if not currently confirmed game
                try:
                    t_cap0 = time.perf_counter()
                    need_fg = (
                        cur_fg_state != "game"
                        or self._last_heartbeat_mono <= 0.0
                        or (now_mono - self._last_heartbeat_mono) >= DEFAULT_HEARTBEAT_S
                    )
                    # Refresh the foreground cache before expiry without stalling IPC.
                    # A missing, expired or invalidated cache still requires a synchronous check.
                    refreshed = None
                    if need_fg:
                        if focus is not None:
                            focus.cancel()
                            focus = None
                    elif focus is not None and focus.done():
                        result, focus = focus, None
                        refreshed = result.result()
                        self._last_heartbeat_mono = now_mono
                        self._last_heartbeat_mono_ms = self._clock_ms()
                    elif (focus is None and not self._probe_factory and self._last_backend == "mumu_ipc"
                          and now_mono - self._last_heartbeat_mono >= 0.65):
                        focus = heartbeat.submit(probe.foreground_package, timeout_s=1.0)
                    frame = probe.capture_frame(timeout_s=5.0, read_foreground=need_fg)
                    cap_ms = round((time.perf_counter() - t_cap0) * 1000)
                    if need_fg:
                        self._last_heartbeat_mono = time.monotonic()
                        self._last_heartbeat_mono_ms = self._clock_ms()
                except CaptureError as exc:
                    delay = BACKOFF_SCHEDULE_S[min(self._backoff_idx, len(BACKOFF_SCHEDULE_S) - 1)]
                    self._backoff_idx = min(self._backoff_idx + 1, len(BACKOFF_SCHEDULE_S) - 1)
                    with self._lock:
                        if self._generation == gen:
                            self._device_online = False
                            self._clear_sensitive_unlocked(str(exc)[:180], fg="", fg_state="unknown")
                        else:
                            return
                    stop_event.wait(delay)
                    continue
                except Exception as exc:
                    with self._lock:
                        if self._generation == gen:
                            self._device_online = False
                            self._clear_sensitive_unlocked(f"{type(exc).__name__}: {exc}"[:180], fg="", fg_state="unknown")
                    stop_event.wait(2.0)
                    continue

                # Check generation after capture (drop stale frame from switched/stopped session!)
                with self._lock:
                    if self._generation != gen:
                        break
                    if self._paused:
                        continue

                fg = frame.foreground_package if need_fg else (frame.foreground_package or self._foreground_pkg)
                if refreshed is not None:
                    fg = refreshed
                if _is_sensitive_foreground(fg):
                    fg_state = "sensitive"
                elif not fg:
                    fg_state = "unknown"
                elif fg == self.expected_package:
                    fg_state = "game"
                else:
                    fg_state = "non_game"

                # Strict M01 allowlist: only encode/display confirmed game foreground frames!
                if fg_state != "game":
                    reason = (
                        "sensitive_foreground_masked" if fg_state == "sensitive"
                        else f"foreground_masked:{fg_state}"
                    )
                    with self._lock:
                        if self._generation == gen and not self._paused:
                            self._device_online = True
                            self._clear_sensitive_unlocked(reason, fg=fg, fg_state=fg_state)
                            self._last_backend = getattr(probe, "last_backend", "")
                            self._last_capture_ms = cap_ms
                            self._last_frame_mono_ms = self._clock_ms()
                            self._last_frame_id = frame.frame_id
                            self._backoff_idx = 0
                else:
                    try:
                        t_enc0 = time.perf_counter()
                        jpg = encode_preview_jpeg(frame.image_bgr)
                        enc_ms = round((time.perf_counter() - t_enc0) * 1000)
                        with self._lock:
                            if self._generation != gen or self._paused:
                                continue
                            ok_pub, pub_reason = self.channel.publish(
                                jpg,
                                generation=gen,
                                frame_id=frame.frame_id,
                                mono_ms=frame.monotonic_ms,
                                width=PREVIEW_WIDTH,
                                height=PREVIEW_HEIGHT,
                                backend=getattr(probe, "last_backend", ""),
                            )
                    except Exception as exc:
                        ok_pub, pub_reason = False, f"encode_error:{type(exc).__name__}"
                        enc_ms = 0

                    with self._lock:
                        if self._generation == gen and not self._paused:
                            self._device_online = True
                            self._foreground_pkg = fg
                            self._foreground_state = fg_state
                            self._last_backend = getattr(probe, "last_backend", "")
                            self._last_capture_ms = cap_ms
                            self._last_encode_ms = enc_ms
                            self._last_frame_mono_ms = self._clock_ms()
                            self._last_frame_id = frame.frame_id
                            self._last_snapshot_frame = frame
                            self._backoff_idx = 0
                            if ok_pub:
                                self._frames_captured += 1
                                self._frame_times.append(time.perf_counter())
                                self._published.notify_all()
                                self._last_error = ""
                            else:
                                self._frames_dropped += 1
                                self._last_error = pub_reason

                # Respect target preview fps cap (start-to-start, no backlog, crisp 30 FPS pacing)
                target_period_s = 1.0 / max(1, fps)
                next_tick = max(next_tick + target_period_s, cycle_started + target_period_s * 0.85)
                remain_s = next_tick - time.perf_counter()
                if remain_s > 0.001:
                    stop_event.wait(remain_s)
        finally:
            heartbeat.shutdown(wait=False, cancel_futures=True)
            if probe is not None:
                try:
                    probe.close()
                except Exception:
                    pass
                with self._lock:
                    if self._probe is probe:
                        self._probe = None

    def parse_current_frame(self) -> dict[str, Any]:
        """Explicit user-triggered read-only OCR parse of the latest captured frame (0 writes)."""
        with self._lock:
            active = self._active
            paused = self._paused
            frame = self._last_snapshot_frame
            gen = self._generation
            fg_state = self._foreground_state
            fg_cached = self._foreground_pkg
            last_mono = self._last_frame_mono_ms
            hb_mono = self._last_heartbeat_mono_ms
            now_ms = self._clock_ms()
            if active and last_mono > 0 and (now_ms - last_mono) >= STALE_CLEAR_MS:
                self._clear_preview_state_unlocked("frame_stale_cleared", fg="", fg_state="unknown")
                return {"ok": False, "error": "frame_stale_cleared", "device_writes": 0}
        if not active or paused:
            return {"ok": False, "error": "monitor_stopped" if not active else "monitor_paused", "device_writes": 0}
        if frame is None:
            return {"ok": False, "error": "no_frame_available", "device_writes": 0}
        if fg_state != "game":
            return {"ok": False, "error": f"foreground_masked:{fg_state}", "device_writes": 0}
        if last_mono <= 0 or (now_ms - last_mono) >= STALE_COVER_MS:
            return {"ok": False, "error": "frame_stale_blocked", "device_writes": 0}
        if hb_mono > 0 and (now_ms - hb_mono) >= int(DEFAULT_HEARTBEAT_S * 1000) * 2:
            return {"ok": False, "error": "foreground_heartbeat_stale", "device_writes": 0}
        if self.resource_dir is None:
            return {"ok": False, "error": "missing_resource_dir", "device_writes": 0}

        try:
            from ..adapters.live_driver import LiveVisionObserver
            from ..adapters.vision.ocr import OcrEngine
            from ..games.ggx.pages.home import classify_frame

            with self._ocr_lock:
                if self._ocr is None:
                    self._ocr = OcrEngine(self.resource_dir, intra_op_threads=self._ocr_threads or None)
                ocr = self._ocr
                fast = self._ocr_fast
            tpl = self.resource_dir / "image" / "nav_home.png"
            with self._lock:
                probe = self._probe
            if probe is None:
                return {"ok": False, "error": "monitor_stopped", "device_writes": 0}
            obs_drv = LiveVisionObserver(probe, ocr, nav_home_template=tpl, fast_mode=fast)
            obs = obs_drv.observe_image(
                frame.image_bgr,
                frame_id=frame.frame_id,
                serial=frame.serial,
                foreground_package=frame.foreground_package or fg_cached,
                source="monitor_parse",
            )
            if obs.read_error or obs.is_blank:
                return {"ok": False, "error": obs.read_error or "blank_frame", "device_writes": 0}
            page_cls = classify_frame(obs, expected_package=self.expected_package)
            page_name = getattr(page_cls, "page", str(page_cls))
            joined_ocr = " ".join(t.text for t in obs.texts)
            sensitive_hit = (
                page_name == "blocker:login_or_title"
                or any(m in joined_ocr.lower() for m in ("输入密码", "密码", "password", "验证码", "绑定手机", "账号登录", "邮箱"))
            )
            boxes = []
            for tm in obs.texts[:24]:
                r = tm.box
                boxes.append({
                    "label": tm.text[:24],
                    "box": [int(r.x), int(r.y), int(r.w), int(r.h)],
                    "score": round(float(tm.score), 3),
                })
            result = {
                "ok": True,
                "generation": gen,
                "frame_id": frame.frame_id,
                "page": page_name,
                "reason": getattr(page_cls, "reason", ""),
                "text_count": len(obs.texts),
                "ocr_threads": ocr.intra_op_threads,
                "ocr_fast_mode": fast,
                "texts": [t.text[:40] for t in obs.texts[:16]],
                "boxes": boxes,
                "device_writes": 0,
            }
            with self._lock:
                post_now = self._clock_ms()
                if (
                    self._generation != gen
                    or not self._active
                    or self._paused
                    or self._foreground_state != "game"
                    or self._last_snapshot_frame is None
                    or self._last_frame_id < frame.frame_id
                    or self._last_frame_mono_ms <= 0
                    or (post_now - self._last_frame_mono_ms) >= STALE_COVER_MS
                    or (post_now - last_mono) >= STALE_COVER_MS
                ):
                    return {"ok": False, "error": "monitor_context_changed", "device_writes": 0}
                if sensitive_hit:
                    self._clear_preview_state_unlocked("sensitive_in_frame_masked", fg=self._foreground_pkg, fg_state="sensitive")
                    return {"ok": False, "error": "sensitive_in_frame_masked", "device_writes": 0}
                self._last_boxes = boxes
                self._last_boxes_frame_id = frame.frame_id
                self._last_parse = result
            return result
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "device_writes": 0}

    def snapshot(self, *, include_image: bool = True, last_seq: int = 0, wait_ms: int = 0) -> dict[str, Any]:
        with self._published:
            # The UI and capture timers drift. If a poll is early, briefly wait for
            # the next JPEG instead of missing an entire refresh cycle.
            if (wait_ms > 0 and include_image and last_seq and self.channel.seq == last_seq
                    and self._active and not self._paused and self._foreground_state == "game"
                    and self._last_backend == "mumu_ipc"):
                self._published.wait(min(wait_ms, 20) / 1000)
            now_ms = self._clock_ms()
            age_ms = (now_ms - self._last_frame_mono_ms) if self._last_frame_mono_ms > 0 else -1
            stale_level = "none"
            if self._active and age_ms >= STALE_CLEAR_MS:
                stale_level = "clear"
                self._clear_preview_state_unlocked(self._last_error, fg="", fg_state="unknown")
            elif self._active and age_ms >= STALE_COVER_MS:
                stale_level = "cover"

            gen = self._generation
            active = self._active
            paused = self._paused
            serial = self._bound.serial if self._bound is not None else ""
            fg_state = self._foreground_state
            cutoff = time.perf_counter() - 2.0
            while self._frame_times and self._frame_times[0] < cutoff:
                self._frame_times.popleft()
            samples = self._frame_times
            actual_fps = 0.0
            if active and not paused and len(samples) >= 2 and age_ms < max(1100, 2500 / self._max_fps):
                elapsed = max(0.001, samples[-1] - samples[0])
                actual_fps = round((len(samples) - 1) / elapsed, 1)
            pkt = None
            channel_seq = self.channel.seq
            if (include_image and active and not paused and stale_level != "clear" and fg_state == "game"
                    and (not last_seq or last_seq != channel_seq)):
                pkt = self.channel.read_latest(expected_generation=gen)
            visible_ok = active and not paused and fg_state == "game" and stale_level == "none"
            if visible_ok and pkt is not None and not pkt.corrupted and pkt.frame_id == self._last_frame_id:
                frame_boxes = list(self._last_boxes) if self._last_boxes_frame_id == pkt.frame_id else []
            elif visible_ok and pkt is None:
                frame_boxes = list(self._last_boxes) if self._last_boxes_frame_id == self._last_frame_id else []
            else:
                frame_boxes = []
            state = {
                "active": active,
                "paused": paused,
                "generation": gen,
                "serial": serial,
                "mode": self._mode_label,
                "device_online": self._device_online,
                "foreground_package": self._foreground_pkg if fg_state == "game" else "",
                "foreground_state": fg_state,
                "foreground_age_ms": (now_ms - self._last_heartbeat_mono_ms) if self._last_heartbeat_mono_ms > 0 else -1,
                "frame_id": pkt.frame_id if (pkt is not None and not pkt.corrupted) else self._last_frame_id,
                "age_ms": age_ms,
                "stale_level": stale_level,
                "backend": self._last_backend,
                "capture_mode": self._capture_mode,
                "mumu_vm_index": self._vm_index,
                "capture_ms": self._last_capture_ms,
                "encode_ms": self._last_encode_ms,
                "max_fps": self._max_fps,
                "actual_fps": actual_fps,
                "frames_captured": self._frames_captured,
                "frames_dropped": self._frames_dropped,
                "error": self._last_error,
                "boxes": frame_boxes,
                "last_parse": dict(self._last_parse) if (self._last_parse and visible_ok) else None,
            }

        if pkt is not None and not pkt.corrupted:
            state["seq"] = pkt.seq
            state["width"] = pkt.width
            state["height"] = pkt.height
            state["image_changed"] = (pkt.seq != last_seq)
            state["image"] = pkt.to_data_url() if (pkt.seq != last_seq or last_seq == 0) else ""
        else:
            state["seq"] = channel_seq if not include_image else last_seq
            state["width"] = PREVIEW_WIDTH
            state["height"] = PREVIEW_HEIGHT
            state["image_changed"] = False
            state["image"] = ""
            if pkt is not None and pkt.corrupted:
                state["error"] = "preview_frame_corrupted"
        return state
