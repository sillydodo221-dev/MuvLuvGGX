"""Unified cooperative cancellation and owned-child cleanup (K03)."""

from __future__ import annotations

from dataclasses import dataclass
import subprocess
import threading
from typing import Any, Callable, Sequence

from .steps import CancelToken


@dataclass(frozen=True)
class StopAck:
    already_stopped: bool
    reason: str
    write_revoked: bool
    graceful_children: int
    forced_children: int
    inflight_pending_ops: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "already_stopped": self.already_stopped,
            "reason": self.reason,
            "write_revoked": self.write_revoked,
            "graceful_children": self.graceful_children,
            "forced_children": self.forced_children,
            "inflight_pending_ops": list(self.inflight_pending_ops),
        }


class CancelCoordinator:
    """Revokes write permissions first, cancels token, and reaps owned subprocesses."""

    def __init__(self, token: CancelToken | None = None) -> None:
        self.token = CancelToken() if token is None else token
        self._lock = threading.Lock()
        self._revokers: list[Callable[[], None]] = []
        self._children: list[subprocess.Popen[Any]] = []
        self._inflight_ops: list[str] = []
        self._pending_providers: list[Callable[[], Sequence[str]]] = []
        self._last_ack: StopAck | None = None

    def register_write_revoker(self, fn: Callable[[], None]) -> None:
        with self._lock:
            self._revokers.append(fn)

    def register_pending_ops_provider(self, fn: Callable[[], Sequence[str]]) -> None:
        with self._lock:
            self._pending_providers.append(fn)

    def register_child(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._children.append(proc)

    def record_inflight_write(self, operation_id: str) -> None:
        with self._lock:
            if operation_id and operation_id not in self._inflight_ops:
                self._inflight_ops.append(operation_id)

    def clear_inflight_write(self, operation_id: str) -> None:
        with self._lock:
            if operation_id in self._inflight_ops:
                self._inflight_ops.remove(operation_id)

    def _collect_inflight_ops(self) -> tuple[str, ...]:
        with self._lock:
            ops = list(self._inflight_ops)
            providers = list(self._pending_providers)
        seen = set(ops)
        for fn in providers:
            try:
                provided = fn()
            except Exception:
                continue
            for op_id in provided:
                if op_id and op_id not in seen:
                    seen.add(op_id)
                    ops.append(op_id)
        return tuple(ops)

    def request_stop(self, reason: str = "user_cancelled", *, reap_timeout_s: float = 1.5) -> StopAck:
        with self._lock:
            if self._last_ack is not None:
                prev_reason = self._last_ack.reason
                already = True
                revokers: list[Callable[[], None]] = []
                children: list[subprocess.Popen[Any]] = []
            else:
                prev_reason = ""
                already = False
                revokers = list(self._revokers)
                children = list(self._children)

        if already:
            return StopAck(
                already_stopped=True,
                reason=prev_reason,
                write_revoked=True,
                graceful_children=0,
                forced_children=0,
                inflight_pending_ops=self._collect_inflight_ops(),
            )

        # 1. Revoke write permissions BEFORE acknowledging stop
        for fn in revokers:
            try:
                fn()
            except Exception:
                pass

        # 2. Set cooperative cancel flag
        self.token.cancel(reason)

        # 3. Reap owned subprocesses with graceful -> forced escalation
        graceful = 0
        forced = 0
        for proc in children:
            if proc.poll() is not None:
                continue
            try:
                proc.terminate()
                proc.wait(timeout=reap_timeout_s)
                graceful += 1
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
                forced += 1
            except Exception:
                pass

        inflight = self._collect_inflight_ops()
        ack = StopAck(
            already_stopped=False,
            reason=reason or "user_cancelled",
            write_revoked=True,
            graceful_children=graceful,
            forced_children=forced,
            inflight_pending_ops=inflight,
        )
        with self._lock:
            self._last_ack = ack
        return ack
