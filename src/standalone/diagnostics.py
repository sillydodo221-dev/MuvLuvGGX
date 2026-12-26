"""Structured diagnostics, redaction, bounded rotation, and safe bundle export (K09)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import time
from typing import Any, Iterable
import zipfile

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(password|passwd|token|secret|api_key)\s*[:=]\s*[^\s\"',}]+"), r"\1=<redacted>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<redacted_email>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}:\d{2,5}\b"), "<redacted_endpoint>"),
    (re.compile(r"(?i)[a-z]:\\Users\\[^\\/\s\"']+"), r"<USER_HOME>"),
    (re.compile(r"(?i)/home/[^/\s\"']+"), r"<USER_HOME>"),
    (re.compile(r"\bemulator-\d{4,5}\b"), "<redacted_serial>"),
)

_FORBIDDEN_EXPORT_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".db", ".pem", ".key"})
_FORBIDDEN_EXPORT_TOKENS = ("ocr_dump", "fullscreen_ocr", "credential", "secret", "password", "ledger")


def redact_sensitive(text: str) -> str:
    out = str(text)
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


class DiagnosticsLogger:
    """Bounded JSONL logger that never deletes ledgers and disables screenshots by default."""

    def __init__(
        self,
        log_dir: Path,
        *,
        max_bytes: int = 256 * 1024,
        max_files: int = 5,
        screenshots_enabled: bool = False,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.max_bytes = max(1024, int(max_bytes))
        self.max_files = max(1, int(max_files))
        self.screenshots_enabled = bool(screenshots_enabled)
        self.log_write_error = False
        self.last_error = ""
        self._rotate_seq = 0
        self._current = self.log_dir / "diagnostics.jsonl"

    def _rotate_if_needed(self) -> None:
        if not self._current.is_file():
            return
        if self._current.stat().st_size < self.max_bytes:
            return
        self._rotate_seq += 1
        ts_name = (
            f"diagnostics-{time.strftime('%Y%m%d-%H%M%S')}-"
            f"{int(time.time() * 1000) % 1000:03d}-{self._rotate_seq:04d}.jsonl"
        )
        rotated = self.log_dir / ts_name
        self._current.rename(rotated)
        # Only rotate diagnostics-*.jsonl files; NEVER touch ledger or other files
        old = sorted(self.log_dir.glob("diagnostics-*.jsonl"))
        excess = len(old) - (self.max_files - 1)
        for path in old[: max(0, excess)]:
            try:
                path.unlink()
            except OSError:
                pass

    def emit(self, event_type: str, **fields: Any) -> bool:
        safe_fields: dict[str, Any] = {}
        for k, v in fields.items():
            if isinstance(v, str):
                safe_fields[k] = redact_sensitive(v)
            else:
                safe_fields[k] = v
        record = {
            "ts": round(time.time(), 3),
            "type": event_type,
            **safe_fields,
        }
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._rotate_if_needed()
            with self._current.open("a", encoding="utf-8") as fh:
                fh.write(line)
            return True
        except OSError as exc:
            self.log_write_error = True
            self.last_error = redact_sensitive(str(exc))
            return False


def _is_export_allowed(path: Path) -> bool:
    name_low = path.name.lower()
    if path.suffix.lower() in _FORBIDDEN_EXPORT_SUFFIXES:
        return False
    if any(tok in name_low for tok in _FORBIDDEN_EXPORT_TOKENS):
        return False
    return path.suffix.lower() in (".jsonl", ".log", ".json", ".txt")


def export_redacted_bundle(
    out_zip: Path,
    *,
    files: Iterable[Path],
    preview_only: bool = False,
) -> dict[str, Any]:
    included: list[str] = []
    excluded: list[str] = []
    candidates: list[Path] = []
    for raw_p in files:
        p = Path(raw_p)
        if not p.is_file() or not _is_export_allowed(p):
            excluded.append(p.name)
            continue
        included.append(p.name)
        candidates.append(p)

    if preview_only:
        return {"preview_only": True, "included": included, "excluded": excluded, "zip_path": ""}

    out = Path(out_zip)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in candidates:
            raw_text = p.read_text(encoding="utf-8", errors="replace")
            zf.writestr(p.name, redact_sensitive(raw_text).encode("utf-8"))
    return {"preview_only": False, "included": included, "excluded": excluded, "zip_path": str(out)}
