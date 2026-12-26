"""Single serialized write gate enforcing all 7 pre-write invariants (H06)."""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Callable, Union

from ..adapters.device_lock import UserWriterLock
from .steps import CancelToken

PILOT_RETURN_HOME_PERMISSION = "pilot.return_home_tap"
LAUNCH_APP_PERMISSION = "live.launch_app"
DELIVERY_NOT_SENT = "NOT_SENT"
DELIVERY_SENT_OK = "SENT_OK"
DELIVERY_SENT_UNKNOWN = "SENT_UNKNOWN"


@dataclass(frozen=True)
class WriteIntent:
    action_kind: str
    x: int
    y: int
    detail: str
    permission_key: str
    expected_frame_id: int
    expected_generation: int
    expected_serial: str
    run_id: str = ""
    plan_digest: str = ""
    deadline_mono_ms: int | None = None
    x2: int = 0
    y2: int = 0
    duration_ms: int = 0
    package_name: str = ""
    require_fresh_frame: bool = True


@dataclass(frozen=True)
class DispatchResult:
    allowed: bool
    executed: bool
    reason: str
    write_count: int
    delivery_status: str = DELIVERY_NOT_SENT


class WriteGate:
    """Only permitted entry point for mutating device actions."""

    def __init__(
        self,
        *,
        lock: UserWriterLock,
        bound_serial: str,
        expected_package: str,
        generation: int,
        cancel_token: CancelToken,
        granted_permissions: frozenset[str] = frozenset({PILOT_RETURN_HOME_PERMISSION}),
        write_cb: Callable[[WriteIntent], Union[bool, str]],
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._mutex = threading.Lock()
        self.lock = lock
        self.bound_serial = bound_serial
        self.expected_package = expected_package
        self.generation = generation
        self.cancel_token = cancel_token
        self.granted_permissions = frozenset(granted_permissions)
        self._write_cb = write_cb
        self._clock_ms = (lambda: int(time.monotonic() * 1000)) if clock_ms is None else clock_ms
        self._revoked = False
        self._consumed_frames: set[tuple[int, int]] = set()
        self.write_count = 0
        self.unknown_write_count = 0
        self.driver_call_count = 0

    def revoke(self) -> None:
        """Atomically close submission gate under the same mutex as submit() (A06)."""
        with self._mutex:
            self._revoked = True

    @property
    def is_revoked(self) -> bool:
        with self._mutex:
            return self._revoked

    def submit(
        self,
        intent: WriteIntent,
        *,
        current_serial: str,
        current_foreground: str,
        current_frame_id: int,
        frame_valid: bool,
        consume_frame: bool = True,
    ) -> DispatchResult:
        with self._mutex:
            # 0. Explicit revocation check (shared mutex with CancelCoordinator)
            if self._revoked:
                return DispatchResult(False, False, "write_gate_revoked", self.write_count, DELIVERY_NOT_SENT)
            # 1. Cross-process writer lock must be held
            if not self.lock.is_held:
                return DispatchResult(False, False, "writer_lock_not_held", self.write_count, DELIVERY_NOT_SENT)
            # 2. Session generation must match
            if intent.expected_generation != self.generation:
                return DispatchResult(False, False, "generation_mismatch", self.write_count, DELIVERY_NOT_SENT)
            # 3. Bound device serial must not change
            if current_serial != self.bound_serial or intent.expected_serial != self.bound_serial:
                return DispatchResult(False, False, "device_serial_changed", self.write_count, DELIVERY_NOT_SENT)
            # 4. Cancellation token must not be set
            if self.cancel_token.is_cancelled:
                return DispatchResult(False, False, f"cancelled:{self.cancel_token.reason}", self.write_count, DELIVERY_NOT_SENT)
            # 5. Deadline check
            if intent.deadline_mono_ms is not None and self._clock_ms() > int(intent.deadline_mono_ms):
                return DispatchResult(False, False, "intent_deadline_expired", self.write_count, DELIVERY_NOT_SENT)
            # 6. Foreground package must match target game (except explicit launch_app intent)
            is_launch_app = intent.action_kind == "launch_app"
            if is_launch_app:
                if intent.permission_key != LAUNCH_APP_PERMISSION:
                    return DispatchResult(False, False, f"permission_denied:{intent.permission_key}", self.write_count, DELIVERY_NOT_SENT)
            elif current_foreground != self.expected_package:
                return DispatchResult(False, False, f"wrong_foreground:{current_foreground}", self.write_count, DELIVERY_NOT_SENT)
            # 7. Frame must be fresh/valid, match expected_frame_id, and not already consumed
            if not is_launch_app or intent.require_fresh_frame:
                if not frame_valid or current_frame_id != intent.expected_frame_id:
                    return DispatchResult(False, False, "stale_or_invalid_frame", self.write_count, DELIVERY_NOT_SENT)
                if consume_frame and intent.require_fresh_frame and current_frame_id > 0:
                    fkey = (self.generation, int(current_frame_id))
                    if fkey in self._consumed_frames:
                        return DispatchResult(False, False, "frame_already_consumed", self.write_count, DELIVERY_NOT_SENT)
            # 8. Permission must be explicitly granted
            if intent.permission_key not in self.granted_permissions:
                return DispatchResult(False, False, f"permission_denied:{intent.permission_key}", self.write_count, DELIVERY_NOT_SENT)

            if consume_frame and intent.require_fresh_frame and current_frame_id > 0:
                self._consumed_frames.add((self.generation, int(current_frame_id)))

            self.driver_call_count += 1
            raw_res = self._write_cb(intent)
            if isinstance(raw_res, str):
                status = raw_res if raw_res in (DELIVERY_NOT_SENT, DELIVERY_SENT_OK, DELIVERY_SENT_UNKNOWN) else DELIVERY_SENT_UNKNOWN
            else:
                status = DELIVERY_SENT_OK if raw_res else DELIVERY_NOT_SENT

            if status == DELIVERY_SENT_OK:
                self.write_count += 1
                return DispatchResult(True, True, "dispatched", self.write_count, DELIVERY_SENT_OK)
            if status == DELIVERY_SENT_UNKNOWN:
                self.unknown_write_count += 1
                return DispatchResult(True, False, "delivery_unknown", self.write_count, DELIVERY_SENT_UNKNOWN)
            return DispatchResult(True, False, "write_callback_failed", self.write_count, DELIVERY_NOT_SENT)
