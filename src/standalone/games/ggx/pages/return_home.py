"""Return-home state machine and built-in HOME-01..HOME-05 replay scenarios (H05)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence

from ....adapters.vision.types import Box, TemplateMatch, TextMatch
from ....contracts import TaskStatus
from ....engine.steps import CancelToken, FakeMonotonicClock, MonotonicClock, StepConfig, StepDecision, StepExecutor
from .home import DEFAULT_GAME_PACKAGE, FrameObservation, PageClassification, classify_frame


@dataclass
class ReturnHomeResult:
    case_id: str
    ok: bool
    status: TaskStatus
    reason: str
    writes: tuple[tuple[int, int, int], ...]  # (frame_id, x, y)
    last_frame_id: int | None
    elapsed_ms: int
    decisions: tuple[dict[str, Any], ...]
    failures: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "ok": self.ok,
            "status": self.status.value,
            "reason": self.reason,
            "writes": [{"frame_id": f, "x": x, "y": y} for f, x, y in self.writes],
            "write_count": len(self.writes),
            "last_frame_id": self.last_frame_id,
            "elapsed_ms": self.elapsed_ms,
            "decisions": list(self.decisions),
            "failures": list(self.failures),
        }


def run_return_home(
    *,
    case_id: str,
    observe_fn: Callable[[], FrameObservation],
    recheck_fn: Callable[[], FrameObservation] | None = None,
    dispatch_cb: Callable[[FrameObservation, tuple[int, int]], tuple[bool, str]] | None = None,
    expected_serial: str,
    expected_package: str = DEFAULT_GAME_PACKAGE,
    clock: MonotonicClock | None = None,
    cancel_token: CancelToken | None = None,
    config: StepConfig = StepConfig(deadline_ms=10_000, poll_interval_ms=500, confirm_frames=2, max_actions=1, max_stalled_polls=25),
) -> dict[str, Any]:
    """Execute the H05 return-home flow with fresh-frame re-check before the single allowed tap."""
    writes: list[tuple[int, int, int]] = []
    decision_log: list[dict[str, Any]] = []
    token = CancelToken() if cancel_token is None else cancel_token
    clk = FakeMonotonicClock() if clock is None else clock
    last_cls: dict[str, PageClassification | None] = {"value": None}
    deadline = clk.now_ms() + config.deadline_ms

    def _decide(obs: FrameObservation, actions_sent: int) -> StepDecision:
        if obs.device_serial != expected_serial:
            cls = PageClassification(obs.frame_id, "blocker:device_changed", reason=f"serial={obs.device_serial}", evidence=(f"expected={expected_serial}",))
            decision_log.append(cls.to_dict())
            last_cls["value"] = cls
            return StepDecision("BLOCKED", f"device_changed:{obs.device_serial}")

        cls = classify_frame(obs, expected_package=expected_package)
        decision_log.append(cls.to_dict())
        last_cls["value"] = cls

        if cls.page == "home":
            return StepDecision("DONE", cls.reason)

        if cls.page == "level_list_ready":
            if actions_sent == 0 and cls.target_xy is not None:
                return StepDecision("ACT", cls.reason, action=cls.target_xy, state_key=cls.page)
            return StepDecision("WAIT", "awaiting_home_after_tap", state_key=cls.page)

        if cls.page in ("home_conflict", "level_list_missing_template"):
            return StepDecision("BLOCKED", cls.reason)

        if cls.page.startswith("blocker:"):
            # During post-tap wait, allow transient loading/blank frames to keep polling until timeout
            if actions_sent > 0 and cls.page in ("blocker:loading", "blocker:blank"):
                return StepDecision("WAIT", cls.reason, state_key=cls.page)
            return StepDecision("BLOCKED", f"{cls.page}:{cls.reason}")

        if actions_sent > 0:
            return StepDecision("WAIT", cls.reason, state_key=cls.page)
        return StepDecision("BLOCKED", f"unrecognized:{cls.reason}")

    def _act(obs: FrameObservation, target_xy: tuple[int, int]) -> tuple[bool, str]:
        if token.is_cancelled:
            return False, "cancelled_before_recheck"
        # Fresh-frame re-check right before committing the tap
        recheck_obs = observe_fn() if recheck_fn is None else recheck_fn()
        if clk.now_ms() >= deadline:
            return False, "recheck_deadline_exceeded"
        if recheck_obs.frame_id <= obs.frame_id:
            return False, "recheck_frame_not_fresh"
        if recheck_obs.device_serial != expected_serial:
            return False, f"recheck_device_changed:{recheck_obs.device_serial}"
        if recheck_obs.foreground_package != expected_package:
            return False, f"recheck_wrong_foreground:{recheck_obs.foreground_package}"
        re_cls = classify_frame(recheck_obs, expected_package=expected_package)
        decision_log.append({**re_cls.to_dict(), "phase": "pre_tap_recheck"})
        if re_cls.page != "level_list_ready" or re_cls.target_xy is None:
            return False, f"recheck_failed:{re_cls.page}:{re_cls.reason}"
        if token.is_cancelled:
            return False, "cancelled_after_recheck"
        tx, ty = re_cls.target_xy
        if dispatch_cb is not None:
            ok, detail = dispatch_cb(recheck_obs, (tx, ty))
            if not ok:
                return False, detail
            writes.append((recheck_obs.frame_id, tx, ty))
            return True, detail
        writes.append((recheck_obs.frame_id, tx, ty))
        return True, f"tapped_nav_home@{tx},{ty}"

    outcome = StepExecutor().run(
        observe_fn=observe_fn,
        frame_id_fn=lambda o: o.frame_id,
        decide_fn=_decide,
        act_fn=_act,
        config=config,
        clock=clk,
        cancel_token=token,
    )
    return {
        "case_id": case_id,
        "status": outcome.status.value,
        "reason": outcome.reason,
        "writes": len(writes),
        "write_log": [{"frame_id": f, "x": x, "y": y} for f, x, y in writes],
        "last_frame_id": outcome.last_frame_id,
        "elapsed_ms": outcome.elapsed_ms,
        "decisions": decision_log,
    }


def _home_frame(frame_id: int, serial: str = "DEV-A") -> FrameObservation:
    texts = (
        TextMatch("总战力 123456", Box(180, 56, 200, 32), 0.99),
        TextMatch("任务", Box(1180, 180, 60, 28), 0.99),
        TextMatch("礼物", Box(1180, 240, 60, 28), 0.99),
        TextMatch("好友", Box(1180, 300, 60, 28), 0.99),
        TextMatch("首页", Box(430, 660, 60, 28), 0.99),
        TextMatch("社团", Box(540, 660, 60, 28), 0.99),
        TextMatch("剧情", Box(650, 660, 60, 28), 0.99),
        TextMatch("关卡", Box(760, 660, 60, 28), 0.99),
    )
    return FrameObservation(frame_id=frame_id, device_serial=serial, foreground_package=DEFAULT_GAME_PACKAGE, texts=texts)


def _level_list_frame(
    frame_id: int,
    *,
    serial: str = "DEV-A",
    fg: str = DEFAULT_GAME_PACKAGE,
    nav_score: float = 0.92,
    template_available: bool = True,
    with_nav_match: bool = True,
) -> FrameObservation:
    nav = TemplateMatch(Box(1060, 20, 48, 44), nav_score) if with_nav_match else None
    return FrameObservation(
        frame_id=frame_id,
        device_serial=serial,
        foreground_package=fg,
        texts=(TextMatch("主线关卡", Box(820, 280, 140, 36), 0.99),),
        nav_home_match=nav,
        nav_home_template_available=template_available,
    )


def _seq_observer(frames: Sequence[FrameObservation]) -> Callable[[], FrameObservation]:
    idx = {"i": 0}

    def _next() -> FrameObservation:
        pos = min(idx["i"], len(frames) - 1)
        idx["i"] += 1
        return frames[pos]

    return _next


def run_builtin_home_case(case_id: str) -> dict[str, Any]:
    """Run one of HOME-01..HOME-05 with exact H05 assertions."""
    cid = case_id.upper()
    failures: list[str] = []

    if cid == "HOME-01":
        # Includes a duplicate frame_id=1 to prove duplicate frames do not count twice
        obs = _seq_observer([_home_frame(1), _home_frame(1), _home_frame(2)])
        res = run_return_home(case_id=cid, observe_fn=obs, expected_serial="DEV-A")
        if res["status"] != TaskStatus.SUCCESS.value:
            failures.append(f"expected SUCCESS got {res['status']}")
        if res["writes"] != 0:
            failures.append(f"expected 0 writes got {res['writes']}")
        res["ok"] = len(failures) == 0
        res["failures"] = failures
        return res

    if cid == "HOME-02":
        obs = _seq_observer([_level_list_frame(1), _home_frame(3), _home_frame(4)])
        recheck = _seq_observer([_level_list_frame(2)])
        res = run_return_home(case_id=cid, observe_fn=obs, recheck_fn=recheck, expected_serial="DEV-A")
        if res["status"] != TaskStatus.SUCCESS.value:
            failures.append(f"expected SUCCESS got {res['status']}")
        if res["writes"] != 1:
            failures.append(f"expected 1 write got {res['writes']}")
        if res["write_log"] and (res["write_log"][0]["x"], res["write_log"][0]["y"]) != (1084, 42):
            failures.append(f"unexpected tap center {res['write_log'][0]}")
        res["ok"] = len(failures) == 0
        res["failures"] = failures
        return res

    if cid == "HOME-03":
        # Representative distractor: top-left detail title must be rejected with 0 writes
        distractor = FrameObservation(
            frame_id=1,
            device_serial="DEV-A",
            foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(TextMatch("主线关卡", Box(40, 20, 140, 32), 0.99),),
            nav_home_match=TemplateMatch(Box(1060, 20, 48, 44), 0.95),
        )
        res = run_return_home(case_id=cid, observe_fn=_seq_observer([distractor]), expected_serial="DEV-A")
        if res["writes"] != 0:
            failures.append(f"expected 0 writes got {res['writes']}")
        if res["status"] != TaskStatus.BLOCKED.value:
            failures.append(f"expected BLOCKED got {res['status']}")
        res["ok"] = len(failures) == 0
        res["failures"] = failures
        return res

    if cid == "HOME-04":
        # First hit valid, recheck loses foreground -> 0 writes, blocked
        res = run_return_home(
            case_id=cid,
            observe_fn=_seq_observer([_level_list_frame(1)]),
            recheck_fn=_seq_observer([_level_list_frame(2, fg="com.android.launcher")]),
            expected_serial="DEV-A",
        )
        if res["writes"] != 0:
            failures.append(f"expected 0 writes got {res['writes']}")
        if res["status"] != TaskStatus.BLOCKED.value:
            failures.append(f"expected BLOCKED got {res['status']}")
        res["ok"] = len(failures) == 0
        res["failures"] = failures
        return res

    if cid == "HOME-05":
        # Submit once, then frame never changes for full 10s -> exactly 1 write, no retry
        frames = [_level_list_frame(i) for i in range(1, 30)]
        res = run_return_home(
            case_id=cid,
            observe_fn=_seq_observer(frames),
            recheck_fn=_seq_observer([_level_list_frame(100)]),
            expected_serial="DEV-A",
        )
        if res["writes"] != 1:
            failures.append(f"expected 1 write got {res['writes']}")
        if res["status"] != TaskStatus.RECOGNITION.value:
            failures.append(f"expected RECOGNITION got {res['status']}")
        if res["reason"] != "postcondition_timeout_no_retry":
            failures.append(f"expected postcondition_timeout_no_retry got {res['reason']}")
        res["ok"] = len(failures) == 0
        res["failures"] = failures
        return res

    raise ValueError(f"未知内置回放用例: {case_id}")
