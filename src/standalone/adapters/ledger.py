"""SQLite transactional ledger for resource-mutating operations (K05)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
import time
from typing import Any


class LedgerError(Exception):
    """Base error for ledger failures."""


class PendingOperationError(LedgerError):
    """Raised when attempting to submit while an operation is already PENDING or UNKNOWN."""


class CorruptLedgerError(LedgerError):
    """Raised when the SQLite ledger fails integrity checks."""


class LedgerConflictError(LedgerError):
    """Raised when a CAS/version or terminal-state conflict occurs."""


@dataclass(frozen=True)
class LedgerRecord:
    operation_id: str
    run_id: str
    item_id: str
    mode: str
    anon_account_id: str
    region: str
    serial: str
    task_kind: str
    target: str
    period_key: str
    status: str  # PENDING | CONFIRMED | REJECTED | UNKNOWN
    expected_cost: int
    actual_cost: int
    ops_count: int
    items_count: int
    pre_evidence: str
    post_evidence: str
    reason: str
    created_at: float
    updated_at: float
    resolved_by: str
    resolved_at: float | None
    version: int = 1
    manual_reason: str = ""
    manual_evidence_ref: str = ""
    manual_operator: str = ""
    manual_resolved_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "run_id": self.run_id,
            "item_id": self.item_id,
            "mode": self.mode,
            "anon_account_id": self.anon_account_id,
            "region": self.region,
            "serial": self.serial,
            "task_kind": self.task_kind,
            "target": self.target,
            "period_key": self.period_key,
            "status": self.status,
            "expected_cost": self.expected_cost,
            "actual_cost": self.actual_cost,
            "ops_count": self.ops_count,
            "items_count": self.items_count,
            "pre_evidence": self.pre_evidence,
            "post_evidence": self.post_evidence,
            "reason": self.reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "resolved_by": self.resolved_by,
            "resolved_at": self.resolved_at,
            "version": self.version,
            "manual_reason": self.manual_reason,
            "manual_evidence_ref": self.manual_evidence_ref,
            "manual_operator": self.manual_operator,
            "manual_resolved_at": self.manual_resolved_at,
        }


_PLACEHOLDER_VALUES = frozenset({
    "", "-", "--", "n/a", "na", "ok", "test", "none", "null", "xxx",
    "manual_studio_review", "operator_verified", "todo", "tbd", "done",
})


def validate_manual_disposition(reason: str, evidence: str) -> tuple[str, str]:
    """Validate manual pending-ledger disposition reason & evidence (shared across CLI/UI/Ledger)."""
    cleaned_reason = str(reason or "").strip()
    cleaned_evidence = str(evidence or "").strip()
    if len(cleaned_reason) < 3 or cleaned_reason.lower() in _PLACEHOLDER_VALUES:
        raise ValueError("人工处置原因不能为空或占位符（至少 3 个有效字符）")
    if len(cleaned_evidence) < 3 or cleaned_evidence.lower() in _PLACEHOLDER_VALUES:
        raise ValueError("人工处置必须提供可核查的证据引用（至少 3 个有效字符，禁止占位符）")
    return cleaned_reason, cleaned_evidence


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS operations (
    operation_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    anon_account_id TEXT NOT NULL,
    region TEXT NOT NULL,
    serial TEXT NOT NULL,
    task_kind TEXT NOT NULL,
    target TEXT NOT NULL,
    period_key TEXT NOT NULL,
    status TEXT NOT NULL,
    expected_cost INTEGER NOT NULL DEFAULT 0,
    actual_cost INTEGER NOT NULL DEFAULT 0,
    ops_count INTEGER NOT NULL DEFAULT 0,
    items_count INTEGER NOT NULL DEFAULT 0,
    pre_evidence TEXT NOT NULL DEFAULT '',
    post_evidence TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    resolved_by TEXT NOT NULL DEFAULT '',
    resolved_at REAL,
    version INTEGER NOT NULL DEFAULT 1,
    manual_reason TEXT NOT NULL DEFAULT '',
    manual_evidence_ref TEXT NOT NULL DEFAULT '',
    manual_operator TEXT NOT NULL DEFAULT '',
    manual_resolved_at REAL
);
CREATE TABLE IF NOT EXISTS operation_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL,
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    from_version INTEGER NOT NULL,
    to_version INTEGER NOT NULL,
    actor TEXT NOT NULL,
    source TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    evidence_ref TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_key TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    completed_steps TEXT NOT NULL,
    next_safe_state TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


def default_ledger_path(mode: str = "live") -> Path:
    import os

    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    name = "ledger-replay.sqlite3" if mode == "replay" else "ledger-live.sqlite3"
    return Path(base) / "muv-standalone" / name


class LedgerStore:
    """Crash-safe SQLite ledger isolating replay and live records."""

    def __init__(self, db_path: Path | None = None, *, mode: str = "live", read_only: bool = False) -> None:
        self.mode = mode
        self.read_only = read_only
        self.db_path = default_ledger_path(mode) if db_path is None else Path(db_path)
        self._conn: sqlite3.Connection | None = None
        if mode == "replay" and "ledger-live" in self.db_path.name:
            raise LedgerError("replay 模式禁止写入实跑账本库")
        self._open_and_check()

    def _open_and_check(self) -> None:
        if not self.read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn: sqlite3.Connection | None = None
        try:
            if self.read_only:
                uri = f"file:{self.db_path.as_posix()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            else:
                conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            chk = conn.execute("PRAGMA quick_check").fetchone()
            if chk is None or str(chk[0]).lower() != "ok":
                conn.close()
                conn = None
                raise CorruptLedgerError(f"账本完整性校验失败: {chk}")
            if not self.read_only:
                conn.executescript(_SCHEMA_SQL)
                cols = {r[1] for r in conn.execute("PRAGMA table_info(operations)").fetchall()}
                migrations = (
                    ("version", "INTEGER NOT NULL DEFAULT 1"),
                    ("manual_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("manual_evidence_ref", "TEXT NOT NULL DEFAULT ''"),
                    ("manual_operator", "TEXT NOT NULL DEFAULT ''"),
                    ("manual_resolved_at", "REAL"),
                )
                for col_name, col_def in migrations:
                    if col_name not in cols:
                        conn.execute(f"ALTER TABLE operations ADD COLUMN {col_name} {col_def}")
                conn.commit()
            self._conn = conn
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            raise CorruptLedgerError(f"账本损坏或不可读取: {exc}") from exc

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def __enter__(self) -> LedgerStore:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _require_conn(self, *, write: bool = False) -> sqlite3.Connection:
        if self._conn is None:
            raise LedgerError("账本连接已关闭")
        if write and self.read_only:
            raise LedgerError("只读账本拒绝写入")
        return self._conn

    @staticmethod
    def _append_history(
        conn: sqlite3.Connection,
        *,
        operation_id: str,
        from_status: str,
        to_status: str,
        from_version: int,
        to_version: int,
        actor: str,
        source: str,
        reason: str,
        evidence_ref: str,
        now: float,
    ) -> None:
        conn.execute(
            """
            INSERT INTO operation_history (
                operation_id, from_status, to_status, from_version, to_version,
                actor, source, reason, evidence_ref, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                operation_id,
                from_status,
                to_status,
                int(from_version),
                int(to_version),
                actor,
                source,
                reason,
                evidence_ref,
                now,
            ),
        )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> LedgerRecord:
        keys = set(row.keys())
        manual_at = row["manual_resolved_at"] if "manual_resolved_at" in keys else None
        return LedgerRecord(
            operation_id=row["operation_id"],
            run_id=row["run_id"],
            item_id=row["item_id"],
            mode=row["mode"],
            anon_account_id=row["anon_account_id"],
            region=row["region"],
            serial=row["serial"],
            task_kind=row["task_kind"],
            target=row["target"],
            period_key=row["period_key"],
            status=row["status"],
            expected_cost=int(row["expected_cost"]),
            actual_cost=int(row["actual_cost"]),
            ops_count=int(row["ops_count"]),
            items_count=int(row["items_count"]),
            pre_evidence=row["pre_evidence"],
            post_evidence=row["post_evidence"],
            reason=row["reason"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            resolved_by=row["resolved_by"],
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            version=int(row["version"]) if "version" in keys and row["version"] is not None else 1,
            manual_reason=str(row["manual_reason"] or "") if "manual_reason" in keys else "",
            manual_evidence_ref=str(row["manual_evidence_ref"] or "") if "manual_evidence_ref" in keys else "",
            manual_operator=str(row["manual_operator"] or "") if "manual_operator" in keys else "",
            manual_resolved_at=float(manual_at) if manual_at is not None else None,
        )

    def get(self, operation_id: str) -> LedgerRecord | None:
        conn = self._require_conn(write=False)
        row = conn.execute("SELECT * FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
        return self._row_to_record(row) if row is not None else None

    def begin_pending(
        self,
        *,
        operation_id: str,
        run_id: str,
        item_id: str,
        anon_account_id: str,
        region: str,
        serial: str,
        task_kind: str,
        target: str,
        period_key: str,
        expected_cost: int = 0,
        pre_evidence: str = "",
    ) -> tuple[str, LedgerRecord]:
        """Atomically persist PENDING before emitting any mutating device action."""
        conn = self._require_conn(write=True)
        now = time.time()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if existing is not None:
                rec = self._row_to_record(existing)
                conn.rollback()
                if rec.status == "CONFIRMED":
                    return "ALREADY_CONFIRMED", rec
                if rec.status in ("PENDING", "UNKNOWN"):
                    raise PendingOperationError(f"操作 '{operation_id}' 当前仍处于 {rec.status}，禁止重复提交")
                return f"PREVIOUSLY_{rec.status}", rec

            # Block if another PENDING/UNKNOWN exists for same scope (or unattributed legacy ownership)
            blocker = conn.execute(
                """
                SELECT operation_id, status FROM operations
                WHERE status IN ('PENDING', 'UNKNOWN')
                  AND mode = ?
                  AND (
                    (anon_account_id = ? AND region = ? AND task_kind = ? AND target = ? AND period_key = ?)
                    OR anon_account_id = ''
                    OR (anon_account_id = 'acct_live_local' AND region = '' AND (? != 'acct_live_local' OR ? != ''))
                    OR ? = ''
                  )
                LIMIT 1
                """,
                (self.mode, anon_account_id, region, task_kind, target, period_key, anon_account_id, region, anon_account_id),
            ).fetchone()
            if blocker is not None:
                conn.rollback()
                raise PendingOperationError(
                    f"存在未决记录 '{blocker['operation_id']}' ({blocker['status']})，已阻断提交"
                )

            conn.execute(
                """
                INSERT INTO operations (
                    operation_id, run_id, item_id, mode, anon_account_id, region, serial,
                    task_kind, target, period_key, status, expected_cost, actual_cost,
                    ops_count, items_count, pre_evidence, post_evidence, reason,
                    created_at, updated_at, resolved_by, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, 0, 0, 0, ?, '', 'submitted_pending', ?, ?, '', NULL)
                """,
                (
                    operation_id,
                    run_id,
                    item_id,
                    self.mode,
                    anon_account_id,
                    region,
                    serial,
                    task_kind,
                    target,
                    period_key,
                    int(expected_cost),
                    pre_evidence,
                    now,
                    now,
                ),
            )
            self._append_history(
                conn,
                operation_id=operation_id,
                from_status="",
                to_status="PENDING",
                from_version=0,
                to_version=1,
                actor=run_id or "engine",
                source="machine",
                reason="submitted_pending",
                evidence_ref=pre_evidence,
                now=now,
            )
            conn.commit()
            row = conn.execute("SELECT * FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
            return "CREATED", self._row_to_record(row)
        except PendingOperationError:
            raise
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            raise LedgerError(f"账本写入失败: {exc}") from exc

    def confirm(
        self,
        operation_id: str,
        *,
        actual_cost: int,
        ops_count: int = 1,
        items_count: int = 1,
        post_evidence: str = "",
        reason: str = "verified",
        expected_version: int | None = None,
    ) -> LedgerRecord:
        conn = self._require_conn(write=True)
        now = time.time()
        try:
            conn.execute("BEGIN IMMEDIATE")
            prev = conn.execute("SELECT status, version FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
            if prev is None:
                conn.rollback()
                raise LedgerError(f"核销冲突或未知 operation_id: {operation_id}（仅 PENDING/UNKNOWN 可核销，终态不可覆写）")
            prev_status = str(prev["status"])
            prev_ver = int(prev["version"])
            if expected_version is not None:
                cur = conn.execute(
                    """
                    UPDATE operations
                    SET status = 'CONFIRMED', actual_cost = ?, ops_count = ?, items_count = ?,
                        post_evidence = ?, reason = ?, updated_at = ?, version = version + 1
                    WHERE operation_id = ? AND status IN ('PENDING', 'UNKNOWN') AND version = ?
                    """,
                    (int(actual_cost), int(ops_count), int(items_count), post_evidence, reason, now, operation_id, int(expected_version)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE operations
                    SET status = 'CONFIRMED', actual_cost = ?, ops_count = ?, items_count = ?,
                        post_evidence = ?, reason = ?, updated_at = ?, version = version + 1
                    WHERE operation_id = ? AND status IN ('PENDING', 'UNKNOWN')
                    """,
                    (int(actual_cost), int(ops_count), int(items_count), post_evidence, reason, now, operation_id),
                )
            if cur.rowcount != 1:
                conn.rollback()
                raise LedgerError(f"核销冲突或未知 operation_id: {operation_id}（仅 PENDING/UNKNOWN 可核销，终态不可覆写）")
            self._append_history(
                conn,
                operation_id=operation_id,
                from_status=prev_status,
                to_status="CONFIRMED",
                from_version=prev_ver,
                to_version=prev_ver + 1,
                actor="engine",
                source="machine",
                reason=reason,
                evidence_ref=post_evidence,
                now=now,
            )
            conn.commit()
            return self._row_to_record(conn.execute("SELECT * FROM operations WHERE operation_id = ?", (operation_id,)).fetchone())
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            raise LedgerError(f"核销失败: {exc}") from exc

    def reject(
        self,
        operation_id: str,
        *,
        reason: str,
        post_evidence: str = "",
        expected_version: int | None = None,
    ) -> LedgerRecord:
        conn = self._require_conn(write=True)
        now = time.time()
        try:
            conn.execute("BEGIN IMMEDIATE")
            prev = conn.execute("SELECT status, version FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
            if prev is None:
                conn.rollback()
                raise LedgerError(f"拒绝状态更新冲突或未知 operation_id: {operation_id}（终态不可覆写）")
            prev_status = str(prev["status"])
            prev_ver = int(prev["version"])
            if expected_version is not None:
                cur = conn.execute(
                    """
                    UPDATE operations
                    SET status='REJECTED', reason=?, post_evidence=?, updated_at=?, version=version+1
                    WHERE operation_id=? AND status IN ('PENDING', 'UNKNOWN') AND version=?
                    """,
                    (reason, post_evidence, now, operation_id, int(expected_version)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE operations
                    SET status='REJECTED', reason=?, post_evidence=?, updated_at=?, version=version+1
                    WHERE operation_id=? AND status IN ('PENDING', 'UNKNOWN')
                    """,
                    (reason, post_evidence, now, operation_id),
                )
            if cur.rowcount != 1:
                conn.rollback()
                raise LedgerError(f"拒绝状态更新冲突或未知 operation_id: {operation_id}（终态不可覆写）")
            self._append_history(
                conn,
                operation_id=operation_id,
                from_status=prev_status,
                to_status="REJECTED",
                from_version=prev_ver,
                to_version=prev_ver + 1,
                actor="engine",
                source="machine",
                reason=reason,
                evidence_ref=post_evidence,
                now=now,
            )
            conn.commit()
            rec = self.get(operation_id)
            if rec is None:
                raise LedgerError(f"未知 operation_id: {operation_id}")
            return rec
        except sqlite3.Error as exc:
            conn.rollback()
            raise LedgerError(f"拒绝状态更新失败: {exc}") from exc

    def mark_unknown(
        self,
        operation_id: str,
        *,
        reason: str,
        post_evidence: str = "",
        expected_version: int | None = None,
    ) -> LedgerRecord:
        conn = self._require_conn(write=True)
        now = time.time()
        try:
            conn.execute("BEGIN IMMEDIATE")
            prev = conn.execute("SELECT status, version FROM operations WHERE operation_id = ?", (operation_id,)).fetchone()
            if prev is None:
                conn.rollback()
                raise LedgerError(f"未知状态更新冲突或未知 operation_id: {operation_id}（终态不可覆写）")
            prev_status = str(prev["status"])
            prev_ver = int(prev["version"])
            if expected_version is not None:
                cur = conn.execute(
                    """
                    UPDATE operations
                    SET status='UNKNOWN', reason=?, post_evidence=?, updated_at=?, version=version+1
                    WHERE operation_id=? AND status IN ('PENDING', 'UNKNOWN') AND version=?
                    """,
                    (reason, post_evidence, now, operation_id, int(expected_version)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE operations
                    SET status='UNKNOWN', reason=?, post_evidence=?, updated_at=?, version=version+1
                    WHERE operation_id=? AND status IN ('PENDING', 'UNKNOWN')
                    """,
                    (reason, post_evidence, now, operation_id),
                )
            if cur.rowcount != 1:
                conn.rollback()
                raise LedgerError(f"未知状态更新冲突或未知 operation_id: {operation_id}（终态不可覆写）")
            self._append_history(
                conn,
                operation_id=operation_id,
                from_status=prev_status,
                to_status="UNKNOWN",
                from_version=prev_ver,
                to_version=prev_ver + 1,
                actor="engine",
                source="machine",
                reason=reason,
                evidence_ref=post_evidence,
                now=now,
            )
            conn.commit()
            rec = self.get(operation_id)
            if rec is None:
                raise LedgerError(f"未知 operation_id: {operation_id}")
            return rec
        except sqlite3.Error as exc:
            conn.rollback()
            raise LedgerError(f"未知状态更新失败: {exc}") from exc

    def list_pending(self) -> list[LedgerRecord]:
        conn = self._require_conn(write=False)
        rows = conn.execute(
            "SELECT * FROM operations WHERE status IN ('PENDING', 'UNKNOWN') ORDER BY created_at ASC"
        ).fetchall()
        return [self._row_to_record(r) for r in rows]

    def list_all(self) -> list[LedgerRecord]:
        conn = self._require_conn(write=False)
        rows = conn.execute("SELECT * FROM operations ORDER BY created_at ASC").fetchall()
        return [self._row_to_record(r) for r in rows]

    def list_history(self, operation_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._require_conn(write=False)
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='operation_history'"
        ).fetchone()
        if tbl is None:
            return []
        if operation_id is not None:
            rows = conn.execute(
                "SELECT * FROM operation_history WHERE operation_id = ? ORDER BY history_id ASC",
                (operation_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM operation_history ORDER BY history_id ASC").fetchall()
        return [dict(r) for r in rows]

    def resolve_manual(
        self,
        operation_id: str,
        *,
        disposition: str,
        reason: str,
        evidence: str,
        operator: str = "manual",
        expected_version: int | None = None,
    ) -> LedgerRecord:
        if disposition not in ("CONFIRMED", "REJECTED"):
            raise ValueError("人工处置仅支持 CONFIRMED 或 REJECTED")
        cleaned_reason, cleaned_evidence = validate_manual_disposition(reason, evidence)
        cleaned_operator = str(operator or "manual").strip() or "manual"
        conn = self._require_conn(write=True)
        now = time.time()
        try:
            conn.execute("BEGIN IMMEDIATE")
            prev = conn.execute(
                "SELECT status, version FROM operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if prev is None:
                conn.rollback()
                raise LedgerError(f"记录 '{operation_id}' 不存在")
            prev_status = str(prev["status"])
            cur_version = int(prev["version"])
            if prev_status not in ("PENDING", "UNKNOWN"):
                conn.rollback()
                raise LedgerConflictError(
                    f"记录 '{operation_id}' 当前已为终态 {prev_status}（v{cur_version}），请刷新后查看"
                )
            if expected_version is not None and cur_version != int(expected_version):
                conn.rollback()
                raise LedgerConflictError(
                    f"记录 '{operation_id}' 版本已变更（期望 v{expected_version}，当前 v{cur_version}），请刷新后重试"
                )
            # T05: Preserve original machine reason and post_evidence untouched; store manual fields separately!
            cur = conn.execute(
                """
                UPDATE operations
                SET status = ?,
                    manual_reason = ?,
                    manual_evidence_ref = ?,
                    manual_operator = ?,
                    manual_resolved_at = ?,
                    resolved_by = ?,
                    resolved_at = ?,
                    updated_at = ?,
                    version = version + 1
                WHERE operation_id = ? AND status IN ('PENDING', 'UNKNOWN') AND version = ?
                """,
                (
                    disposition,
                    cleaned_reason,
                    cleaned_evidence,
                    cleaned_operator,
                    now,
                    cleaned_operator,
                    now,
                    now,
                    operation_id,
                    cur_version,
                ),
            )
            if cur.rowcount != 1:
                conn.rollback()
                raise LedgerConflictError(f"记录 '{operation_id}' 状态或版本已变更，请刷新后重试")
            self._append_history(
                conn,
                operation_id=operation_id,
                from_status=prev_status,
                to_status=disposition,
                from_version=cur_version,
                to_version=cur_version + 1,
                actor=cleaned_operator,
                source="manual",
                reason=cleaned_reason,
                evidence_ref=cleaned_evidence,
                now=now,
            )
            conn.commit()
            rec = self.get(operation_id)
            assert rec is not None
            return rec
        except (LedgerConflictError, LedgerError):
            raise
        except sqlite3.Error as exc:
            conn.rollback()
            raise LedgerError(f"人工处置写库失败: {exc}") from exc

    def save_checkpoint(self, key: str, run_id: str, completed_steps: str, next_safe_state: str) -> None:
        conn = self._require_conn(write=True)
        now = time.time()
        conn.execute(
            """
            INSERT INTO checkpoints (checkpoint_key, run_id, completed_steps, next_safe_state, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(checkpoint_key) DO UPDATE SET
                run_id=excluded.run_id,
                completed_steps=excluded.completed_steps,
                next_safe_state=excluded.next_safe_state,
                updated_at=excluded.updated_at
            """,
            (key, run_id, completed_steps, next_safe_state, now),
        )
        conn.commit()

    def get_checkpoint(self, key: str) -> dict[str, Any] | None:
        conn = self._require_conn(write=False)
        row = conn.execute("SELECT * FROM checkpoints WHERE checkpoint_key = ?", (key,)).fetchone()
        if row is None:
            return None
        return dict(row)
