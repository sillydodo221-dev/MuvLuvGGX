"""Unified read-only guard monitor and single recovery coordinator (K08)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..contracts import TaskStatus
from .steps import CancelToken, FakeMonotonicClock, MonotonicClock


@dataclass(frozen=True)
class GuardReport:
    kind: str  # "ok" | "offline" | "loading_timeout" | "stuck_timeout" | "wrong_foreground" | "network_error"
    detail: str
    elapsed_ms: int


class GuardMonitor:
    """Read-only anomaly detector. Emits reports only; holds NO write handles."""

    def __init__(self, *, load_timeout_ms: int = 25_000, stuck_timeout_ms: int = 25_000) -> None:
        self.load_timeout_ms = load_timeout_ms
        self.stuck_timeout_ms = stuck_timeout_ms
        self._load_since: int | None = None
        self._stuck_key: str = ""
        self._stuck_since: int | None = None

    def inspect(
        self,
        *,
        now_ms: int,
        online: bool,
        foreground_ok: bool,
        network_error: bool,
        is_loading: bool,
        state_key: str,
    ) -> GuardReport:
        if not online:
            return GuardReport("offline", "device_offline", now_ms)
        if network_error:
            return GuardReport("network_error", "network_error_dialog", now_ms)
        if not foreground_ok:
            return GuardReport("wrong_foreground", "game_not_in_foreground", now_ms)
        if is_loading:
            if self._load_since is None:
                self._load_since = now_ms
            if now_ms - self._load_since >= self.load_timeout_ms:
                return GuardReport("loading_timeout", f"loading_exceeded_{self.load_timeout_ms}ms", now_ms - self._load_since)
            return GuardReport("ok", "loading_within_budget", now_ms - self._load_since)
        self._load_since = None

        if state_key:
            if state_key != self._stuck_key:
                self._stuck_key = state_key
                self._stuck_since = now_ms
            elif self._stuck_since is not None and now_ms - self._stuck_since >= self.stuck_timeout_ms:
                return GuardReport("stuck_timeout", f"stuck_on_{state_key}", now_ms - self._stuck_since)
        else:
            self._stuck_key = ""
            self._stuck_since = None
        return GuardReport("ok", "healthy", 0)


@dataclass(frozen=True)
class RecoveryOutcome:
    ok: bool
    status: TaskStatus
    reason: str
    attempts_used: int
    restarts: int
    emulator_launches: int


class RecoveryCoordinator:
    """Single shared recovery decision point across guard and task flows."""

    def __init__(
        self,
        *,
        mode: str = "wait",
        bound_serial: str,
        max_retries: int = 2,
        cooldown_ms: int = 5_000,
        timeout_ms: int = 180_000,
        verified_emulator_instance: bool = False,
        clock: MonotonicClock | None = None,
        cancel_token: CancelToken | None = None,
        wait_probe_fn: Callable[[], bool] | None = None,
        restart_app_fn: Callable[[str], bool] | None = None,
        stop_app_fn: Callable[[str], bool] | None = None,
        launch_emulator_fn: Callable[[str], bool] | None = None,
    ) -> None:
        self.mode = mode
        self.bound_serial = bound_serial
        self.max_retries = max_retries
        self.cooldown_ms = cooldown_ms
        self.timeout_ms = timeout_ms
        self.verified_emulator_instance = verified_emulator_instance
        self.clock = FakeMonotonicClock() if clock is None else clock
        self.cancel_token = CancelToken() if cancel_token is None else cancel_token
        self._wait_probe_fn = wait_probe_fn
        self._restart_app_fn = restart_app_fn
        self._stop_app_fn = stop_app_fn
        self._launch_emulator_fn = launch_emulator_fn
        self.attempts_used = 0
        self.restarts = 0
        self.emulator_launches = 0
        self._last_attempt_ms: int | None = None

    def recover(self, report: GuardReport, *, target_serial: str | None = None) -> RecoveryOutcome:
        serial = self.bound_serial if target_serial is None else target_serial
        if serial != self.bound_serial:
            return RecoveryOutcome(False, TaskStatus.BLOCKED, f"wrong_device:{serial}", self.attempts_used, self.restarts, self.emulator_launches)
        if self.cancel_token.is_cancelled:
            return RecoveryOutcome(False, TaskStatus.STOPPED, self.cancel_token.reason, self.attempts_used, self.restarts, self.emulator_launches)
        if self.attempts_used >= self.max_retries:
            return RecoveryOutcome(False, TaskStatus.RECOVERY, "retry_budget_exhausted", self.attempts_used, self.restarts, self.emulator_launches)

        now = self.clock.now_ms()
        if self._last_attempt_ms is not None and now - self._last_attempt_ms < self.cooldown_ms:
            return RecoveryOutcome(False, TaskStatus.RECOVERY, "recovery_in_cooldown", self.attempts_used, self.restarts, self.emulator_launches)

        self.attempts_used += 1
        self._last_attempt_ms = now

        # wait mode: ZERO stop_app, start_app, or launch_emulator calls
        if self.mode == "wait":
            probe = self._wait_probe_fn
            if probe is not None and probe():
                return RecoveryOutcome(True, TaskStatus.SUCCESS, "recovered_by_wait", self.attempts_used, self.restarts, self.emulator_launches)
            return RecoveryOutcome(False, TaskStatus.RECOVERY, f"wait_failed:{report.kind}", self.attempts_used, self.restarts, self.emulator_launches)

        # restart mode: strictly bound to target_serial; emulator launch requires verified flag
        if report.kind == "offline" and self.verified_emulator_instance and self._launch_emulator_fn is not None:
            if self.cancel_token.is_cancelled:
                return RecoveryOutcome(False, TaskStatus.STOPPED, self.cancel_token.reason, self.attempts_used, self.restarts, self.emulator_launches)
            self._launch_emulator_fn(self.bound_serial)
            self.emulator_launches += 1

        if self._stop_app_fn is not None:
            self._stop_app_fn(self.bound_serial)
        if self._restart_app_fn is not None:
            ok = bool(self._restart_app_fn(self.bound_serial))
            self.restarts += 1
            if ok and not self.cancel_token.is_cancelled:
                return RecoveryOutcome(True, TaskStatus.SUCCESS, "recovered_by_restart", self.attempts_used, self.restarts, self.emulator_launches)
        return RecoveryOutcome(False, TaskStatus.RECOVERY, f"restart_failed:{report.kind}", self.attempts_used, self.restarts, self.emulator_launches)
