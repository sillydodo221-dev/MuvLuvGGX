"""T06 Extracurricular activity task (claim first, then dispatch, verify independently)."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ..shared.task_base import TaskContext, TaskFrame, TaskRunResult

# Real-device finding: the live '课外一键活动' confirmation dialog uses an English pink 'OK' button.
ACTIVITY_CONFIRM_BUTTONS: tuple[str, ...] = ("OK", "确定", "确认", "派遣")


def run_activity(ctx: TaskContext, frames: Sequence[TaskFrame]) -> TaskRunResult:
    claimed = False
    dispatched = False
    claim_done = False
    dispatch_done = False

    for frame in frames:
        if ctx.cancelled():
            return TaskRunResult("activity", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)
        if frame.page_tag == "offline":
            if (claimed and not claim_done) or (dispatched and not dispatch_done):
                return TaskRunResult("activity", TaskStatus.UNKNOWN, "offline_during_activity", tuple(ctx.actions), ctx.writes)
            return TaskRunResult("activity", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "activity_panel":
            if not claimed and frame.extra.get("claimable"):
                ctx.emit("tap:activity_batch_claim")
                claimed = True
                claim_done = True
                continue
            if not dispatched:
                rem = frame.extra.get("dispatch_remaining", 0)
                if rem > 0 and frame.extra.get("dispatch_enabled", False):
                    ctx.emit("tap:activity_batch_run")
                    dispatched = True
                    continue
                if claim_done:
                    return TaskRunResult("activity", TaskStatus.SUCCESS, "activity_claimed_no_dispatch", tuple(ctx.actions), ctx.writes, business_confirmed=True)
                return TaskRunResult("activity", TaskStatus.SKIPPED, "activity_no_remaining", tuple(ctx.actions), ctx.writes)
            if dispatched and frame.extra.get("dispatch_confirmed"):
                dispatch_done = True
                return TaskRunResult(
                    "activity",
                    TaskStatus.SUCCESS,
                    "activity_done",
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    details={"claimed": claim_done, "dispatched": dispatch_done},
                )

        if frame.page_tag == "activity_confirm":
            if not frame.extra.get("is_activity_confirm", True):
                return TaskRunResult("activity", TaskStatus.BLOCKED, "unexpected_confirm_dialog", tuple(ctx.actions), ctx.writes)
            confirm_label = str(frame.extra.get("confirm_label", "")).strip()
            if confirm_label and confirm_label not in ACTIVITY_CONFIRM_BUTTONS:
                return TaskRunResult("activity", TaskStatus.BLOCKED, f"unexpected_confirm_label:{confirm_label}", tuple(ctx.actions), ctx.writes)
            ctx.emit("tap:activity_confirm_run")
            dispatch_done = True
            return TaskRunResult(
                "activity",
                TaskStatus.SUCCESS,
                "activity_dispatched",
                tuple(ctx.actions),
                ctx.writes,
                business_confirmed=True,
                details={"claimed": claim_done, "dispatched": dispatch_done},
            )

    if claim_done or dispatch_done:
        return TaskRunResult("activity", TaskStatus.SUCCESS, "activity_partial_confirmed", tuple(ctx.actions), ctx.writes, business_confirmed=True)
    return TaskRunResult("activity", TaskStatus.RECOGNITION, "activity_panel_missing", tuple(ctx.actions), ctx.writes)
