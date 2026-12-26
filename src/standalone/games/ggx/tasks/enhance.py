"""T07 Character enhancement task (level-link page only, one-key once, ledger verified)."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ..shared.rules import EnhanceObservation, decide_enhance_post_upgrade, decide_enhance_pre_upgrade
from ..shared.task_base import PendingOperationError, TaskContext, TaskFrame, TaskRunResult


def run_enhance(ctx: TaskContext, frames: Sequence[TaskFrame]) -> TaskRunResult:
    op_id = f"{ctx.period_key}:enhance:level_link"
    submitted = False
    confirmed = False
    level_before: int | None = None

    for frame in frames:
        if ctx.cancelled():
            if submitted and not confirmed:
                ctx.mark_unknown(op_id, reason="cancelled_after_enhance_submit")
                return TaskRunResult("enhance", TaskStatus.UNKNOWN, "cancelled_after_enhance_submit", tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
            return TaskRunResult("enhance", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "offline":
            if submitted and not confirmed:
                ctx.mark_unknown(op_id, reason="offline_after_enhance_submit")
                return TaskRunResult("enhance", TaskStatus.UNKNOWN, "offline_after_enhance_submit", tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
            return TaskRunResult("enhance", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        if frame.page_tag != "level_link":
            # Never click enhance outside level-link page; never blindly spam back into profile
            if confirmed and frame.page_tag == "home":
                return TaskRunResult("enhance", TaskStatus.SUCCESS, "enhance_verified_and_returned", tuple(ctx.actions), ctx.writes, business_confirmed=True, cleanup_ok=True)
            continue

        cur_lv = frame.extra.get("level")
        obs = EnhanceObservation(
            on_level_link=True,
            level=cur_lv if type(cur_lv) is int else None,
            button_enabled=bool(frame.extra.get("button_enabled", False)),
            missing_materials=bool(frame.extra.get("missing_materials", False)),
            diamond_cost=int(frame.extra.get("diamond_cost", 0) or 0),
            popup_blocking=bool(frame.extra.get("popup_blocking", False)),
            frame_usable=not frame.is_blank,
        )
        if not submitted:
            dec = decide_enhance_pre_upgrade(obs)
            if dec.action == "skip_unavailable":
                return TaskRunResult("enhance", TaskStatus.SKIPPED, dec.reason, tuple(ctx.actions), ctx.writes)
            if dec.action == "recognition_error":
                return TaskRunResult("enhance", TaskStatus.RECOGNITION, dec.reason, tuple(ctx.actions), ctx.writes)
            if dec.action == "block_unsafe":
                return TaskRunResult("enhance", TaskStatus.BLOCKED, dec.reason, tuple(ctx.actions), ctx.writes)
            try:
                st = ctx.begin_spend(operation_id=op_id, task_kind="enhance", target="level_link", expected_cost=0, pre_evidence=f"lv={cur_lv}")
            except PendingOperationError as exc:
                return TaskRunResult("enhance", TaskStatus.UNKNOWN, str(exc), tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
            if st == "ALREADY_CONFIRMED":
                return TaskRunResult("enhance", TaskStatus.SKIPPED, "enhance_already_confirmed", tuple(ctx.actions), ctx.writes, business_confirmed=True)
            level_before = cur_lv
            ctx.emit("tap:enhance_onekey")
            submitted = True
            continue

        # A toast may come from another activity. Only the requested one-level delta counts.
        if level_before is not None:
            dec_post = decide_enhance_post_upgrade(obs, level_before=level_before)
            if dec_post.should_confirm_op:
                ctx.confirm_spend(op_id, actual_cost=0, ops_count=1, items_count=1, post_evidence=f"lv={level_before}->{cur_lv}")
                confirmed = True
                return TaskRunResult(
                    "enhance",
                    TaskStatus.SUCCESS,
                    dec_post.reason,
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    cleanup_ok=bool(frame.extra.get("cleanup_ok", True)),
                    details={"level_before": level_before, "level_after": cur_lv},
                )

    if submitted and not confirmed:
        ctx.mark_unknown(op_id, reason="enhance_frame_dropped_unknown")
        return TaskRunResult("enhance", TaskStatus.UNKNOWN, "enhance_frame_dropped_unknown", tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
    return TaskRunResult("enhance", TaskStatus.RECOGNITION, "level_link_not_reached", tuple(ctx.actions), ctx.writes)
