"""Versioned JSONL worker protocol and deduplicating event stream tracker (K02)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
from typing import Any

PROTOCOL_VERSION = 1
ALLOWED_COMMANDS = frozenset({"start", "cancel", "snapshot", "ping", "set_cadence"})


class ProtocolError(ValueError):
    """Raised on malformed, unsupported-version, or unknown worker commands."""


@dataclass(frozen=True)
class Command:
    v: int
    cmd: str
    run_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


def parse_command(raw_line: str) -> Command:
    line = raw_line.strip()
    if not line:
        raise ProtocolError("empty_command")
    try:
        data = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid_json:{exc.msg}") from exc
    if not isinstance(data, dict):
        raise ProtocolError("command_must_be_object")
    v = data.get("v")
    if type(v) is not int or v != PROTOCOL_VERSION:
        raise ProtocolError(f"unsupported_version:{v!r}")
    cmd = data.get("cmd")
    if not isinstance(cmd, str) or cmd not in ALLOWED_COMMANDS:
        raise ProtocolError(f"unknown_command:{cmd!r}")
    run_id = str(data.get("run_id", ""))
    payload = {k: val for k, val in data.items() if k not in ("v", "cmd", "run_id")}
    return Command(v=v, cmd=cmd, run_id=run_id, payload=payload)


def format_event(run_id: str, seq: int, ev_type: str, **payload: Any) -> str:
    obj: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "run_id": run_id,
        "seq": seq,
        "type": ev_type,
        **payload,
    }
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


@dataclass
class TrackedResult:
    accepted: bool
    reason: str
    need_snapshot: bool = False
    event: dict[str, Any] | None = None


class EventStreamTracker:
    """Client-side tracker: dedupes (run_id, seq), drops stale runs, detects sequence gaps."""

    def __init__(self, active_run_id: str = "", *, max_events: int = 2000) -> None:
        self.active_run_id = active_run_id
        self.max_events = max(1, int(max_events))
        self.last_seq: int = 0
        self.terminal_seen: bool = False
        self.seen_seqs: set[int] = set()
        self._seen_order: deque[int] = deque()
        self.events: deque[dict[str, Any]] = deque(maxlen=self.max_events)
        self.bad_lines: int = 0

    def set_max_events(self, max_events: int) -> None:
        new_max = max(1, int(max_events))
        if new_max == self.max_events:
            return
        self.max_events = new_max
        self.events = deque(self.events, maxlen=new_max)
        while len(self._seen_order) > new_max:
            old_seq = self._seen_order.popleft()
            self.seen_seqs.discard(old_seq)

    def reset(self, run_id: str) -> None:
        self.active_run_id = run_id
        self.last_seq = 0
        self.terminal_seen = False
        self.seen_seqs.clear()
        self._seen_order.clear()
        self.events.clear()

    def ingest_line(self, raw_line: str) -> TrackedResult:
        try:
            ev = json.loads(raw_line)
        except json.JSONDecodeError:
            self.bad_lines += 1
            return TrackedResult(False, "invalid_json")
        if not isinstance(ev, dict):
            self.bad_lines += 1
            return TrackedResult(False, "not_object")
        if type(ev.get("v")) is not int or ev.get("v") != PROTOCOL_VERSION:
            self.bad_lines += 1
            return TrackedResult(False, "unsupported_version")

        run_id = str(ev.get("run_id", ""))
        seq = ev.get("seq")
        if type(seq) is not int or seq <= 0:
            self.bad_lines += 1
            return TrackedResult(False, "invalid_seq")

        if self.active_run_id and run_id != self.active_run_id:
            return TrackedResult(False, "stale_run_id")
        if not self.active_run_id:
            self.active_run_id = run_id

        if seq == self.last_seq or seq in self.seen_seqs:
            return TrackedResult(False, "duplicate_seq")

        if ev.get("type") == "run_done" and self.terminal_seen:
            return TrackedResult(False, "duplicate_terminal")

        need_snapshot = seq > self.last_seq + 1
        out_of_order = seq < self.last_seq
        if out_of_order:
            return TrackedResult(False, "out_of_order")

        if len(self._seen_order) >= self.max_events:
            old_seq = self._seen_order.popleft()
            self.seen_seqs.discard(old_seq)
        self.seen_seqs.add(seq)
        self._seen_order.append(seq)
        self.last_seq = seq
        self.events.append(ev)
        if ev.get("type") == "run_done":
            self.terminal_seen = True
        return TrackedResult(True, "accepted", need_snapshot=need_snapshot, event=ev)
