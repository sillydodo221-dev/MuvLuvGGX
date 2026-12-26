"""Deterministic multi-frame replay adapter (no ADB, no network, no Maa)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..contracts import TaskStatus


class ReplayError(Exception):
    """Base error for replay definition or execution failures."""


class MissingFixtureError(ReplayError):
    """Raised when a declared fixture file does not exist."""


class FrameReadError(ReplayError):
    """Raised when a frame capture fails."""


class DeviceOfflineError(ReplayError):
    """Raised when a simulated device disconnect occurs."""


class FramesExhaustedError(ReplayError):
    """Raised when no more replay frames are available."""


class WriteForbiddenError(ReplayError):
    """Raised when an action write is attempted in observe mode or after cancel."""


@dataclass
class FakeClock:
    now_ms: int = 0

    def advance_ms(self, delta_ms: int) -> int:
        if delta_ms < 0:
            raise ValueError("FakeClock cannot move backwards")
        self.now_ms += delta_ms
        return self.now_ms

    def sleep_ms(self, delta_ms: int) -> int:
        return self.advance_ms(delta_ms)


@dataclass(frozen=True)
class Frame:
    frame_id: int
    timestamp_ms: int
    state_tag: str
    width: int = 1280
    height: int = 720
    ocr_texts: tuple[str, ...] = ()
    fixture_path: str = ""
    source: str = "synthetic"
    fault: str = ""  # "" | "read_error" | "disconnect"

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "timestamp_ms": self.timestamp_ms,
            "width": self.width,
            "height": self.height,
            "state_tag": self.state_tag,
            "ocr_texts": list(self.ocr_texts),
            "fixture_path": self.fixture_path,
            "source": self.source,
            "fault": self.fault,
        }


@dataclass(frozen=True)
class RecordedAction:
    seq: int
    timestamp_ms: int
    frame_id: int
    kind: str
    target: str
    detail: str = ""

    def signature(self) -> str:
        return f"{self.kind}:{self.target}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "timestamp_ms": self.timestamp_ms,
            "frame_id": self.frame_id,
            "kind": self.kind,
            "target": self.target,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ReplayFault:
    kind: str  # "cancel" | "disconnect" | "read_error"
    at_step: int
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "at_step": self.at_step, "reason": self.reason}


@dataclass(frozen=True)
class DecisionRule:
    when_state: str
    action_kind: str = ""
    action_target: str = ""
    detail: str = ""
    next_status: str = ""
    max_times: int = 1
    reason: str = ""


@dataclass(frozen=True)
class ReplayCase:
    case_id: str
    description: str
    source: str
    expected_status: TaskStatus
    frames: tuple[Frame, ...]
    rules: tuple[DecisionRule, ...]
    faults: tuple[ReplayFault, ...] = ()
    allowed_actions: tuple[str, ...] = ()
    expected_actions: tuple[str, ...] = ()
    forbidden_actions: tuple[str, ...] = ()
    max_steps: int = 16
    allow_writes: bool = True
    step_interval_ms: int = 500
    assert_exact_actions: bool = True
    stall_limit: int = 3


class ReplayDevice:
    """Simulated frame source and action recorder with strict safety guards."""

    def __init__(
        self,
        frames: Sequence[Frame],
        clock: FakeClock,
        *,
        base_dir: Path | None = None,
        allow_writes: bool = True,
    ) -> None:
        self._frames = list(frames)
        self._cursor = 0
        self.clock = clock
        self.base_dir = base_dir
        self.allow_writes = allow_writes
        self.cancelled = False
        self.cancel_reason = ""
        self.actions: list[RecordedAction] = []
        self.captured_frame_ids: list[int] = []
        self.seen_frame_ids: set[int] = set()
        self.last_frame_duplicate: bool = False

    def cancel(self, reason: str = "user_cancelled") -> None:
        self.cancelled = True
        self.cancel_reason = reason

    def capture(self) -> Frame:
        if self._cursor >= len(self._frames):
            raise FramesExhaustedError(f"帧序列已耗尽（共 {len(self._frames)} 帧）")
        frame = self._frames[self._cursor]
        self._cursor += 1
        if frame.timestamp_ms > self.clock.now_ms:
            self.clock.now_ms = frame.timestamp_ms
        if frame.fixture_path:
            fpath = Path(frame.fixture_path)
            if not fpath.is_absolute() and self.base_dir is not None:
                fpath = self.base_dir / fpath
            if not fpath.is_file():
                raise MissingFixtureError(f"缺少回放样本文件：{fpath}")
        if frame.fault == "read_error":
            raise FrameReadError(f"帧 {frame.frame_id} 读图失败")
        if frame.fault == "disconnect":
            raise DeviceOfflineError(f"帧 {frame.frame_id} 设备已掉线")
        self.last_frame_duplicate = frame.frame_id in self.seen_frame_ids
        self.seen_frame_ids.add(frame.frame_id)
        self.captured_frame_ids.append(frame.frame_id)
        return frame

    def emit_action(self, frame_id: int, kind: str, target: str, detail: str = "") -> RecordedAction:
        if self.cancelled:
            raise WriteForbiddenError("收到取消信号后禁止发出动作")
        if not self.allow_writes:
            raise WriteForbiddenError("当前模式禁止写入动作")
        action = RecordedAction(
            seq=len(self.actions) + 1,
            timestamp_ms=self.clock.now_ms,
            frame_id=frame_id,
            kind=kind,
            target=target,
            detail=detail,
        )
        self.actions.append(action)
        return action


@dataclass(frozen=True)
class ReplayResult:
    case_id: str
    ok: bool
    status: TaskStatus
    expected_status: TaskStatus
    reason: str
    elapsed_ms: int
    actions: tuple[RecordedAction, ...]
    events: tuple[dict[str, Any], ...]
    failures: tuple[str, ...] = ()
    unexpected_actions: tuple[str, ...] = ()
    forbidden_hits: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "ok": self.ok,
            "status": self.status.value,
            "expected_status": self.expected_status.value,
            "reason": self.reason,
            "elapsed_ms": self.elapsed_ms,
            "actions": [a.to_dict() for a in self.actions],
            "events": list(self.events),
            "failures": list(self.failures),
            "unexpected_actions": list(self.unexpected_actions),
            "forbidden_hits": list(self.forbidden_hits),
        }


def load_case(source: Path | Mapping[str, Any]) -> ReplayCase:
    data: Mapping[str, Any]
    if isinstance(source, Path):
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    else:
        data = source

    if not isinstance(data, Mapping):
        raise ReplayError("回放用例必须是 JSON 对象")

    case_id = str(data.get("case_id", "")).strip()
    if not case_id:
        raise ReplayError("缺少非空 case_id")

    raw_expected = str(data.get("expected_status", "")).strip()
    try:
        expected_status = TaskStatus(raw_expected)
    except ValueError as exc:
        raise ReplayError(f"非法的 expected_status: {raw_expected!r}") from exc

    def _strict_int(val: Any, label: str) -> int:
        if type(val) is not int:
            raise ReplayError(f"{label} 必须是整数（不接受布尔值）: {val!r}")
        return val

    step_interval_ms = _strict_int(data.get("step_interval_ms", 500), "step_interval_ms")
    if step_interval_ms < 0:
        raise ReplayError("step_interval_ms 不能为负数")

    frames: list[Frame] = []
    for idx, rf in enumerate(data.get("frames", []), start=1):
        if not isinstance(rf, Mapping):
            raise ReplayError(f"frames[{idx - 1}] 必须是对象")
        frame_id = _strict_int(rf.get("frame_id", idx), f"frames[{idx - 1}].frame_id")
        ts = _strict_int(rf.get("timestamp_ms", (idx - 1) * step_interval_ms), f"frames[{idx - 1}].timestamp_ms")
        width = _strict_int(rf.get("width", 1280), f"frames[{idx - 1}].width")
        height = _strict_int(rf.get("height", 720), f"frames[{idx - 1}].height")
        if width <= 0 or height <= 0:
            raise ReplayError(f"frames[{idx - 1}] 尺寸必须为正整数")
        fault_str = str(rf.get("fault", ""))
        if fault_str not in ("", "read_error", "disconnect"):
            raise ReplayError(f"frames[{idx - 1}].fault 非法: {fault_str!r}")
        frames.append(
            Frame(
                frame_id=frame_id,
                timestamp_ms=ts,
                state_tag=str(rf.get("state_tag", "")),
                width=width,
                height=height,
                ocr_texts=tuple(str(t) for t in rf.get("ocr_texts", ())),
                fixture_path=str(rf.get("fixture_path", "")),
                source=str(rf.get("source", "synthetic")),
                fault=fault_str,
            )
        )

    rules: list[DecisionRule] = []
    for idx, rr in enumerate(data.get("rules", [])):
        if not isinstance(rr, Mapping):
            raise ReplayError(f"rules[{idx}] 必须是对象")
        next_status = str(rr.get("next_status", ""))
        if next_status:
            try:
                TaskStatus(next_status)
            except ValueError as exc:
                raise ReplayError(f"rules[{idx}].next_status 非法: {next_status!r}") from exc
        max_times = _strict_int(rr.get("max_times", 1), f"rules[{idx}].max_times")
        if max_times < 0:
            raise ReplayError(f"rules[{idx}].max_times 不能为负数")
        rules.append(
            DecisionRule(
                when_state=str(rr["when_state"]),
                action_kind=str(rr.get("action_kind", "")),
                action_target=str(rr.get("action_target", "")),
                detail=str(rr.get("detail", "")),
                next_status=next_status,
                max_times=max_times,
                reason=str(rr.get("reason", "")),
            )
        )

    faults: list[ReplayFault] = []
    for idx, rf in enumerate(data.get("faults", [])):
        if not isinstance(rf, Mapping):
            raise ReplayError(f"faults[{idx}] 必须是对象")
        fkind = str(rf.get("kind", ""))
        if fkind not in ("cancel", "disconnect", "read_error"):
            raise ReplayError(f"faults[{idx}].kind 非法: {fkind!r}")
        at_step = _strict_int(rf.get("at_step"), f"faults[{idx}].at_step")
        if at_step <= 0:
            raise ReplayError(f"faults[{idx}].at_step 必须是正整数")
        faults.append(
            ReplayFault(
                kind=fkind,
                at_step=at_step,
                reason=str(rf.get("reason", "")),
            )
        )

    max_steps = _strict_int(data.get("max_steps", 16), "max_steps")
    stall_limit = _strict_int(data.get("stall_limit", 3), "stall_limit")
    if max_steps <= 0:
        raise ReplayError("max_steps 必须是正整数")
    if stall_limit < 0:
        raise ReplayError("stall_limit 不能为负数")
    allow_writes = data.get("allow_writes", True)
    if type(allow_writes) is not bool:
        raise ReplayError("allow_writes 必须是布尔值")
    assert_exact_actions = data.get("assert_exact_actions", True)
    if type(assert_exact_actions) is not bool:
        raise ReplayError("assert_exact_actions 必须是布尔值")

    return ReplayCase(
        case_id=case_id,
        description=str(data.get("description", "")),
        source=str(data.get("source", "synthetic")),
        expected_status=expected_status,
        frames=tuple(frames),
        rules=tuple(rules),
        faults=tuple(faults),
        allowed_actions=tuple(str(a) for a in data.get("allowed_actions", ())),
        expected_actions=tuple(str(a) for a in data.get("expected_actions", ())),
        forbidden_actions=tuple(str(a) for a in data.get("forbidden_actions", ())),
        max_steps=max_steps,
        allow_writes=allow_writes,
        step_interval_ms=step_interval_ms,
        assert_exact_actions=assert_exact_actions,
        stall_limit=stall_limit,
    )


def run_replay_case(
    case: ReplayCase | Path | Mapping[str, Any],
    *,
    base_dir: Path | None = None,
) -> ReplayResult:
    if not isinstance(case, ReplayCase):
        if isinstance(case, Path) and base_dir is None:
            base_dir = case.parent
        case = load_case(case)

    clock = FakeClock(now_ms=0)
    device = ReplayDevice(case.frames, clock, base_dir=base_dir, allow_writes=case.allow_writes)
    faults_by_step: dict[int, list[ReplayFault]] = {}
    for fault in case.faults:
        faults_by_step.setdefault(fault.at_step, []).append(fault)

    rules_by_state = {rule.when_state: rule for rule in case.rules}
    rule_hits: dict[str, int] = {}
    events: list[dict[str, Any]] = []
    status = TaskStatus.UNKNOWN
    reason = "not_started"
    prev_state: str | None = None
    stall_count = 0

    def emit_event(ev_type: str, **payload: Any) -> None:
        events.append({"seq": len(events) + 1, "t_ms": clock.now_ms, "type": ev_type, **payload})

    for step in range(1, case.max_steps + 1):
        # Process faults injected before this step executes
        injected = faults_by_step.get(step, [])
        halted = False
        for fault in injected:
            if fault.kind == "cancel":
                device.cancel(fault.reason or "injected_cancel")
                status = TaskStatus.STOPPED
                reason = fault.reason or "cancelled_midway"
                emit_event("fault", step=step, kind="cancel", reason=reason)
                halted = True
                break
            if fault.kind == "disconnect":
                status = TaskStatus.OFFLINE
                reason = fault.reason or "device_offline"
                emit_event("fault", step=step, kind="disconnect", reason=reason)
                halted = True
                break
            if fault.kind == "read_error":
                status = TaskStatus.RECOGNITION
                reason = fault.reason or "frame_read_error"
                emit_event("fault", step=step, kind="read_error", reason=reason)
                halted = True
                break
        if halted:
            break

        try:
            frame = device.capture()
        except MissingFixtureError as exc:
            status = TaskStatus.BLOCKED
            reason = f"missing_fixture:{exc}"
            emit_event("error", step=step, kind="missing_fixture", detail=str(exc))
            break
        except FrameReadError as exc:
            status = TaskStatus.RECOGNITION
            reason = "frame_read_error"
            emit_event("error", step=step, kind="frame_read_error", detail=str(exc))
            break
        except DeviceOfflineError as exc:
            status = TaskStatus.OFFLINE
            reason = "device_offline"
            emit_event("error", step=step, kind="device_offline", detail=str(exc))
            break
        except FramesExhaustedError as exc:
            status = TaskStatus.RECOGNITION
            reason = "frames_exhausted"
            emit_event("error", step=step, kind="frames_exhausted", detail=str(exc))
            break

        if frame.state_tag == prev_state:
            stall_count += 1
        else:
            prev_state = frame.state_tag
            stall_count = 0

        emit_event(
            "observe",
            step=step,
            frame_id=frame.frame_id,
            state=frame.state_tag,
            stall_count=stall_count,
        )

        rule = rules_by_state.get(frame.state_tag)
        if rule is None:
            status = TaskStatus.RECOGNITION
            reason = f"unrecognized_state:{frame.state_tag}"
            emit_event("decision", step=step, frame_id=frame.frame_id, action="none", reason=reason)
            break

        if rule.next_status:
            status = TaskStatus(rule.next_status)
            reason = rule.reason or f"reached_{frame.state_tag}"
            emit_event("done", step=step, frame_id=frame.frame_id, status=status.value, reason=reason)
            break

        if rule.action_kind:
            used = rule_hits.get(rule.when_state, 0)
            if used < rule.max_times:
                try:
                    act = device.emit_action(
                        frame.frame_id,
                        rule.action_kind,
                        rule.action_target,
                        rule.detail,
                    )
                except WriteForbiddenError as exc:
                    status = TaskStatus.BLOCKED
                    reason = f"write_forbidden:{exc}"
                    emit_event("error", step=step, kind="write_forbidden", detail=str(exc))
                    break
                rule_hits[rule.when_state] = used + 1
                emit_event(
                    "action",
                    step=step,
                    frame_id=frame.frame_id,
                    signature=act.signature(),
                    reason=rule.reason or "rule_matched",
                )
            else:
                emit_event(
                    "wait",
                    step=step,
                    frame_id=frame.frame_id,
                    reason="action_limit_reached_no_retry",
                )
                if stall_count >= case.stall_limit:
                    status = TaskStatus.RECOGNITION
                    reason = "stalled_no_progress"
                    emit_event("timeout", step=step, frame_id=frame.frame_id, reason=reason)
                    break
        else:
            if stall_count >= case.stall_limit:
                status = TaskStatus.RECOGNITION
                reason = "stalled_no_progress"
                emit_event("timeout", step=step, frame_id=frame.frame_id, reason=reason)
                break

        clock.advance_ms(case.step_interval_ms)
    else:
        status = TaskStatus.RECOGNITION
        reason = "max_steps_reached"
        emit_event("timeout", reason=reason)

    actual_sigs = tuple(a.signature() for a in device.actions)
    allowed_set = set(case.allowed_actions) | set(case.expected_actions)
    unexpected = tuple(sig for sig in actual_sigs if sig not in allowed_set)
    forbidden_hits = tuple(sig for sig in actual_sigs if sig in set(case.forbidden_actions))

    failures: list[str] = []
    if status != case.expected_status:
        failures.append(f"status mismatch: actual={status.value}, expected={case.expected_status.value}")
    if forbidden_hits:
        failures.append(f"forbidden actions emitted: {list(forbidden_hits)}")
    if unexpected:
        failures.append(f"unexpected actions emitted: {list(unexpected)}")
    if case.assert_exact_actions and actual_sigs != case.expected_actions:
        failures.append(f"action sequence mismatch: actual={list(actual_sigs)}, expected={list(case.expected_actions)}")

    return ReplayResult(
        case_id=case.case_id,
        ok=(len(failures) == 0),
        status=status,
        expected_status=case.expected_status,
        reason=reason,
        elapsed_ms=clock.now_ms,
        actions=tuple(device.actions),
        events=tuple(events),
        failures=tuple(failures),
        unexpected_actions=unexpected,
        forbidden_hits=forbidden_hits,
    )
