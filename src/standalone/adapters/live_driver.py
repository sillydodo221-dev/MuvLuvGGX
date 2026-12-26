"""Minimal live ADB + vision driver for H07/H08 real-device pilot trials."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from ..engine.dispatch import PILOT_RETURN_HOME_PERMISSION, WriteGate, WriteIntent
from ..engine.steps import CancelToken, StepConfig, SystemMonotonicClock
from ..games.ggx.pages.home import (
    DEFAULT_GAME_PACKAGE,
    NAV_HOME_THRESHOLD,
    ROI_HOME_BOTTOM,
    ROI_HOME_HEADER,
    ROI_HOME_RIGHT,
    ROI_LEVEL_CARD,
    ROI_NAV_HOME,
    FrameObservation,
)
from ..games.ggx.pages.return_home import run_return_home
from .adb import BoundDevice
from .capture import CaptureError, CapturedFrame, MuMuIpcCapturer, ReadonlyAdbProbe
from .device_lock import UserWriterLock
from .vision.ocr import OcrEngine
from .vision.template import match_template
from .vision.types import Region, TemplateMatch, TextMatch, VisionStatus

FAST_SCAN_REGIONS: tuple[Region, ...] = (
    ROI_HOME_HEADER,
    ROI_HOME_BOTTOM,
    ROI_HOME_RIGHT,
    ROI_LEVEL_CARD,
    Region(260, 100, 760, 440),  # center modal / menu / network / login blockers
)

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def is_blank_frame(image_bgr: Any) -> bool:
    import numpy as np

    arr = np.asarray(image_bgr)
    if arr.size == 0:
        return True
    mean = float(arr.mean())
    std = float(arr.std())
    return mean < 5.0 or std < 2.0


class LiveVisionObserver:
    """Pairs ReadonlyAdbProbe (H02) with local PP-OCRv4 and OpenCV template matching (H03)."""

    def __init__(
        self,
        probe: ReadonlyAdbProbe,
        ocr: OcrEngine,
        *,
        nav_home_template: Path | None = None,
        nav_home_threshold: float = NAV_HOME_THRESHOLD,
        min_ocr_score: float = 0.5,
        fast_mode: bool = True,
        retain_last_frame: bool = False,
    ) -> None:
        self.probe = probe
        self.ocr = ocr
        self.nav_home_template = Path(nav_home_template) if nav_home_template is not None else None
        self.nav_home_threshold = float(nav_home_threshold)
        self.min_ocr_score = float(min_ocr_score)
        self.fast_mode = bool(fast_mode)
        self.retain_last_frame = bool(retain_last_frame)
        self.last_frame: CapturedFrame | None = None

    def observe_image(
        self,
        image_bgr: Any,
        *,
        frame_id: int,
        serial: str,
        foreground_package: str,
        source: str = "live",
    ) -> FrameObservation:
        if is_blank_frame(image_bgr):
            return FrameObservation(
                frame_id=frame_id,
                device_serial=serial,
                foreground_package=foreground_package,
                is_blank=True,
                source=source,
            )

        # Fast path: template match (<1ms) BEFORE OCR inference
        tpl_available = False
        nav_match: TemplateMatch | None = None
        if self.nav_home_template is not None and self.nav_home_template.is_file():
            tpl_available = True
            tpl_res = match_template(
                image_bgr,
                self.nav_home_template,
                frame_id=frame_id,
                roi=ROI_NAV_HOME,
                threshold=self.nav_home_threshold,
            )
            if tpl_res.status == VisionStatus.HIT and tpl_res.matches:
                first = tpl_res.matches[0]
                if isinstance(first, TemplateMatch):
                    nav_match = first

        if self.fast_mode:
            ocr_res = self.ocr.recognize(
                image_bgr,
                frame_id=frame_id,
                min_score=self.min_ocr_score,
                downscale=0.75,
            )
        else:
            ocr_res = self.ocr.recognize(image_bgr, frame_id=frame_id, min_score=self.min_ocr_score)
        if ocr_res.status in (VisionStatus.MISSING_MODEL, VisionStatus.INFERENCE_ERROR, VisionStatus.INVALID_ROI):
            return FrameObservation(
                frame_id=frame_id,
                device_serial=serial,
                foreground_package=foreground_package,
                read_error=f"ocr_{ocr_res.status.value}:{ocr_res.error}",
                source=source,
            )
        texts: tuple[TextMatch, ...] = tuple(m for m in ocr_res.matches if isinstance(m, TextMatch))

        return FrameObservation(
            frame_id=frame_id,
            device_serial=serial,
            foreground_package=foreground_package,
            texts=texts,
            nav_home_match=nav_match,
            nav_home_template_available=tpl_available,
            source=source,
        )

    def capture_and_observe(self, *, save_png_to: Path | None = None) -> tuple[CapturedFrame | None, FrameObservation]:
        try:
            frame = self.probe.capture_frame(read_foreground=True)
        except CaptureError as exc:
            self.last_frame = None
            return None, FrameObservation(
                frame_id=0,
                device_serial=self.probe.bound.serial,
                foreground_package="",
                read_error=str(exc),
                source="live",
            )
        self.last_frame = frame if self.retain_last_frame else None
        if save_png_to is not None:
            from PIL import Image

            save_png_to.parent.mkdir(parents=True, exist_ok=True)
            rgb = frame.image_bgr[:, :, ::-1]
            Image.fromarray(rgb).save(save_png_to)
        obs = self.observe_image(
            frame.image_bgr,
            frame_id=frame.frame_id,
            serial=frame.serial,
            foreground_package=frame.foreground_package,
            source="live",
        )
        return frame, obs


def _classify_adb_failure(stderr: bytes) -> str:
    txt = (stderr or b"").decode("utf-8", errors="replace").lower()
    if any(tok in txt for tok in ("not found", "offline", "no devices", "closed", "connection refused")):
        return "NOT_SENT"
    return "SENT_UNKNOWN"


def make_adb_tap_status_callback(bound: BoundDevice, *, timeout_s: float = 5.0):
    """Build an ADB tap/swipe/launch callback returning strict delivery tri-state (A03)."""

    def _exec(intent: WriteIntent) -> str:
        if intent.action_kind == "tap":
            cmd = [
                str(bound.adb_path), "-s", bound.serial, "shell", "input", "tap",
                str(int(intent.x)), str(int(intent.y)),
            ]
            tmo = timeout_s
        elif intent.action_kind == "swipe":
            cmd = [
                str(bound.adb_path), "-s", bound.serial, "shell", "input", "swipe",
                str(int(intent.x)), str(int(intent.y)),
                str(int(intent.x2)), str(int(intent.y2)),
                str(int(intent.duration_ms or 450)),
            ]
            tmo = max(timeout_s, 10.0)
        elif intent.action_kind == "launch_app":
            pkg = intent.package_name or DEFAULT_GAME_PACKAGE
            cmd = [
                str(bound.adb_path), "-s", bound.serial, "shell", "monkey",
                "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1",
            ]
            tmo = max(timeout_s, 15.0)
        else:
            return "NOT_SENT"
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=tmo,
                creationflags=CREATE_NO_WINDOW,
            )
            if proc.returncode == 0:
                return "SENT_OK"
            return _classify_adb_failure(proc.stderr)
        except subprocess.TimeoutExpired:
            # Process may already have sent input to device before timeout!
            return "SENT_UNKNOWN"
        except OSError:
            return "NOT_SENT"

    return _exec


def make_adb_tap_callback(bound: BoundDevice, *, timeout_s: float = 5.0):
    """Build a raw ADB tap callback intended strictly to sit behind WriteGate (H06)."""
    status_cb = make_adb_tap_status_callback(bound, timeout_s=timeout_s)

    def _tap(intent: WriteIntent) -> bool:
        if intent.action_kind != "tap":
            return False
        return status_cb(intent) == "SENT_OK"

    return _tap


def make_fast_tap_status_callback(
    bound: BoundDevice,
    *,
    mumu_ipc: MuMuIpcCapturer | None = None,
    cancel_token: CancelToken | None = None,
    timeout_s: float = 5.0,
):
    """Use MuMu IPC native touch when connected; preserve strict tri-state & never double-tap on UNKNOWN (A03)."""
    adb_status_cb = make_adb_tap_status_callback(bound, timeout_s=timeout_s)

    def _dispatch(intent: WriteIntent) -> str:
        if intent.action_kind in ("swipe", "launch_app"):
            return adb_status_cb(intent)
        if intent.action_kind != "tap":
            return "NOT_SENT"
        force_adb = intent.detail == "launch_title_start_adb"
        if mumu_ipc is not None and not force_adb:
            status = (
                mumu_ipc.tap_status(intent.x, intent.y)
                if hasattr(mumu_ipc, "tap_status")
                else ("SENT_OK" if mumu_ipc.tap(intent.x, intent.y) else "SENT_UNKNOWN")
            )
            if status == "SENT_OK":
                return "SENT_OK"
            if status == "SENT_UNKNOWN":
                # NEVER fall back to ADB when IPC may already have delivered touch_down!
                return "SENT_UNKNOWN"
        # Only fall back to ADB when IPC is strictly NOT_SENT (re-check cancel first)
        if cancel_token is not None and cancel_token.is_cancelled:
            return "NOT_SENT"
        return adb_status_cb(intent)

    return _dispatch


def make_fast_tap_callback(
    bound: BoundDevice,
    *,
    mumu_ipc: MuMuIpcCapturer | None = None,
    timeout_s: float = 5.0,
):
    """Use MuMu IPC native touch when connected; fall back to ADB ONLY on NOT_SENT (S02)."""
    status_cb = make_fast_tap_status_callback(bound, mumu_ipc=mumu_ipc, timeout_s=timeout_s)

    def _tap(intent: WriteIntent) -> bool:
        return status_cb(intent) == "SENT_OK"

    return _tap


def run_live_return_home_trial(
    bound: BoundDevice,
    resource_dir: Path,
    *,
    case_id: str = "H08-live",
    template_path: Path | None = None,
    expected_package: str = DEFAULT_GAME_PACKAGE,
    cancel_token: CancelToken | None = None,
    generation: int = 1,
    write_lock: UserWriterLock | None = None,
    observer: LiveVisionObserver | None = None,
    nav_home_threshold: float = NAV_HOME_THRESHOLD,
    config: StepConfig = StepConfig(deadline_ms=15_000, poll_interval_ms=150, confirm_frames=2, max_actions=1, max_stalled_polls=30),
) -> dict[str, Any]:
    """Run one single-tap return-home trial gated by UserWriterLock + WriteGate."""
    token = CancelToken() if cancel_token is None else cancel_token
    own_lock = write_lock is None
    lock = UserWriterLock() if own_lock else write_lock
    if own_lock:
        lock.acquire(
            session_id=bound.session_id,
            generation=generation,
            serial=bound.serial,
            adb_path=str(bound.adb_path),
        )
    own_probe: ReadonlyAdbProbe | None = None
    try:
        tpl = template_path if template_path is not None else (Path(resource_dir) / "image" / "nav_home.png")
        obs_driver = observer
        if obs_driver is None:
            own_probe = ReadonlyAdbProbe(bound)
            ocr = OcrEngine(Path(resource_dir))
            obs_driver = LiveVisionObserver(own_probe, ocr, nav_home_template=tpl, nav_home_threshold=nav_home_threshold)

        gate = WriteGate(
            lock=lock,
            bound_serial=bound.serial,
            expected_package=expected_package,
            generation=generation,
            cancel_token=token,
            granted_permissions=frozenset({PILOT_RETURN_HOME_PERMISSION}),
            write_cb=make_fast_tap_callback(bound, mumu_ipc=obs_driver.probe.mumu_ipc),
        )

        def _observe() -> FrameObservation:
            _frame, obs = obs_driver.capture_and_observe()
            return obs

        def _dispatch(recheck_obs: FrameObservation, xy: tuple[int, int]) -> tuple[bool, str]:
            intent = WriteIntent(
                action_kind="tap",
                x=int(xy[0]),
                y=int(xy[1]),
                detail="pilot_return_home",
                permission_key=PILOT_RETURN_HOME_PERMISSION,
                expected_frame_id=recheck_obs.frame_id,
                expected_generation=generation,
                expected_serial=bound.serial,
            )
            res = gate.submit(
                intent,
                current_serial=recheck_obs.device_serial,
                current_foreground=recheck_obs.foreground_package,
                current_frame_id=recheck_obs.frame_id,
                frame_valid=not recheck_obs.is_blank and not recheck_obs.read_error,
            )
            return res.executed, res.reason

        out = run_return_home(
            case_id=case_id,
            observe_fn=_observe,
            recheck_fn=_observe,
            dispatch_cb=_dispatch,
            expected_serial=bound.serial,
            expected_package=expected_package,
            clock=SystemMonotonicClock(),
            cancel_token=token,
            config=config,
        )
        out["gate_write_count"] = gate.write_count
        return out
    finally:
        if own_probe is not None:
            own_probe.close()
        if own_lock:
            lock.release()
