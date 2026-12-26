"""Crash reconciliation and manual disposition service (K06)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..adapters.device_lock import UserWriterLock
from ..adapters.ledger import CorruptLedgerError, LedgerRecord, LedgerStore, validate_manual_disposition


@dataclass(frozen=True)
class GateCheck:
    allowed: bool
    reason: str
    blocking: tuple[LedgerRecord, ...] = ()


class ReconciliationService:
    """Blocks new business runs whenever PENDING/UNKNOWN records remain."""

    def __init__(self, ledger: LedgerStore, *, lock_path: Path | None = None) -> None:
        self.ledger = ledger
        self.lock_path = lock_path

    def check_can_start_business(self) -> GateCheck:
        try:
            pending = self.ledger.list_pending()
        except CorruptLedgerError as exc:
            return GateCheck(False, f"corrupt_ledger:{exc}")
        if pending:
            return GateCheck(False, "pending_operations_require_review", tuple(pending))
        return GateCheck(True, "ledger_clear")

    def attach_readonly_evidence(self, operation_id: str, evidence: str) -> LedgerRecord:
        rec = self.ledger.get(operation_id)
        if rec is None:
            raise ValueError(f"未知 operation_id: {operation_id}")
        merged = f"{rec.post_evidence}\n{evidence}".strip() if rec.post_evidence else evidence
        return self.ledger.mark_unknown(operation_id, reason=rec.reason, post_evidence=merged)

    def resolve_manual(
        self,
        operation_id: str,
        *,
        disposition: str,
        reason: str,
        evidence: str,
        operator: str = "manual",
        expected_version: int | None = None,
        lock_path: Path | None = None,
    ) -> dict[str, Any]:
        if disposition not in ("CONFIRMED", "REJECTED"):
            raise ValueError("人工处置仅支持 CONFIRMED 或 REJECTED")
        cleaned_reason, cleaned_evidence = validate_manual_disposition(reason, evidence)
        target_lock = lock_path if lock_path is not None else self.lock_path
        writer_lock = UserWriterLock(target_lock)
        writer_lock.acquire(
            session_id="manual_disposition",
            generation=0,
            serial="",
            adb_path="",
        )
        try:
            rec = self.ledger.resolve_manual(
                operation_id,
                disposition=disposition,
                reason=cleaned_reason,
                evidence=cleaned_evidence,
                operator=operator,
                expected_version=expected_version,
            )
            history = self.ledger.list_history(operation_id)
            # Never auto-resume live execution after manual disposition
            return {"record": rec.to_dict(), "history": history, "auto_resume": False}
        finally:
            writer_lock.release()
