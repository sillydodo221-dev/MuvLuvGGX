"""Isolated per-run session state (K01): replaces all legacy module globals."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..contracts import RunPlan, TaskStatus
from ..engine.steps import CancelToken, FakeMonotonicClock, MonotonicClock


@dataclass(frozen=True)
class AttemptRecord:
    item_id: str
    task: str
    attempt: int
    status: TaskStatus
    reason: str
    elapsed_ms: int
    recovery_ms: int = 0
    writes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "task": self.task,
            "attempt": self.attempt,
            "status": self.status.value,
            "reason": self.reason,
            "elapsed_ms": self.elapsed_ms,
            "recovery_ms": self.recovery_ms,
            "writes": self.writes,
        }


@dataclass(frozen=True)
class ItemOutcome:
    item_id: str
    task: str
    status: TaskStatus
    reason: str
    attempts: int
    elapsed_ms: int
    recovery_ms: int = 0
    writes: int = 0
    last_frame_id: int | None = None
    pending_operation_id: str = ""
    business_confirmed: bool = False
    cleanup_ok: bool = True
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "task": self.task,
            "status": self.status.value,
            "reason": self.reason,
            "attempts": self.attempts,
            "elapsed_ms": self.elapsed_ms,
            "recovery_ms": self.recovery_ms,
            "writes": self.writes,
            "last_frame_id": self.last_frame_id,
            "pending_operation_id": self.pending_operation_id,
            "business_confirmed": self.business_confirmed,
            "cleanup_ok": self.cleanup_ok,
            "details": dict(self.details),
        }


@dataclass
class RunSession:
    """Self-contained execution state for one run (no shared mutable globals)."""

    run_id: str
    plan: RunPlan
    clock: MonotonicClock = field(default_factory=FakeMonotonicClock)
    cancel_token: CancelToken = field(default_factory=CancelToken)
    _seq: int = 0
    results: list[ItemOutcome] = field(default_factory=list)
    attempts: list[AttemptRecord] = field(default_factory=list)
    item_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    budgets: dict[str, int] = field(default_factory=dict)

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def state_for(self, item_id: str) -> dict[str, Any]:
        return self.item_states.setdefault(item_id, {})

    def status_summary(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for res in self.results:
            key = res.status.value
            counts[key] = counts.get(key, 0) + 1
        return counts
