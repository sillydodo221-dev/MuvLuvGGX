"""Local JSONL worker process hosting RuntimeExecutor & QueueRunner (K02/K03, P02/Q03)."""

from __future__ import annotations

import os
import sys
import threading
from typing import Any, TextIO
import uuid

from .business_log import BusinessLogStore
from .contracts import PlanValidationError, TaskStatus
from .engine.cadence import ALLOWED_CAPTURE_INTERVALS_MS, CadenceScheduler
from .engine.cancel import CancelCoordinator
from .engine.runner import TaskHandler, evaluate_run_ok
from .engine.runtime import RuntimeExecutor
from .engine.session import RunSession
from .engine.steps import SystemMonotonicClock
from .games.ggx.catalog import GGX_CATALOG
from .plan import validate_and_freeze
from .protocol import ProtocolError, format_event, parse_command


class WorkerServer:
    """Single-run-at-a-time JSONL worker server backed by real GGX_REGISTRY handlers."""

    def __init__(
        self,
        *,
        stdin: TextIO = sys.stdin,
        stdout: TextIO = sys.stdout,
        stderr: TextIO = sys.stderr,
        handlers: dict[str, TaskHandler] | None = None,
        business_log: BusinessLogStore | None = None,
        initial_interval_ms: int = 250,
    ) -> None:
        self.stdin = stdin
        self.stdout = stdout
        self.stderr = stderr
        self.handlers = dict(handlers) if handlers is not None else None
        self.cadence = CadenceScheduler(initial_interval_ms)
        self.business_log = business_log
        self._out_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._session: RunSession | None = None
        self._cancel_coord: CancelCoordinator | None = None
        self._thread: threading.Thread | None = None

    def _emit_line(self, run_id: str, seq: int, ev_type: str, **payload: Any) -> None:
        line = format_event(run_id, seq, ev_type, **payload)
        with self._out_lock:
            self.stdout.write(line + "\n")
            self.stdout.flush()

    def _run_job(self, session: RunSession, coord: CancelCoordinator, runtime_config: dict[str, Any] | None = None) -> None:
        executor = RuntimeExecutor(
            cadence=self.cadence,
            business_log=self.business_log,
            custom_handlers=self.handlers,
            runtime_config=runtime_config,
            cancel_coord=coord,
        )
        try:
            runner, meta = executor.build_runner(
                session,
                event_sink=lambda ev_type, payload: self._emit_line(
                    session.run_id, session.next_seq(), ev_type, **payload
                ),
            )
            results = runner.run(session)
            summary = session.status_summary()
            all_ok = evaluate_run_ok(results, session.plan.mode)
            self._emit_line(
                session.run_id,
                session.next_seq(),
                "run_done",
                ok=all_ok,
                cancelled=session.cancel_token.is_cancelled,
                summary=summary,
                mode=session.plan.mode,
                source=meta.get("source", ""),
                error=meta.get("error", ""),
            )
        except Exception as exc:
            self._diag(f"worker_error: {type(exc).__name__}: {exc}")
            self._emit_line(
                session.run_id,
                session.next_seq(),
                "run_done",
                ok=False,
                cancelled=session.cancel_token.is_cancelled,
                error=f"{type(exc).__name__}: {exc}",
                summary=session.status_summary(),
            )
        finally:
            executor.close()
            with self._state_lock:
                self._thread = None

    def _diag(self, message: str) -> None:
        try:
            self.stderr.write(message + "\n")
            self.stderr.flush()
        except Exception:
            pass

    def serve(self) -> int:
        # Isolate JSONL protocol stream from C-level printf emitted by native DLLs (e.g. MuMu IPC).
        isolated_out: TextIO | None = None
        if self.stdout is sys.stdout and hasattr(sys.stdout, "fileno"):
            try:
                proto_fd = os.dup(1)
                os.dup2(2, 1)
                isolated_out = os.fdopen(proto_fd, "w", encoding="utf-8", errors="replace", newline="\n")
                self.stdout = isolated_out
                # Point sys.stdout to stderr so Python print()/logging never writes to a closed FD 1
                sys.stdout = sys.stderr
            except OSError:
                isolated_out = None
        try:
            for raw_line in self.stdin:
                if not raw_line.strip():
                    continue
                try:
                    cmd = parse_command(raw_line)
                except ProtocolError as exc:
                    self._diag(f"protocol_error: {exc}")
                    self._emit_line("system", 1, "error", code="protocol_error", message=str(exc))
                    continue

                if cmd.cmd == "ping":
                    self._emit_line(
                        cmd.run_id or "system",
                        1,
                        "pong",
                        interval_ms=self.cadence.interval_ms,
                        cadence_version=self.cadence.version,
                    )
                    continue

                if cmd.cmd == "set_cadence":
                    raw_ms = cmd.payload.get("interval_ms", self.cadence.interval_ms)
                    raw_ver = cmd.payload.get("version")
                    with self._state_lock:
                        sess = self._session
                    if (type(raw_ver) is not int or type(raw_ms) is not int or raw_ms not in ALLOWED_CAPTURE_INTERVALS_MS
                            or (sess is not None and cmd.run_id != sess.run_id)):
                        applied, active_ms, active_ver = False, self.cadence.interval_ms, self.cadence.version
                    else:
                        applied, active_ms, active_ver = self.cadence.set_interval_ms(raw_ms, version=raw_ver)
                    rid = sess.run_id if sess is not None else (cmd.run_id or "system")
                    seq = sess.next_seq() if sess is not None else 1
                    self._emit_line(
                        rid,
                        seq,
                        "cadence_ack",
                        applied=applied,
                        interval_ms=active_ms,
                        version=active_ver,
                    )
                    continue

                if cmd.cmd == "snapshot":
                    with self._state_lock:
                        sess = self._session
                    if sess is None or (cmd.run_id and cmd.run_id != sess.run_id):
                        self._emit_line(
                            cmd.run_id or "system",
                            1,
                            "snapshot",
                            active=False,
                            stale_run_id=bool(sess is not None and cmd.run_id and cmd.run_id != sess.run_id),
                            results=[],
                        )
                    else:
                        self._emit_line(
                            sess.run_id,
                            sess.next_seq(),
                            "snapshot",
                            active=True,
                            results=[r.to_dict() for r in sess.results],
                            summary=sess.status_summary(),
                        )
                    continue

                if cmd.cmd == "cancel":
                    with self._state_lock:
                        coord = self._cancel_coord
                        sess = self._session
                    if sess is not None and cmd.run_id and cmd.run_id != sess.run_id:
                        self._emit_line(
                            cmd.run_id,
                            1,
                            "stop_ack",
                            already_stopped=True,
                            ignored_stale_run=True,
                            write_revoked=False,
                            graceful_children=0,
                            forced_children=0,
                            inflight_pending_ops=[],
                        )
                        continue
                    self.cadence.notify_stop()
                    if coord is not None and sess is not None:
                        ack = coord.request_stop(str(cmd.payload.get("reason", "user_cancelled")))
                        self._emit_line(sess.run_id, sess.next_seq(), "stop_ack", **ack.to_dict())
                    else:
                        self._emit_line(
                            cmd.run_id or "system",
                            1,
                            "stop_ack",
                            already_stopped=True,
                            write_revoked=True,
                            graceful_children=0,
                            forced_children=0,
                            inflight_pending_ops=[],
                        )
                    continue

                if cmd.cmd == "start":
                    with self._state_lock:
                        busy = self._thread is not None and self._thread.is_alive()
                    if busy:
                        self._emit_line(cmd.run_id or "system", 1, "error", code="busy", message="已有运行中的任务")
                        continue
                    raw_plan = cmd.payload.get("plan")
                    try:
                        frozen = validate_and_freeze(raw_plan, catalog=GGX_CATALOG)
                    except PlanValidationError as exc:
                        self._emit_line(
                            cmd.run_id or "system",
                            1,
                            "run_done",
                            ok=False,
                            error=str(exc),
                            issues=[i.to_dict() for i in exc.issues],
                            summary={},
                        )
                        continue
                    run_id = cmd.run_id or f"run_{uuid.uuid4().hex[:8]}"
                    # Preload live_executor (numpy/cv2) on the MAIN thread before spawning worker thread
                    # to avoid Windows OpenBLAS DLL initialization deadlocks on background threads (R02 safe).
                    if frozen.mode == "live" or (
                        frozen.mode == "observe" and frozen.device is not None and frozen.device.serial.strip()
                    ):
                        try:
                            from .games.ggx import live_executor as _preload_live  # noqa: F401
                        except ImportError:
                            pass
                    # Starting a run must not consume revision 1 of its first live speed change.
                    self.cadence = CadenceScheduler(cmd.payload.get("interval_ms", self.cadence.interval_ms))
                    coord = CancelCoordinator()
                    session = RunSession(
                        run_id=run_id,
                        plan=frozen,
                        clock=SystemMonotonicClock(),
                        cancel_token=coord.token,
                    )
                    runtime_cfg = cmd.payload.get("runtime_config")
                    if not isinstance(runtime_cfg, dict):
                        runtime_cfg = None
                    with self._state_lock:
                        self._session = session
                        self._cancel_coord = coord
                        t = threading.Thread(target=self._run_job, args=(session, coord, runtime_cfg), daemon=True)
                        self._thread = t
                        t.start()
        finally:
            self.cadence.notify_stop()
            with self._state_lock:
                coord = self._cancel_coord
                t = self._thread
            if coord is not None:
                coord.request_stop("stdin_closed")
            if t is not None:
                t.join(timeout=3.0)
            if isolated_out is not None:
                try:
                    isolated_out.flush()
                    isolated_out.close()
                except Exception:
                    pass
        return 0
