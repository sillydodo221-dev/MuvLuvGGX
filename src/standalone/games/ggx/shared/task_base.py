"""Common task frame, ledger-aware context, and result contract for GGX tasks."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ....adapters.ledger import LedgerStore, PendingOperationError
from ....contracts import TaskStatus
from ....engine.steps import CancelToken
from ..pages.home import DEFAULT_GAME_PACKAGE

_UTC_PLUS_8 = timezone(timedelta(hours=8))


def default_period_key(now: datetime | None = None, *, reset_hour_utc8: int = 0) -> str:
    """Return period date key in UTC+8 (defaults to natural day reset_hour_utc8=0).

    Explicitly parameterized instead of guessing an unverified server reset time.
    """
    current = datetime.now(_UTC_PLUS_8) if now is None else (
        now.replace(tzinfo=_UTC_PLUS_8) if now.tzinfo is None else now.astimezone(_UTC_PLUS_8)
    )
    shifted = current - timedelta(hours=int(reset_hour_utc8))
    return shifted.strftime("%Y-%m-%d")


@dataclass(frozen=True)
class TaskFrame:
    frame_id: int
    texts: tuple[str, ...] = ()
    page_tag: str = ""
    templates: tuple[str, ...] = ()
    foreground_package: str = DEFAULT_GAME_PACKAGE
    serial: str = "DEV-A"
    is_blank: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def has_any(self, *words: str) -> bool:
        joined = " ".join(self.texts)
        return any(w in joined for w in words)

    def has_all(self, *words: str) -> bool:
        joined = " ".join(self.texts)
        return all(w in joined for w in words)


@dataclass
class TaskContext:
    run_id: str = "r_replay"
    item_id: str = "i1"
    serial: str = "DEV-A"
    region: str = ""
    anon_account_id: str = "acct_anon"
    period_key: str = field(default_factory=default_period_key)
    ledger: LedgerStore | None = None
    cancel_token: CancelToken = field(default_factory=CancelToken)
    granted_capabilities: frozenset[str] = frozenset()
    actions: list[str] = field(default_factory=list)
    action_frames: list[tuple[str, int | None]] = field(default_factory=list)
    writes: int = 0
    pending_team: tuple[str, str, int] | None = None

    def scoped_operation_id(self, task_kind: str, target: str, suffix: str = "") -> str:
        """Build collision-free idempotency key scoped by account, region, and period."""
        acct = self.anon_account_id or "acct_anon"
        reg = (self.region or "default").replace(":", "_")
        base = f"{acct}:{reg}:{self.period_key}:{task_kind}:{target}"
        return f"{base}:{suffix}" if suffix else base

    def cancelled(self) -> bool:
        return self.cancel_token.is_cancelled

    def emit(self, signature: str, *, is_write: bool = True, frame_id: int | None = None) -> bool:
        if self.cancel_token.is_cancelled:
            return False
        self.actions.append(signature)
        self.action_frames.append((signature, frame_id))
        if is_write:
            self.writes += 1
        return True

    def begin_spend(
        self,
        *,
        operation_id: str,
        task_kind: str,
        target: str,
        expected_cost: int = 0,
        pre_evidence: str = "",
    ) -> str:
        if self.ledger is None:
            return "CREATED"
        status, _rec = self.ledger.begin_pending(
            operation_id=operation_id,
            run_id=self.run_id,
            item_id=self.item_id,
            anon_account_id=self.anon_account_id,
            region=self.region,
            serial=self.serial,
            task_kind=task_kind,
            target=target,
            period_key=self.period_key,
            expected_cost=expected_cost,
            pre_evidence=pre_evidence,
        )
        return status

    def confirm_spend(
        self,
        operation_id: str,
        *,
        actual_cost: int,
        ops_count: int = 1,
        items_count: int = 1,
        post_evidence: str = "",
        reason: str = "verified",
    ) -> None:
        if self.ledger is not None:
            self.ledger.confirm(
                operation_id,
                actual_cost=actual_cost,
                ops_count=ops_count,
                items_count=items_count,
                post_evidence=post_evidence,
                reason=reason,
            )

    def mark_unknown(self, operation_id: str, *, reason: str, post_evidence: str = "") -> None:
        if self.ledger is not None:
            self.ledger.mark_unknown(operation_id, reason=reason, post_evidence=post_evidence)


@dataclass(frozen=True)
class TaskRunResult:
    task: str
    status: TaskStatus
    reason: str
    actions: tuple[str, ...]
    writes: int
    business_confirmed: bool = False
    cleanup_ok: bool = True
    pending_operation_id: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    action_frames: tuple[tuple[str, int | None], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "status": self.status.value,
            "reason": self.reason,
            "actions": list(self.actions),
            "writes": self.writes,
            "business_confirmed": self.business_confirmed,
            "cleanup_ok": self.cleanup_ok,
            "pending_operation_id": self.pending_operation_id,
            "details": dict(self.details),
            "action_frames": [
                {"action": a, "frame_id": fid} for a, fid in self.action_frames
            ],
        }


__all__ = ["PendingOperationError", "TaskContext", "TaskFrame", "TaskRunResult"]
