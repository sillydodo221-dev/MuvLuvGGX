"""Real RuntimeExecutor binding QueueRunner to GGX_REGISTRY & traceable scenarios (P02-P06, S07)."""

from __future__ import annotations

from importlib import resources
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..business_log import BusinessLogStore
from ..contracts import QueueItem, TaskStatus
from ..games.ggx.catalog import GGX_CATALOG
from ..games.ggx.pages.page_reader import read_page_snapshot
from ..games.ggx.registry import GGX_REGISTRY
from ..games.ggx.shared.task_base import TaskContext, TaskFrame
from .cadence import CadenceScheduler
from .cancel import CancelCoordinator
from .runner import EventSink, QueueRunner, RecoveryFn, TaskHandler
from .session import ItemOutcome, RunSession


def _coerce_frame(raw: Mapping[str, Any], default_id: int) -> TaskFrame:
    fid = int(raw.get("frame_id", default_id))
    texts = tuple(str(t) for t in raw.get("texts", ()))
    templates = tuple(str(t) for t in raw.get("templates", ()))
    extra = raw.get("extra", {})
    if not isinstance(extra, dict):
        extra = {}
    return TaskFrame(
        frame_id=fid,
        texts=texts,
        page_tag=str(raw.get("page_tag", "")),
        templates=templates,
        foreground_package=str(raw.get("foreground_package", "com.erolabs.kms.muvluvgg")),
        serial=str(raw.get("serial", "DEV-A")),
        is_blank=bool(raw.get("is_blank", False)),
        extra=dict(extra),
    )


def resolve_scenario_path(case_ref: str) -> Path | None:
    """Resolve a scenario JSON path across explicit file, tests/standalone/cases, and builtin_cases."""
    ref = str(case_ref or "").strip()
    if not ref:
        return None
    direct = Path(ref)
    if direct.is_file():
        return direct
    if direct.suffix != ".json":
        with_ext = Path(f"{ref}.json")
        if with_ext.is_file():
            return with_ext

    rel_candidates = [ref, f"{ref}.json" if not ref.endswith(".json") else ref]
    roots = [
        Path.cwd() / "tests" / "standalone" / "cases",
        Path(__file__).resolve().parents[3] / "tests" / "standalone" / "cases",
    ]
    for root in roots:
        for rel in rel_candidates:
            cand = root / rel
            if cand.is_file():
                return cand
        # Also search rank/ subdir for short names like K1_normal
        if root.is_dir():
            for sub in ("rank", "scenarios"):
                for rel in rel_candidates:
                    cand = root / sub / rel
                    if cand.is_file():
                        return cand

    try:
        builtin_dir = resources.files("standalone").joinpath("builtin_cases")
        for rel in rel_candidates:
            res = builtin_dir.joinpath(rel)
            if res.is_file():
                return Path(str(res))
    except (ModuleNotFoundError, FileNotFoundError, TypeError):
        pass
    return None


def load_scenario_frames(case_ref: str) -> tuple[dict[str, tuple[TaskFrame, ...]], dict[str, Any]] | tuple[None, dict[str, Any]]:
    """Load multi-frame task scenario JSON.

    Supports formats:
      1) {"tasks": {"rank": [frame, ...], "daily": [frame, ...]}}
      2) {"task": "rank", "frames": [frame, ...]}
      3) {"frames": [frame, ...]}  (applies to "__default__")
    Returns (None, {"error": reason}) when missing or invalid (NEVER synthesizes fake success!).
    """
    path = resolve_scenario_path(case_ref)
    if path is None:
        return None, {"error": f"missing_scenario:{case_ref}"}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, {"error": f"invalid_scenario_json:{exc}"}
    if not isinstance(data, dict):
        return None, {"error": "scenario_must_be_object"}

    mapping: dict[str, tuple[TaskFrame, ...]] = {}
    if isinstance(data.get("tasks"), dict):
        for tk, raw_list in data["tasks"].items():
            if isinstance(raw_list, list):
                mapping[str(tk)] = tuple(_coerce_frame(f, idx + 1) for idx, f in enumerate(raw_list) if isinstance(f, dict))
    elif isinstance(data.get("frames"), list):
        raw_frames = data["frames"]
        # If frames are generic runner step objects (no page_tag/texts), wrap transparently? No: keep strict.
        frames = tuple(_coerce_frame(f, idx + 1) for idx, f in enumerate(raw_frames) if isinstance(f, dict))
        key = str(data.get("task", "__default__"))
        mapping[key] = frames
    else:
        return None, {"error": f"scenario_missing_frames:{case_ref}"}

    if not mapping:
        return None, {"error": f"scenario_empty:{case_ref}"}

    meta = {
        "path": str(path),
        "case_id": str(data.get("case_id", path.stem)),
        "scenario_tasks": sorted(mapping.keys()),
        "recovery_frames": data.get("recovery_frames", []),
    }
    return mapping, meta


class RuntimeExecutor:
    """Executes RunSession using real GGX_REGISTRY handlers with strict replay/observe safety."""

    def __init__(
        self,
        *,
        cadence: CadenceScheduler | None = None,
        business_log: BusinessLogStore | None = None,
        custom_handlers: dict[str, TaskHandler] | None = None,
        recovery_fn: RecoveryFn | None = None,
        runtime_config: Mapping[str, Any] | None = None,
        cancel_coord: CancelCoordinator | None = None,
    ) -> None:
        self.cadence = CadenceScheduler() if cadence is None else cadence
        self.business_log = business_log
        self.custom_handlers = dict(custom_handlers) if custom_handlers is not None else None
        self._explicit_recovery_fn = recovery_fn
        self.runtime_config: dict[str, Any] = dict(runtime_config) if runtime_config else {}
        self.cancel_coord = cancel_coord
        self._active_live_session: Any = None

    def close(self) -> None:
        if self._active_live_session is not None:
            try:
                self._active_live_session.close()
            finally:
                self._active_live_session = None

    def build_runner(
        self,
        session: RunSession,
        *,
        event_sink: EventSink | None = None,
    ) -> tuple[QueueRunner, dict[str, Any]]:
        def _sink(ev_type: str, payload: dict[str, Any]) -> None:
            enriched = {
                "mode": session.plan.mode,
                "target_interval_ms": self.cadence.interval_ms,
                **payload,
            }
            if self.business_log is not None:
                try:
                    self.business_log.append({"v": 1, "run_id": session.run_id, "type": ev_type, **enriched})
                except OSError:
                    pass
            if event_sink is not None:
                event_sink(ev_type, enriched)

        if self.custom_handlers is not None:
            return QueueRunner(self.custom_handlers, recovery_fn=self._explicit_recovery_fn, event_sink=_sink), {"source": "custom_handlers"}

        mode = session.plan.mode
        if mode == "replay":
            scenario_map, meta = load_scenario_frames(session.plan.case)
            if scenario_map is None:
                err_code = str(meta.get("error", f"missing_scenario:{session.plan.case}"))

                def _reject(_sess: RunSession, item: QueueItem) -> ItemOutcome:
                    return ItemOutcome(
                        item_id=item.item_id,
                        task=item.task,
                        status=TaskStatus.BLOCKED,
                        reason=err_code,
                        attempts=1,
                        elapsed_ms=0,
                        writes=0,
                        business_confirmed=False,
                        cleanup_ok=False,
                        details={"device_writes": 0},
                    )

                handlers = {tk: _reject for tk in GGX_REGISTRY}
                return QueueRunner(handlers, recovery_fn=None, event_sink=_sink), {"source": "missing_scenario", "error": err_code}

            handlers = self._build_replay_handlers(scenario_map, _sink)
            rec_fn = self._explicit_recovery_fn or self._build_default_recovery(meta, _sink)
            return QueueRunner(handlers, recovery_fn=rec_fn, event_sink=_sink), {"source": "replay_registry", **meta}

        if mode == "observe":
            if session.plan.device is not None and session.plan.device.serial.strip():
                handlers = self._build_live_observe_handlers(session, _sink)
                return QueueRunner(handlers, recovery_fn=None, event_sink=_sink), {"source": "observe_live"}
            handlers = self._build_observe_handlers(_sink)
            return QueueRunner(handlers, recovery_fn=None, event_sink=_sink), {"source": "observe_readonly"}

        # Live mode strictly requires bound device + confirmed authorization
        dev = session.plan.device
        auth = session.plan.authorization
        if dev is None or not dev.serial.strip() or auth is None or not auth.confirmed or not auth.account_confirmed:
            def _live_denied(_sess: RunSession, item: QueueItem) -> ItemOutcome:
                return ItemOutcome(
                    item_id=item.item_id,
                    task=item.task,
                    status=TaskStatus.BLOCKED,
                    reason="live_authorization_missing",
                    attempts=1,
                    elapsed_ms=0,
                    writes=0,
                    business_confirmed=False,
                    cleanup_ok=False,
                    details={"device_writes": 0},
                )

            return QueueRunner({tk: _live_denied for tk in GGX_REGISTRY}, recovery_fn=None, event_sink=_sink), {"source": "live_blocked"}

        handlers = self._build_live_handlers(session, _sink)
        return QueueRunner(handlers, recovery_fn=None, event_sink=_sink), {"source": "live_executor"}

    def _build_replay_handlers(
        self,
        scenario_map: dict[str, tuple[TaskFrame, ...]],
        emit: EventSink,
    ) -> dict[str, TaskHandler]:
        handlers: dict[str, TaskHandler] = {}
        for task_key, reg in GGX_REGISTRY.items():
            def _make_handler(tk: str, fn) -> TaskHandler:
                def _handler(session: RunSession, item: QueueItem) -> ItemOutcome:
                    t0 = session.clock.now_ms()
                    if session.cancel_token.is_cancelled:
                        return ItemOutcome(item.item_id, tk, TaskStatus.STOPPED, session.cancel_token.reason or "cancelled", 1, 0)

                    # Match item_id first, then task_key, then __default__ (NEVER fall back on empty list!)
                    if item.item_id in scenario_map:
                        frames: Sequence[TaskFrame] | None = scenario_map[item.item_id]
                    elif tk in scenario_map:
                        frames = scenario_map[tk]
                    elif "__default__" in scenario_map:
                        frames = scenario_map["__default__"]
                    else:
                        frames = None
                    if frames is None:
                        return ItemOutcome(
                            item_id=item.item_id,
                            task=tk,
                            status=TaskStatus.BLOCKED,
                            reason=f"missing_task_frames:{tk}",
                            attempts=1,
                            elapsed_ms=max(0, session.clock.now_ms() - t0),
                            writes=0,
                            business_confirmed=False,
                            cleanup_ok=False,
                            details={"device_writes": 0},
                        )

                    # Emit structured page & field events for the scenario frames
                    last_fid: int | None = None
                    last_page = ""
                    for fr in frames:
                        if session.cancel_token.is_cancelled:
                            break
                        last_fid = fr.frame_id
                        snap = read_page_snapshot(fr, task_hint=tk)
                        if snap.page != last_page:
                            emit(
                                "page_changed",
                                {
                                    "item_id": item.item_id,
                                    "task": tk,
                                    "frame_id": snap.frame_id,
                                    "page": snap.page,
                                    "subpage": snap.subpage,
                                    "overlay": snap.overlay or None,
                                    "tab": snap.tab or None,
                                    "state": snap.state,
                                    "missing_signals": list(snap.missing_signals),
                                    "conflict_signals": list(snap.conflict_signals),
                                    "evidence": list(snap.evidence_texts[:6]),
                                },
                            )
                            last_page = snap.page
                        for pf in snap.fields:
                            emit(
                                "field_changed",
                                {
                                    "item_id": item.item_id,
                                    "task": tk,
                                    "frame_id": pf.frame_id,
                                    **pf.to_dict(),
                                },
                            )

                    ctx = TaskContext(
                        run_id=session.run_id,
                        item_id=item.item_id,
                        serial=(
                            session.plan.device.serial
                            if session.plan.device
                            else (frames[0].serial if frames else "DEV-A")
                        ),
                        region=str(item.params_dict().get("region", "")),
                        cancel_token=session.cancel_token,
                        granted_capabilities=frozenset(
                            session.plan.authorization.allowed_capabilities
                            if session.plan.authorization is not None
                            else ()
                        ),
                    )
                    res = fn(ctx, frames, item.params_dict())
                    act_frames: Sequence[tuple[str, int | None]] = res.action_frames or tuple(ctx.action_frames)
                    if len(act_frames) == len(res.actions):
                        for act, af_fid in act_frames:
                            emit(
                                "action_simulated",
                                {
                                    "item_id": item.item_id,
                                    "task": tk,
                                    "frame_id": af_fid if af_fid is not None else last_fid,
                                    "intent": act,
                                    "device_writes": 0,
                                    "reason": res.reason,
                                },
                            )
                    else:
                        for act in res.actions:
                            emit(
                                "action_simulated",
                                {
                                    "item_id": item.item_id,
                                    "task": tk,
                                    "frame_id": last_fid,
                                    "intent": act,
                                    "device_writes": 0,
                                    "reason": res.reason,
                                },
                            )

                    emit(
                        "verified",
                        {
                            "item_id": item.item_id,
                            "task": tk,
                            "frame_id": last_fid,
                            "status": res.status.value,
                            "reason": res.reason,
                            "business_confirmed": res.business_confirmed,
                            "cleanup_ok": res.cleanup_ok,
                            "device_writes": 0,
                            "pending_operation_id": res.pending_operation_id,
                        },
                    )
                    elapsed = max(0, session.clock.now_ms() - t0)
                    return ItemOutcome(
                        item_id=item.item_id,
                        task=tk,
                        status=res.status,
                        reason=res.reason,
                        attempts=1,
                        elapsed_ms=elapsed,
                        writes=0,  # Replay mode NEVER writes to a real device!
                        last_frame_id=last_fid,
                        pending_operation_id=res.pending_operation_id,
                        business_confirmed=res.business_confirmed,
                        cleanup_ok=res.cleanup_ok,
                        details={
                            **res.details,
                            "simulated_writes": res.writes,
                            "simulated_actions": list(res.actions),
                            "device_writes": 0,
                        },
                    )

                return _handler

            handlers[task_key] = _make_handler(task_key, reg.fn)
        return handlers

    def _make_live_session(self, session: RunSession, emit: EventSink, *, mode: str) -> Any:
        if self._active_live_session is not None:
            return self._active_live_session
        from ..games.ggx.live_executor import LiveRuntimeSession

        dev = session.plan.device
        auth = session.plan.authorization
        rc = self.runtime_config
        anon_acct = (
            auth.anon_account_id
            if (auth is not None and auth.anon_account_id)
            else str(rc.get("anon_account_id") or "acct_live_local")
        )
        target_region = (
            auth.region
            if (auth is not None and auth.region)
            else str(rc.get("region") or "")
        )
        live = LiveRuntimeSession(
            mode=mode,
            serial=(dev.serial if dev is not None else ""),
            adb_path=(rc.get("adb_path") or (dev.adb_path if dev is not None else "")),
            resource_dir=rc.get("resource_dir"),
            ledger_path=rc.get("ledger_path"),
            capture_mode=str(rc.get("capture_mode") or "auto"),
            mumu_vm_index=int(rc.get("mumu_vm_index", 0) or 0),
            ocr_fast_mode=bool(rc.get("ocr_fast_mode", True)),
            ocr_threads=int(rc.get("ocr_threads", 0) or 0),
            allowed_tasks=(auth.allowed_tasks if auth is not None else ()),
            allowed_capabilities=(auth.allowed_capabilities if auth is not None else ()),
            cadence=self.cadence,
            cancel_token=session.cancel_token,
            cancel_coord=self.cancel_coord,
            event_sink=emit,
            run_id=session.run_id,
            plan_digest=session.plan.digest,
            period_key=str(rc.get("period_key") or ""),
            generation=int(rc.get("generation", 1) or 1),
            anon_account_id=anon_acct,
            region=target_region,
            operator_confirmed=bool(auth.account_confirmed) if auth is not None else False,
            region_verified=bool(rc.get("region_verified", False)),
        )
        live.open()
        self._active_live_session = live
        return live

    def _build_live_observe_handlers(self, session: RunSession, emit: EventSink) -> dict[str, TaskHandler]:
        handlers: dict[str, TaskHandler] = {}
        for task_key in GGX_REGISTRY:
            def _make_obs(tk: str) -> TaskHandler:
                def _obs_handler(sess: RunSession, item: QueueItem) -> ItemOutcome:
                    if sess.cancel_token.is_cancelled:
                        return ItemOutcome(item.item_id, tk, TaskStatus.STOPPED, sess.cancel_token.reason or "cancelled", 1, 0)
                    try:
                        live = self._make_live_session(sess, emit, mode="observe")
                        return live.observe_once(item)
                    except Exception as exc:
                        return ItemOutcome(
                            item_id=item.item_id,
                            task=tk,
                            status=TaskStatus.BLOCKED,
                            reason=f"observe_live_error:{type(exc).__name__}:{exc}",
                            attempts=1,
                            elapsed_ms=0,
                            writes=0,
                            business_confirmed=False,
                            cleanup_ok=False,
                            details={"device_writes": 0, "mode": "observe"},
                        )

                return _obs_handler

            handlers[task_key] = _make_obs(task_key)
        return handlers

    def _build_live_handlers(self, session: RunSession, emit: EventSink) -> dict[str, TaskHandler]:
        from ..games.ggx.live_executor import LIVE_TASK_HANDLERS

        handlers: dict[str, TaskHandler] = {}
        for task_key, fn in LIVE_TASK_HANDLERS.items():
            def _make_live(tk: str, live_fn) -> TaskHandler:
                def _live_handler(sess: RunSession, item: QueueItem) -> ItemOutcome:
                    if sess.cancel_token.is_cancelled:
                        return ItemOutcome(item.item_id, tk, TaskStatus.STOPPED, sess.cancel_token.reason or "cancelled", 1, 0)
                    spec = GGX_CATALOG.get_task(tk)
                    if spec is None or not spec.live_enabled or "live" not in spec.allowed_modes:
                        return ItemOutcome(
                            item_id=item.item_id,
                            task=tk,
                            status=TaskStatus.BLOCKED,
                            reason=f"live_not_enabled:{tk}",
                            attempts=1,
                            elapsed_ms=0,
                            writes=0,
                            business_confirmed=False,
                            cleanup_ok=False,
                            details={"device_writes": 0},
                        )
                    auth = sess.plan.authorization
                    if auth is None or tk not in auth.allowed_tasks:
                        return ItemOutcome(
                            item_id=item.item_id,
                            task=tk,
                            status=TaskStatus.BLOCKED,
                            reason=f"unauthorized_task:{tk}",
                            attempts=1,
                            elapsed_ms=0,
                            writes=0,
                            business_confirmed=False,
                            cleanup_ok=False,
                            details={"device_writes": 0},
                        )
                    w0 = self._active_live_session.total_writes if self._active_live_session is not None else 0
                    try:
                        live = self._make_live_session(sess, emit, mode="live")
                        w0 = live.total_writes
                        outcome = live_fn(live, item)
                        if tk in ("sim", "activity", "enhance", "dig") and (tk != "sim" or "main" in item.params.get("branches", ())):
                            live.daily_attempted.add(tk)
                        return outcome
                    except Exception as exc:
                        item_writes = max(0, (self._active_live_session.total_writes - w0) if self._active_live_session is not None else 0)
                        return ItemOutcome(
                            item_id=item.item_id,
                            task=tk,
                            status=TaskStatus.UNKNOWN if item_writes > 0 else TaskStatus.BLOCKED,
                            reason=f"live_error:{type(exc).__name__}:{exc}",
                            attempts=1,
                            elapsed_ms=0,
                            writes=item_writes,
                            business_confirmed=False,
                            cleanup_ok=False,
                            details={"device_writes": item_writes},
                        )

                return _live_handler

            handlers[task_key] = _make_live(task_key, fn)
        return handlers

    def _build_observe_handlers(self, emit: EventSink) -> dict[str, TaskHandler]:
        handlers: dict[str, TaskHandler] = {}
        for task_key in GGX_REGISTRY:
            def _make_obs(tk: str) -> TaskHandler:
                def _obs_handler(session: RunSession, item: QueueItem) -> ItemOutcome:
                    if session.cancel_token.is_cancelled:
                        return ItemOutcome(item.item_id, tk, TaskStatus.STOPPED, session.cancel_token.reason or "cancelled", 1, 0)
                    emit(
                        "page_changed",
                        {
                            "item_id": item.item_id,
                            "task": tk,
                            "frame_id": None,
                            "page": "observe_no_device",
                            "state": "skipped",
                            "reason": "observe_no_device_no_capture",
                            "device_writes": 0,
                        },
                    )
                    return ItemOutcome(
                        item_id=item.item_id,
                        task=tk,
                        status=TaskStatus.SKIPPED,
                        reason="observe_no_device_no_capture",
                        attempts=1,
                        elapsed_ms=0,
                        writes=0,
                        business_confirmed=False,
                        cleanup_ok=True,
                        details={
                            "device_writes": 0,
                            "mode": "observe",
                            "observe_state": "no_device",
                            "device_connected": False,
                            "captured": False,
                            "message": "未连接设备，未采集画面",
                        },
                    )

                return _obs_handler

            handlers[task_key] = _make_obs(task_key)
        return handlers

    def _build_default_recovery(self, meta: dict[str, Any], emit: EventSink) -> RecoveryFn:
        def _recover(session: RunSession, item: QueueItem, outcome: ItemOutcome) -> tuple[bool, int, str]:
            t0 = session.clock.now_ms()
            if outcome.pending_operation_id:
                return False, 0, "recovery_blocked_pending_op"
            if session.plan.recovery.mode == "wait":
                emit(
                    "decision",
                    {
                        "item_id": item.item_id,
                        "task": item.task,
                        "intent": "recovery_wait",
                        "reason": f"recover_from:{outcome.reason}",
                        "device_writes": 0,
                    },
                )
            raw_rec = meta.get("recovery_frames") or []
            if not raw_rec:
                return False, max(0, session.clock.now_ms() - t0), "recovery_no_frames"
            frames = tuple(_coerce_frame(f, idx + 1) for idx, f in enumerate(raw_rec) if isinstance(f, dict))
            ctx = TaskContext(
                run_id=session.run_id,
                item_id=f"{item.item_id}:recover",
                cancel_token=session.cancel_token,
            )
            res = GGX_REGISTRY["recover"].fn(ctx, frames, {"mode": session.plan.recovery.mode, "timeout_s": session.plan.recovery.timeout_s})
            elapsed = max(0, session.clock.now_ms() - t0)
            return res.status == TaskStatus.SUCCESS, elapsed, res.reason

        return _recover
