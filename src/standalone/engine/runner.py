"""Queue scheduler enforcing status, retry, recovery, and NOT_RUN policies (K01)."""

from __future__ import annotations

from typing import Any, Callable

from ..contracts import QueueItem, TaskStatus
from .session import AttemptRecord, ItemOutcome, RunSession

TaskHandler = Callable[[RunSession, QueueItem], ItemOutcome]
RecoveryFn = Callable[[RunSession, QueueItem, ItemOutcome], tuple[bool, int, str]]
EventSink = Callable[[str, dict[str, Any]], None]

_CONTINUE_STATUSES = frozenset({TaskStatus.SUCCESS, TaskStatus.SKIPPED, TaskStatus.BUDGET})
_RECOVERABLE_STATUSES = frozenset({TaskStatus.OFFLINE, TaskStatus.RECOGNITION})
_NO_RETRY_TASKS = frozenset({"launch", "recover"})


def evaluate_run_ok(results: list[ItemOutcome], mode: str) -> bool:
    """Unified terminal outcome evaluator shared by CLI and Worker."""
    if not results:
        return False
    if any(r.pending_operation_id or not r.cleanup_ok or r.details.get("halt_queue") for r in results):
        return False
    if mode in ("observe", "live"):
        return all(r.status in _CONTINUE_STATUSES for r in results)
    return all(r.status in _CONTINUE_STATUSES for r in results) and any(
        r.status in (TaskStatus.SUCCESS, TaskStatus.BUDGET) for r in results
    ) if mode == "replay_strict" else all(r.status in _CONTINUE_STATUSES for r in results)


class QueueRunner:
    """Executes a frozen RunPlan strictly according to the standalone contract."""

    def __init__(
        self,
        handlers: dict[str, TaskHandler],
        *,
        recovery_fn: RecoveryFn | None = None,
        event_sink: EventSink | None = None,
    ) -> None:
        self.handlers = dict(handlers)
        self.recovery_fn = recovery_fn
        self.event_sink = event_sink

    def _emit(self, ev_type: str, **payload: Any) -> None:
        if self.event_sink is not None:
            self.event_sink(ev_type, payload)

    def run(self, session: RunSession) -> list[ItemOutcome]:
        queue = session.plan.queue
        max_retries = session.plan.recovery.max_retries
        halt_remaining = False

        for idx, item in enumerate(queue):
            if halt_remaining:
                not_run = ItemOutcome(
                    item_id=item.item_id,
                    task=item.task,
                    status=TaskStatus.NOT_RUN,
                    reason="halted_by_previous_item",
                    attempts=0,
                    elapsed_ms=0,
                )
                session.results.append(not_run)
                self._emit("item_done", **not_run.to_dict())
                continue

            if session.cancel_token.is_cancelled:
                halt_remaining = True
                stopped = ItemOutcome(
                    item_id=item.item_id,
                    task=item.task,
                    status=TaskStatus.STOPPED,
                    reason=session.cancel_token.reason or "cancelled",
                    attempts=0,
                    elapsed_ms=0,
                )
                session.results.append(stopped)
                self._emit("item_done", **stopped.to_dict())
                continue

            handler = self.handlers.get(item.task)
            if handler is None:
                blocked = ItemOutcome(
                    item_id=item.item_id,
                    task=item.task,
                    status=TaskStatus.BLOCKED,
                    reason=f"missing_handler:{item.task}",
                    attempts=0,
                    elapsed_ms=0,
                )
                session.results.append(blocked)
                self._emit("item_done", **blocked.to_dict())
                halt_remaining = True
                continue

            total_elapsed = 0
            total_recovery = 0
            total_writes = 0
            attempt = 0
            final_outcome: ItemOutcome | None = None

            while True:
                attempt += 1
                self._emit("step", item_id=item.item_id, task=item.task, state="running", attempt=attempt)
                t0 = session.clock.now_ms()
                try:
                    outcome = handler(session, item)
                except Exception as exc:
                    err_elapsed = max(0, session.clock.now_ms() - t0)
                    outcome = ItemOutcome(
                        item_id=item.item_id,
                        task=item.task,
                        status=TaskStatus.BLOCKED,
                        reason=f"handler_exception:{type(exc).__name__}",
                        attempts=attempt,
                        elapsed_ms=err_elapsed,
                    )
                measured = session.clock.now_ms() - t0
                step_elapsed = outcome.elapsed_ms if outcome.elapsed_ms > 0 else measured
                total_elapsed += step_elapsed
                total_writes += outcome.writes

                session.attempts.append(
                    AttemptRecord(
                        item_id=item.item_id,
                        task=item.task,
                        attempt=attempt,
                        status=outcome.status,
                        reason=outcome.reason,
                        elapsed_ms=step_elapsed,
                        writes=outcome.writes,
                    )
                )

                can_continue = (
                    outcome.status in _CONTINUE_STATUSES
                    and not outcome.pending_operation_id
                    and outcome.cleanup_ok
                    and not session.cancel_token.is_cancelled
                    and not outcome.details.get("halt_queue")
                )
                if can_continue:
                    final_outcome = ItemOutcome(
                        item_id=item.item_id,
                        task=item.task,
                        status=outcome.status,
                        reason=outcome.reason,
                        attempts=attempt,
                        elapsed_ms=total_elapsed,
                        recovery_ms=total_recovery,
                        writes=total_writes,
                        last_frame_id=outcome.last_frame_id,
                        pending_operation_id=outcome.pending_operation_id,
                        business_confirmed=outcome.business_confirmed,
                        cleanup_ok=outcome.cleanup_ok,
                        details=dict(outcome.details),
                    )
                    break

                if outcome.status in _CONTINUE_STATUSES and not can_continue:
                    if session.cancel_token.is_cancelled:
                        term_status = TaskStatus.STOPPED
                        term_reason = session.cancel_token.reason or outcome.reason or "cancelled"
                    elif outcome.pending_operation_id:
                        term_status = TaskStatus.UNKNOWN
                        term_reason = outcome.reason or "pending_operation_blocks_continue"
                    elif not outcome.cleanup_ok:
                        term_status = TaskStatus.RECOVERY
                        term_reason = outcome.reason or "cleanup_incomplete"
                    else:
                        term_status = outcome.status
                        term_reason = outcome.reason
                    final_outcome = ItemOutcome(
                        item_id=item.item_id,
                        task=item.task,
                        status=term_status,
                        reason=term_reason,
                        attempts=attempt,
                        elapsed_ms=total_elapsed,
                        recovery_ms=total_recovery,
                        writes=total_writes,
                        last_frame_id=outcome.last_frame_id,
                        pending_operation_id=outcome.pending_operation_id,
                        business_confirmed=outcome.business_confirmed,
                        cleanup_ok=outcome.cleanup_ok,
                        details=dict(outcome.details),
                    )
                    halt_remaining = True
                    break

                if session.cancel_token.is_cancelled or outcome.status == TaskStatus.STOPPED:
                    final_outcome = ItemOutcome(
                        item_id=item.item_id,
                        task=item.task,
                        status=TaskStatus.STOPPED,
                        reason=outcome.reason or session.cancel_token.reason or "cancelled",
                        attempts=attempt,
                        elapsed_ms=total_elapsed,
                        recovery_ms=total_recovery,
                        writes=total_writes,
                        last_frame_id=outcome.last_frame_id,
                        pending_operation_id=outcome.pending_operation_id,
                        business_confirmed=outcome.business_confirmed,
                        cleanup_ok=outcome.cleanup_ok,
                        details=dict(outcome.details),
                    )
                    halt_remaining = True
                    break

                can_recover = (
                    outcome.status in _RECOVERABLE_STATUSES
                    and not outcome.pending_operation_id
                    and item.task not in _NO_RETRY_TASKS
                    and self.recovery_fn is not None
                    and attempt <= max_retries
                )
                if not can_recover:
                    final_outcome = ItemOutcome(
                        item_id=item.item_id,
                        task=item.task,
                        status=outcome.status,
                        reason=outcome.reason,
                        attempts=attempt,
                        elapsed_ms=total_elapsed,
                        recovery_ms=total_recovery,
                        writes=total_writes,
                        last_frame_id=outcome.last_frame_id,
                        pending_operation_id=outcome.pending_operation_id,
                        business_confirmed=outcome.business_confirmed,
                        cleanup_ok=outcome.cleanup_ok,
                        details=dict(outcome.details),
                    )
                    halt_remaining = True
                    break

                assert self.recovery_fn is not None
                self._emit("step", item_id=item.item_id, task=item.task, state="recovering", attempt=attempt)
                rec_ok, rec_ms, rec_reason = self.recovery_fn(session, item, outcome)
                total_recovery += max(0, int(rec_ms))
                total_elapsed += max(0, int(rec_ms))
                if session.cancel_token.is_cancelled:
                    final_outcome = ItemOutcome(
                        item_id=item.item_id,
                        task=item.task,
                        status=TaskStatus.STOPPED,
                        reason=session.cancel_token.reason or "cancelled_during_recovery",
                        attempts=attempt,
                        elapsed_ms=total_elapsed,
                        recovery_ms=total_recovery,
                        writes=total_writes,
                        last_frame_id=outcome.last_frame_id,
                        pending_operation_id=outcome.pending_operation_id,
                        business_confirmed=outcome.business_confirmed,
                        cleanup_ok=outcome.cleanup_ok,
                        details=dict(outcome.details),
                    )
                    halt_remaining = True
                    break
                if not rec_ok:
                    final_outcome = ItemOutcome(
                        item_id=item.item_id,
                        task=item.task,
                        status=TaskStatus.RECOVERY,
                        reason=rec_reason or "recovery_failed",
                        attempts=attempt,
                        elapsed_ms=total_elapsed,
                        recovery_ms=total_recovery,
                        writes=total_writes,
                        last_frame_id=outcome.last_frame_id,
                        pending_operation_id=outcome.pending_operation_id,
                        business_confirmed=outcome.business_confirmed,
                        cleanup_ok=outcome.cleanup_ok,
                        details=dict(outcome.details),
                    )
                    halt_remaining = True
                    break

            assert final_outcome is not None
            session.results.append(final_outcome)
            self._emit("item_done", **final_outcome.to_dict())

        return list(session.results)
