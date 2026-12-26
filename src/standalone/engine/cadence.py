"""Unified script capture cadence scheduler with dynamic speed updates (Q02/Q03)."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Any, Callable

from .steps import CancelToken, MonotonicClock, SystemMonotonicClock

ALLOWED_CAPTURE_INTERVALS_MS: tuple[int, ...] = (150, 250, 500, 1000)
DEFAULT_SCRIPT_CAPTURE_INTERVAL_MS = 250
MAX_PREVIEW_FPS = 30
DEFAULT_PREVIEW_MAX_FPS = 30
DEFAULT_UI_EVENT_POLL_MS = 150


def normalize_capture_interval_ms(value: Any, *, fallback: int = DEFAULT_SCRIPT_CAPTURE_INTERVAL_MS) -> int:
    try:
        iv = int(value)
    except (TypeError, ValueError):
        return fallback
    if iv in ALLOWED_CAPTURE_INTERVALS_MS:
        return iv
    # Clamp strictly to nearest supported preset
    return min(ALLOWED_CAPTURE_INTERVALS_MS, key=lambda c: abs(c - iv))


@dataclass(frozen=True)
class CadenceSample:
    cycle_index: int
    start_ms: int
    capture_ms: int
    ocr_ms: int
    decide_ms: int
    wait_ms: int
    target_interval_ms: int
    backend: str = ""
    bottleneck: str = "none"  # "none" | "capture" | "ocr" | "safety_wait"

    @property
    def work_ms(self) -> int:
        return self.capture_ms + self.ocr_ms + self.decide_ms

    @property
    def total_ms(self) -> int:
        return self.work_ms + self.wait_ms

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_index": self.cycle_index,
            "start_ms": self.start_ms,
            "capture_ms": self.capture_ms,
            "ocr_ms": self.ocr_ms,
            "decide_ms": self.decide_ms,
            "wait_ms": self.wait_ms,
            "work_ms": self.work_ms,
            "target_interval_ms": self.target_interval_ms,
            "backend": self.backend,
            "bottleneck": self.bottleneck,
        }


@dataclass
class CadenceScheduler:
    """Schedules observe cycles with start-to-start cadence, zero backlog catch-up, and instant stop."""

    _interval_ms: int = DEFAULT_SCRIPT_CAPTURE_INTERVAL_MS
    _version: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _wake: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _next_start_ms: int | None = field(default=None, init=False, repr=False)
    _cycle_index: int = field(default=0, init=False, repr=False)
    _last_sample: CadenceSample | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._interval_ms = normalize_capture_interval_ms(self._interval_ms)

    @property
    def interval_ms(self) -> int:
        with self._lock:
            return self._interval_ms

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    @property
    def last_sample(self) -> CadenceSample | None:
        with self._lock:
            return self._last_sample

    def set_interval_ms(
        self,
        new_interval_ms: int,
        *,
        version: int | None = None,
        last_cycle_start_ms: int | None = None,
        now_ms: int | None = None,
    ) -> tuple[bool, int, int]:
        """Update target capture interval; ignores stale versioned commands.

        Returns (applied, active_interval_ms, active_version).
        """
        clamped = normalize_capture_interval_ms(new_interval_ms, fallback=self._interval_ms)
        with self._lock:
            if version is not None and version <= self._version:
                return False, self._interval_ms, self._version
            self._interval_ms = clamped
            self._version = (version if version is not None else self._version + 1)
            if last_cycle_start_ms is not None and now_ms is not None:
                self._next_start_ms = max(now_ms, last_cycle_start_ms + clamped)
            elif self._next_start_ms is not None and now_ms is not None:
                # Re-anchor downward immediately when speeding up
                self._next_start_ms = min(self._next_start_ms, now_ms + clamped)
            self._wake.set()
            return True, self._interval_ms, self._version

    def notify_stop(self) -> None:
        """Immediately wake any sleeping waiter (used on CancelToken.cancel)."""
        self._wake.set()

    def compute_wait_ms(
        self,
        *,
        cycle_start_ms: int,
        now_ms: int,
        safety_not_before_ms: int = 0,
    ) -> int:
        """Compute non-negative wait before next cycle start (no backlog burst)."""
        with self._lock:
            target = cycle_start_ms + self._interval_ms
        if safety_not_before_ms > target:
            target = safety_not_before_ms
        return max(0, int(target - now_ms))

    def record_sample(
        self,
        *,
        start_ms: int,
        capture_ms: int,
        ocr_ms: int,
        decide_ms: int,
        wait_ms: int,
        backend: str = "",
        safety_held: bool = False,
    ) -> CadenceSample:
        with self._lock:
            self._cycle_index += 1
            idx = self._cycle_index
            target = self._interval_ms
        work = max(0, capture_ms) + max(0, ocr_ms) + max(0, decide_ms)
        if safety_held:
            bottleneck = "safety_wait"
        elif work > target:
            bottleneck = "capture" if capture_ms >= ocr_ms else "ocr"
        else:
            bottleneck = "none"
        sample = CadenceSample(
            cycle_index=idx,
            start_ms=int(start_ms),
            capture_ms=max(0, int(capture_ms)),
            ocr_ms=max(0, int(ocr_ms)),
            decide_ms=max(0, int(decide_ms)),
            wait_ms=max(0, int(wait_ms)),
            target_interval_ms=target,
            backend=backend,
            bottleneck=bottleneck,
        )
        with self._lock:
            self._last_sample = sample
        return sample

    def wait_until_next(
        self,
        *,
        cycle_start_ms: int,
        clock: MonotonicClock | None = None,
        cancel_token: CancelToken | None = None,
        safety_not_before_ms: int = 0,
        deadline_ms: int | None = None,
        chunk_ms: int = 50,
    ) -> int:
        """Interruptibly sleep until the next cycle start (respects dynamic speed changes & stop)."""
        clk = SystemMonotonicClock() if clock is None else clock
        waited_total = 0
        is_fake_clock = not isinstance(clk, SystemMonotonicClock)

        while True:
            if cancel_token is not None and cancel_token.is_cancelled:
                return waited_total
            now_ms = clk.now_ms()
            remain = self.compute_wait_ms(
                cycle_start_ms=cycle_start_ms,
                now_ms=now_ms,
                safety_not_before_ms=safety_not_before_ms,
            )
            if deadline_ms is not None:
                remain = min(remain, deadline_ms - now_ms)
            if remain <= 0:
                return waited_total

            if is_fake_clock:
                # Virtual clock advances in one step unless stopped
                clk.sleep_ms(remain)
                waited_total += remain
                return waited_total

            step = min(remain, max(10, int(chunk_ms)))
            self._wake.clear()
            woken = self._wake.wait(timeout=step / 1000.0)
            after_ms = clk.now_ms()
            waited_total += max(0, after_ms - now_ms)
            if woken:
                # Re-evaluate immediately (either stop or interval change)
                continue


def effective_preview_fps(script_interval_ms: int, preview_max_fps: int) -> float:
    """Effective preview FPS is bounded by min(business_fps, display_cap_fps)."""
    script_fps = 1000.0 / max(1, normalize_capture_interval_ms(script_interval_ms))
    cap = max(1, int(preview_max_fps))
    return round(min(script_fps, float(cap)), 2)


def run_cadence_simulation(
    *,
    duration_ms: int,
    work_ms: int,
    interval_ms: int,
    target_appear_ms: int | None = None,
    sleep_hook: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Deterministic virtual-clock simulation helper for Q02/Q03 verification."""
    from .steps import FakeMonotonicClock

    clk = FakeMonotonicClock(0)
    sched = CadenceScheduler(interval_ms)
    starts: list[int] = []
    first_seen_start: int | None = None
    first_seen_done: int | None = None

    while clk.now_ms() < duration_ms:
        t0 = clk.now_ms()
        starts.append(t0)
        if target_appear_ms is not None and first_seen_start is None and t0 >= target_appear_ms:
            first_seen_start = t0
            first_seen_done = t0 + work_ms
        clk.sleep_ms(work_ms)
        wait = sched.compute_wait_ms(cycle_start_ms=t0, now_ms=clk.now_ms())
        if sleep_hook is not None and wait > 0:
            sleep_hook(wait)
        clk.sleep_ms(wait)

    return {
        "interval_ms": sched.interval_ms,
        "work_ms": work_ms,
        "duration_ms": duration_ms,
        "cycle_count": len(starts),
        "starts": starts,
        "first_seen_start_ms": first_seen_start,
        "first_seen_done_ms": first_seen_done,
    }
