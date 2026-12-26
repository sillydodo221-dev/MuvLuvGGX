"""Redacted, bounded, paginated business event JSONL store (L06)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
import time
from typing import Any

from .diagnostics import redact_sensitive

MAX_RETENTION_DAYS = 7
MAX_TOTAL_BYTES = 50 * 1024 * 1024  # 50 MiB
MAX_FILE_BYTES = 5 * 1024 * 1024  # 5 MiB shard cap so same-day pruning works cleanly

_SENSITIVE_KEY_SUBSTRINGS = (
    "password",
    "passwd",
    "token",
    "secret",
    "credential",
    "cookie",
    "authorization",
    "api_key",
    "apikey",
    "phone",
    "mobile",
    "email",
    "id_card",
    "account_name",
    "login_id",
)

_ALLOWED_TOP_FIELDS = frozenset({
    "v",
    "run_id",
    "seq",
    "type",
    "ts_wall",
    "mono_ms",
    "mode",
    "device_id",
    "generation",
    "item_id",
    "task",
    "attempt",
    "frame_id",
    "page",
    "subpage",
    "overlay",
    "tab",
    "state",
    "missing_signals",
    "conflict_signals",
    "field",
    "label",
    "value",
    "text",
    "unit",
    "available",
    "enabled",
    "source",
    "box",
    "score",
    "operation_id",
    "intent",
    "target",
    "reason",
    "permission_ok",
    "expected_cost",
    "actual_cost",
    "device_writes",
    "tap_status",
    "postcondition",
    "business_confirmed",
    "cleanup_ok",
    "status",
    "item",
    "quantity",
    "delta",
    "remaining_budget",
    "next_page",
    "capture_ms",
    "ocr_ms",
    "wait_ms",
    "elapsed_ms",
    "target_interval_ms",
    "backend",
    "bottleneck",
    "fields",
    "candidates",
    "evidence",
    "summary",
    "ok",
    "cancelled",
    "error",
    "pending_operation_id",
    "writes",
    "attempts",
    "recovery_ms",
    "last_frame_id",
    "details",
})


def _is_sensitive_key(key: str) -> bool:
    low = str(key).lower()
    return any(tok in low for tok in _SENSITIVE_KEY_SUBSTRINGS)


def sanitize_event_value(value: Any, *, depth: int = 0) -> Any:
    """Recursively redact sensitive keys and string values before persistence or UI."""
    if depth > 6:
        return "[DEPTH_LIMIT]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_sensitive_key(ks):
                out[ks] = "[REDACTED]"
            else:
                out[ks] = sanitize_event_value(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [sanitize_event_value(x, depth=depth + 1) for x in value[:100]]
    if isinstance(value, str):
        return redact_sensitive(value)[:512]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_sensitive(str(value))[:256]


def whitelist_business_event(ev: dict[str, Any]) -> dict[str, Any]:
    """Filter event fields through allowlist and redact sensitive contents."""
    cleaned: dict[str, Any] = {}
    for k, v in ev.items():
        ks = str(k)
        if _is_sensitive_key(ks):
            continue
        if ks in _ALLOWED_TOP_FIELDS:
            cleaned[ks] = sanitize_event_value(v)
    if "ts_wall" not in cleaned:
        cleaned["ts_wall"] = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="milliseconds")
    return cleaned


class BusinessLogStore:
    """Thread-safe JSONL business log with 7-day / 50 MiB retention and pagination."""

    def __init__(
        self,
        log_dir: Path | None = None,
        *,
        max_days: int = MAX_RETENTION_DAYS,
        max_total_bytes: int = MAX_TOTAL_BYTES,
        max_file_bytes: int = MAX_FILE_BYTES,
    ) -> None:
        self.log_dir = Path(log_dir) if log_dir is not None else (Path.home() / ".muv-studio" / "business_logs")
        self.max_days = max(1, int(max_days))
        self.max_total_bytes = max(1024, int(max_total_bytes))
        self.max_file_bytes = max(512, min(int(max_file_bytes), self.max_total_bytes))
        self._lock = threading.Lock()
        self._write_count = 0

    def _active_file_unlocked(self, incoming_bytes: int) -> Path:
        day = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        existing = sorted(self.log_dir.glob(f"business_{day}*.jsonl"))
        if not existing:
            return self.log_dir / f"business_{day}.jsonl"
        latest = existing[-1]
        try:
            if latest.stat().st_size + incoming_bytes <= self.max_file_bytes:
                return latest
        except OSError:
            return latest
        last_stem = latest.stem
        if "_" in last_stem[len(f"business_{day}"):]:
            try:
                next_idx = int(last_stem.rsplit("_", 1)[1]) + 1
            except ValueError:
                next_idx = len(existing) + 1
        else:
            next_idx = 1
        while True:
            cand = self.log_dir / f"business_{day}_{next_idx:03d}.jsonl"
            if not cand.exists():
                return cand
            next_idx += 1

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        cleaned = whitelist_business_event(event)
        line = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
        payload_bytes = len((line + "\n").encode("utf-8"))
        with self._lock:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            path = self._active_file_unlocked(payload_bytes)
            is_new_shard = not path.exists()
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            self._write_count += 1
            if is_new_shard or self._write_count % 200 == 0 or path.stat().st_size >= self.max_file_bytes:
                self._prune_unlocked()
        return cleaned

    def prune(self) -> dict[str, int]:
        with self._lock:
            return self._prune_unlocked()

    def _prune_unlocked(self) -> dict[str, int]:
        if not self.log_dir.is_dir():
            return {"removed_files": 0, "total_bytes": 0}
        files = sorted(self.log_dir.glob("business_*.jsonl"), key=lambda p: (p.stat().st_mtime, p.name))
        cutoff = time.time() - self.max_days * 86400
        removed = 0
        kept: list[Path] = []
        for f in files:
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    removed += 1
                else:
                    kept.append(f)
            except OSError:
                continue

        total = sum(p.stat().st_size for p in kept if p.exists())
        while total > self.max_total_bytes and len(kept) > 1:
            oldest = kept.pop(0)
            try:
                sz = oldest.stat().st_size
                oldest.unlink(missing_ok=True)
                total -= sz
                removed += 1
            except OSError:
                break
        return {"removed_files": removed, "total_bytes": max(0, total)}

    def query(
        self,
        *,
        run_id: str = "",
        item_id: str = "",
        task: str = "",
        event_type: str = "",
        keyword: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        lim = max(1, min(500, int(limit)))
        off = max(0, int(offset))
        kw = keyword.strip().lower()
        with self._lock:
            if not self.log_dir.is_dir():
                return {"items": [], "total": 0, "offset": off, "limit": lim, "has_more": False}
            files = sorted(self.log_dir.glob("business_*.jsonl"), reverse=True)

        matched: list[dict[str, Any]] = []
        for f in files:
            try:
                lines = f.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if run_id and str(ev.get("run_id", "")) != run_id:
                    continue
                if item_id and str(ev.get("item_id", "")) != item_id:
                    continue
                if task and str(ev.get("task", "")) != task:
                    continue
                if event_type and str(ev.get("type", "")) != event_type:
                    continue
                if kw and kw not in json.dumps(ev, ensure_ascii=False).lower():
                    continue
                matched.append(ev)

        total = len(matched)
        page = matched[off : off + lim]
        return {
            "items": page,
            "total": total,
            "offset": off,
            "limit": lim,
            "has_more": (off + lim) < total,
        }
