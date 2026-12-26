"""Cancellable single-step executor with strict frame-id confirmation (H04)."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
from typing import Any, Callable, Protocol

from ..contracts import TaskStatus


class MonotonicClock(Protocol):
    def now_ms(self) -> int: ...
    def sleep_ms(self, delta_ms: int) -> None: ...


class SystemMonotonicClock:
    def __init__(self) -> None:
        # Windows embedded Python can use 15.625 ms GetTickCount64 for monotonic().
        # Anchor once in that clock domain, then measure elapsed time with QPC.
        self._origin_ns = time.monotonic_ns() - time.perf_counter_ns()

    def now_ms(self) -> int:
        return (self._origin_ns + time.perf_counter_ns()) // 1_000_000

    def sleep_ms(self, delta_ms: int) -> None:
        if delta_ms > 0:
            time.sleep(delta_ms / 1000.0)


@dataclass
class FakeMonotonicClock:
    _now_ms: int = 0

    def now_ms(self) -> int:
        return self._now_ms

    def sleep_ms(self, delta_ms: int) -> None:
        if delta_ms < 0:
            raise ValueError("FakeMonotonicClock cannot go backwards")
        self._now_ms += int(delta_ms)


class CancelToken:
    """Thread-safe cooperative cancellation token."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._reason = ""

    def cancel(self, reason: str = "user_cancelled") -> bool:
        with self._lock:
            if self._cancelled:
                return False
            self._cancelled = True
            self._reason = reason or "user_cancelled"
            return True

    @property
    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason


@dataclass(frozen=True)
class StepConfig:
    deadline_ms: int = 10_000
    poll_interval_ms: int = 500
    confirm_frames: int = 2
    max_actions: int = 1
    max_stalled_polls: int = 20


@dataclass(frozen=True)
class StepDecision:
    kind: str  # "DONE" | "WAIT" | "ACT" | "BLOCKED" | "FAILED"
    reason: str = ""
    action: Any = None
    state_key: str = ""


@dataclass(frozen=True)
class StepTrace:
    step: int
    t_ms: int
    frame_id: int | None
    decision: str
    reason: str
    confirm_count: int
    actions_sent: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "t_ms": self.t_ms,
            "frame_id": self.frame_id,
            "decision": self.decision,
            "reason": self.reason,
            "confirm_count": self.confirm_count,
            "actions_sent": self.actions_sent,
        }


@dataclass(frozen=True)
class StepOutcome:
    status: TaskStatus
    reason: str
    actions_sent: int
    last_frame_id: int | None
    elapsed_ms: int
    traces: tuple[StepTrace, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "reason": self.reason,
            "actions_sent": self.actions_sent,
            "last_frame_id": self.last_frame_id,
            "elapsed_ms": self.elapsed_ms,
            "traces": [t.to_dict() for t in self.traces],
        }


class StepExecutor:
    """Runs one observe -> decide -> at-most-one-action -> wait-postcondition cycle."""

    def run(
        self,
        *,
        observe_fn: Callable[[], Any],
        frame_id_fn: Callable[[Any], int | None],
        decide_fn: Callable[[Any, int], StepDecision],
        act_fn: Callable[[Any, Any], tuple[bool, str]],
        config: StepConfig = StepConfig(),
        clock: MonotonicClock | None = None,
        cancel_token: CancelToken | None = None,
        cadence: Any | None = None,
    ) -> StepOutcome:
        clk = SystemMonotonicClock() if clock is None else clock
        token = CancelToken() if cancel_token is None else cancel_token

        start_ms = clk.now_ms()
        deadline_ms = start_ms + config.deadline_ms
        confirm_count = 0
        last_confirm_frame_id: int | None = None
        last_frame_id: int | None = None
        actions_sent = 0
        prev_state_key: str | None = None
        stall_start_ms = start_ms
        stall_limit_ms = max(0, config.max_stalled_polls - 1) * max(1, config.poll_interval_ms)
        traces: list[StepTrace] = []
        step_num = 0

        while True:
            if token.is_cancelled:
                return StepOutcome(
                    status=TaskStatus.STOPPED,
                    reason=token.reason,
                    actions_sent=actions_sent,
                    last_frame_id=last_frame_id,
                    elapsed_ms=clk.now_ms() - start_ms,
                    traces=tuple(traces),
                )

            if clk.now_ms() >= deadline_ms:
                timeout_reason = "postcondition_timeout_no_retry" if actions_sent > 0 else "deadline_exceeded"
                return StepOutcome(
                    status=TaskStatus.RECOGNITION,
                    reason=timeout_reason,
                    actions_sent=actions_sent,
                    last_frame_id=last_frame_id,
                    elapsed_ms=clk.now_ms() - start_ms,
                    traces=tuple(traces),
                )

            step_num += 1
            cycle_start_ms = clk.now_ms()
            try:
                obs = observe_fn()
            except Exception as exc:
                traces.append(
                    StepTrace(step_num, clk.now_ms(), last_frame_id, "OBSERVE_ERROR", f"{type(exc).__name__}: {exc}", confirm_count, actions_sent)
                )
                # Keep polling if waiting postcondition? No: surface recognition failure immediately on observe exception
                return StepOutcome(
                    status=TaskStatus.RECOGNITION,
                    reason=f"observe_error:{type(exc).__name__}",
                    actions_sent=actions_sent,
                    last_frame_id=last_frame_id,
                    elapsed_ms=clk.now_ms() - start_ms,
                    traces=tuple(traces),
                )

            if token.is_cancelled:
                return StepOutcome(
                    status=TaskStatus.STOPPED,
                    reason=token.reason,
                    actions_sent=actions_sent,
                    last_frame_id=last_frame_id,
                    elapsed_ms=clk.now_ms() - start_ms,
                    traces=tuple(traces),
                )

            fid = frame_id_fn(obs)
            fresh = fid is not None and (last_frame_id is None or fid > last_frame_id)
            if fresh:
                last_frame_id = fid

            decision = decide_fn(obs, actions_sent)
            if token.is_cancelled or clk.now_ms() >= deadline_ms:
                continue  # Recheck the stop reason before accepting late OCR or sending any input.
            if decision.kind == "ACT" and not fresh:
                decision = StepDecision("WAIT", "stale_action_frame")

            if decision.kind == "DONE":
                prev_state_key = None
                # Same frame_id must NEVER increment confirm_count twice
                if fresh and fid != last_confirm_frame_id:
                    confirm_count += 1
                    last_confirm_frame_id = fid
                traces.append(
                    StepTrace(step_num, clk.now_ms(), fid, "DONE", decision.reason, confirm_count, actions_sent)
                )
                if confirm_count >= config.confirm_frames:
                    return StepOutcome(
                        status=TaskStatus.SUCCESS,
                        reason=decision.reason or "postcondition_confirmed",
                        actions_sent=actions_sent,
                        last_frame_id=last_frame_id,
                        elapsed_ms=clk.now_ms() - start_ms,
                        traces=tuple(traces),
                    )
            elif decision.kind == "BLOCKED":
                traces.append(
                    StepTrace(step_num, clk.now_ms(), fid, "BLOCKED", decision.reason, 0, actions_sent)
                )
                return StepOutcome(
                    status=TaskStatus.BLOCKED,
                    reason=decision.reason or "blocked",
                    actions_sent=actions_sent,
                    last_frame_id=last_frame_id,
                    elapsed_ms=clk.now_ms() - start_ms,
                    traces=tuple(traces),
                )
            elif decision.kind == "FAILED":
                traces.append(
                    StepTrace(step_num, clk.now_ms(), fid, "FAILED", decision.reason, 0, actions_sent)
                )
                return StepOutcome(
                    status=TaskStatus.RECOGNITION,
                    reason=decision.reason or "failed",
                    actions_sent=actions_sent,
                    last_frame_id=last_frame_id,
                    elapsed_ms=clk.now_ms() - start_ms,
                    traces=tuple(traces),
                )
            elif decision.kind == "ACT":
                confirm_count = 0
                last_confirm_frame_id = None
                if token.is_cancelled:
                    return StepOutcome(
                        status=TaskStatus.STOPPED,
                        reason=token.reason,
                        actions_sent=actions_sent,
                        last_frame_id=last_frame_id,
                        elapsed_ms=clk.now_ms() - start_ms,
                        traces=tuple(traces),
                    )
                if actions_sent >= config.max_actions:
                    traces.append(
                        StepTrace(step_num, clk.now_ms(), fid, "WAIT_NO_RETRY", "action_limit_reached", 0, actions_sent)
                    )
                else:
                    ok, act_reason = act_fn(obs, decision.action)
                    if ok:
                        actions_sent += 1
                        prev_state_key = None
                        traces.append(
                            StepTrace(step_num, clk.now_ms(), fid, "ACT", act_reason or decision.reason, 0, actions_sent)
                        )
                    else:
                        # Action was rejected before sending (e.g. re-check failed or cancelled)
                        status = TaskStatus.STOPPED if token.is_cancelled else TaskStatus.BLOCKED
                        traces.append(
                            StepTrace(step_num, clk.now_ms(), fid, "ACT_REJECTED", act_reason or "rejected", 0, actions_sent)
                        )
                        return StepOutcome(
                            status=status,
                            reason=act_reason or "action_rejected",
                            actions_sent=actions_sent,
                            last_frame_id=last_frame_id,
                            elapsed_ms=clk.now_ms() - start_ms,
                            traces=tuple(traces),
                        )
            else:  # WAIT
                confirm_count = 0
                last_confirm_frame_id = None
                state_key = decision.state_key or decision.reason
                if state_key != prev_state_key:
                    prev_state_key = state_key
                    stall_start_ms = clk.now_ms()
                traces.append(
                    StepTrace(step_num, clk.now_ms(), fid, "WAIT", decision.reason, 0, actions_sent)
                )
                if clk.now_ms() - stall_start_ms >= stall_limit_ms:
                    return StepOutcome(
                        status=TaskStatus.RECOGNITION,
                        reason=f"stalled:{state_key}",
                        actions_sent=actions_sent,
                        last_frame_id=last_frame_id,
                        elapsed_ms=clk.now_ms() - start_ms,
                        traces=tuple(traces),
                    )

            remaining_ms = deadline_ms - clk.now_ms()
            if remaining_ms <= 0:
                timeout_reason = "postcondition_timeout_no_retry" if actions_sent > 0 else "deadline_exceeded"
                return StepOutcome(
                    status=TaskStatus.RECOGNITION,
                    reason=timeout_reason,
                    actions_sent=actions_sent,
                    last_frame_id=last_frame_id,
                    elapsed_ms=clk.now_ms() - start_ms,
                    traces=tuple(traces),
                )
            if cadence is not None:
                # Start-to-start cadence with instant stop wake-up and dynamic interval updates
                cadence.wait_until_next(
                    cycle_start_ms=cycle_start_ms,
                    clock=clk,
                    cancel_token=token,
                    deadline_ms=deadline_ms,
                )
            else:
                # Pace capture starts. Slow recognition already consumed part or all of this interval.
                wait_ms = max(1, config.poll_interval_ms) - (clk.now_ms() - cycle_start_ms)
                if wait_ms > 0:
                    clk.sleep_ms(min(wait_ms, remaining_ms))
