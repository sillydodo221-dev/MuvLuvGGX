"""T03 Ranking reward claim task (supports template and OCR-only entry paths)."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ..shared.rules import (
    RankObservation,
    decide_rank_entry,
    decide_rank_home_cleanup,
    decide_rank_post_claim,
    decide_rank_pre_claim,
)
from ..shared.task_base import PendingOperationError, TaskContext, TaskFrame, TaskRunResult


def run_rank(ctx: TaskContext, frames: Sequence[TaskFrame], *, allow_template: bool = True) -> TaskRunResult:
    entered_rank = False
    claimed_pending = False
    business_confirmed = False
    op_id = ctx.scoped_operation_id("rank", "batch_claim")
    cleanup_ok = False
    home_confirm_frames: set[int] = set()
    seen_frame_ids: set[int] = set()

    for frame in frames:
        if ctx.cancelled():
            if claimed_pending and not business_confirmed:
                ctx.mark_unknown(op_id, reason="cancelled_after_submit")
                return TaskRunResult("rank", TaskStatus.UNKNOWN, "cancelled_after_submit", tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
            return TaskRunResult("rank", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "offline":
            if claimed_pending and not business_confirmed:
                ctx.mark_unknown(op_id, reason="offline_after_claim_submit")
                return TaskRunResult("rank", TaskStatus.UNKNOWN, "offline_after_claim_submit", tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
            return TaskRunResult("rank", TaskStatus.OFFLINE, "offline_before_claim", tuple(ctx.actions), ctx.writes)

        # Reject duplicate frame_id loops (K5)
        if frame.frame_id in seen_frame_ids:
            continue
        seen_frame_ids.add(frame.frame_id)

        # Reject top-left detail page sharing title '主线关卡' or blocker menu/caution
        is_blocker = (
            frame.page_tag in ("quest_detail", "menu", "caution")
            or bool(frame.extra.get("title_in_top_left"))
            or frame.has_any("各项设置", "返回标题界面")
        )
        if is_blocker:
            continue

        if frame.page_tag == "level_list" and not entered_rank:
            dec = decide_rank_entry(
                RankObservation(
                    page_tag=frame.page_tag,
                    has_rank_entry_tpl=("level_rank.png" in frame.templates),
                    has_rank_entry_ocr=frame.has_any("排行榜", "RANKING"),
                    allow_template=allow_template,
                    frame_usable=not frame.is_blank,
                )
            )
            if dec.action == "enter_tpl":
                ctx.emit("tap:rank_entry_tpl")
                entered_rank = True
            elif dec.action == "enter_ocr":
                ctx.emit("tap:rank_entry_ocr")
                entered_rank = True
            continue

        if frame.page_tag == "rank_page":
            btn_vis = frame.has_any("批量领取")
            obs = RankObservation(
                page_tag=frame.page_tag,
                batch_btn_visible=btn_vis,
                batch_btn_active=btn_vis and not bool(frame.extra.get("already_claimed")),
                already_claimed=bool(frame.extra.get("already_claimed")),
                reward_visible=bool(frame.extra.get("reward_visible")),
                frame_usable=not frame.is_blank,
            )
            if not claimed_pending:
                dec = decide_rank_pre_claim(obs)
                if dec.action == "skip_already_claimed":
                    return TaskRunResult(
                        "rank",
                        TaskStatus.SKIPPED,
                        dec.reason,
                        tuple(ctx.actions),
                        ctx.writes,
                        business_confirmed=True,
                        cleanup_ok=bool(frame.extra.get("cleanup_ok", True)),
                    )
                if dec.action == "claim" and dec.needs_ledger_begin:
                    try:
                        st = ctx.begin_spend(
                            operation_id=op_id,
                            task_kind="rank",
                            target="batch_claim",
                            expected_cost=0,
                            pre_evidence="batch_btn_visible",
                        )
                    except PendingOperationError as exc:
                        return TaskRunResult("rank", TaskStatus.UNKNOWN, str(exc), tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
                    if st == "ALREADY_CONFIRMED":
                        return TaskRunResult("rank", TaskStatus.SKIPPED, "ledger_already_confirmed", tuple(ctx.actions), ctx.writes, business_confirmed=True)
                    ctx.emit("tap:rank_batch_claim")
                    claimed_pending = True
                    continue
            else:
                dec_post = decide_rank_post_claim(obs)
                if dec_post.should_confirm_op:
                    ctx.confirm_spend(op_id, actual_cost=0, ops_count=1, items_count=1, post_evidence="rank_reward_verified")
                    business_confirmed = True
                    continue

        if frame.page_tag == "reward" and claimed_pending:
            dec_pop = decide_rank_post_claim(
                RankObservation(page_tag=frame.page_tag, reward_visible=True, frame_usable=not frame.is_blank)
            )
            if dec_pop.should_confirm_op:
                ctx.confirm_spend(op_id, actual_cost=0, ops_count=1, items_count=1, post_evidence="rank_reward_popup")
                business_confirmed = True
                ctx.emit("tap:dismiss_reward")
            continue

        if frame.page_tag == "home" and business_confirmed:
            home_confirm_frames.add(frame.frame_id)
            dec_home = decide_rank_home_cleanup(
                RankObservation(page_tag=frame.page_tag, is_home=True, home_confirm_count=len(home_confirm_frames))
            )
            if dec_home.action == "confirm_home":
                cleanup_ok = True
                return TaskRunResult(
                    "rank",
                    TaskStatus.SUCCESS,
                    dec_home.reason,
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    cleanup_ok=cleanup_ok,
                    details={"home_confirm_frames": len(home_confirm_frames)},
                )
            continue

    if claimed_pending and not business_confirmed:
        ctx.mark_unknown(op_id, reason="rank_claim_unverified")
        return TaskRunResult("rank", TaskStatus.UNKNOWN, "rank_claim_unverified", tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
    if business_confirmed and not cleanup_ok:
        # K4: claim confirmed, cleanup incomplete -> MUST pause queue (RECOVERY), NOT SUCCESS
        return TaskRunResult(
            "rank",
            TaskStatus.RECOVERY,
            "rank_claimed_cleanup_incomplete",
            tuple(ctx.actions),
            ctx.writes,
            business_confirmed=True,
            cleanup_ok=False,
        )
    return TaskRunResult("rank", TaskStatus.RECOGNITION, "rank_entry_not_found", tuple(ctx.actions), ctx.writes)
