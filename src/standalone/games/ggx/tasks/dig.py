"""T04 Normal mining claim & T05 rapid diamond mining claim with strict budget ledger."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ..shared.task_base import PendingOperationError, TaskContext, TaskFrame, TaskRunResult


def run_dig(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    rapid: bool = False,
    times: int = 3,
    max_diamonds: int = 0,
) -> TaskRunResult:
    if times not in (1, 2, 3) or max_diamonds < 0:
        return TaskRunResult("dig", TaskStatus.BLOCKED, "invalid_dig_params", tuple(ctx.actions), ctx.writes)

    normal_op = f"{ctx.period_key}:dig:normal"
    normal_done = False
    normal_checked = False
    normal_pending = False
    rapid_spent = 0
    rapid_done_count = 0
    rapid_pending_op = ""
    quote: tuple[int, int, int] | None = None
    confirm_frame = -1
    panel_opened = False

    for frame in frames:
        if ctx.cancelled():
            if rapid_pending_op:
                ctx.mark_unknown(rapid_pending_op, reason="cancelled_after_rapid_submit")
                return TaskRunResult("dig", TaskStatus.UNKNOWN, "cancelled_after_rapid_submit", tuple(ctx.actions), ctx.writes, pending_operation_id=rapid_pending_op)
            return TaskRunResult("dig", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "offline":
            if rapid_pending_op:
                ctx.mark_unknown(rapid_pending_op, reason="offline_after_rapid_submit")
                return TaskRunResult("dig", TaskStatus.UNKNOWN, "offline_after_rapid_submit", tuple(ctx.actions), ctx.writes, pending_operation_id=rapid_pending_op)
            if normal_pending and not normal_done:
                ctx.mark_unknown(normal_op, reason="offline_after_normal_submit")
                return TaskRunResult("dig", TaskStatus.UNKNOWN, "offline_after_normal_submit", tuple(ctx.actions), ctx.writes, pending_operation_id=normal_op)
            return TaskRunResult("dig", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "home" and not panel_opened:
            if "home_dig_cart.png" in frame.templates or frame.has_any("分钟", "小时"):
                ctx.emit("tap:dig_cart", frame_id=frame.frame_id)
                panel_opened = True
            continue

        if frame.page_tag == "dig_rapid_confirm" and quote and not rapid_pending_op:
            remaining, cost, opened_at = quote
            price = frame.extra.get("diamond_cost")
            if (frame.frame_id <= opened_at or type(price) is not int or price != cost
                    or frame.extra.get("remaining", remaining) != remaining
                    or frame.extra.get("popup_blocking") or frame.extra.get("purchase_required")):
                return TaskRunResult("dig", TaskStatus.BLOCKED, "rapid_quote_changed", tuple(ctx.actions), ctx.writes, action_frames=tuple(ctx.action_frames))
            op_id = f"{ctx.period_key}:dig:rapid:{rapid_done_count + 1}"
            try:
                st = ctx.begin_spend(operation_id=op_id, task_kind="dig", target=f"rapid:{rapid_done_count + 1}",
                                     expected_cost=cost, pre_evidence=f"rem={remaining},cost={cost}")
            except PendingOperationError as exc:
                return TaskRunResult("dig", TaskStatus.UNKNOWN, str(exc), tuple(ctx.actions), ctx.writes, pending_operation_id=op_id, action_frames=tuple(ctx.action_frames))
            if st == "ALREADY_CONFIRMED":
                return TaskRunResult("dig", TaskStatus.SKIPPED, "rapid_already_confirmed", tuple(ctx.actions), ctx.writes, action_frames=tuple(ctx.action_frames))
            rapid_pending_op = op_id
            confirm_frame = frame.frame_id
            ctx.emit("tap:dig_speed_confirm", frame_id=frame.frame_id)
            continue

        if frame.page_tag == "dig_panel":
            if quote and not rapid_pending_op:
                continue  # the original panel can persist until the confirmation dialog opens
            # 1) Normal claim (T04 / T08: distinguish True, False, and missing None!)
            if not normal_checked and not normal_done and not normal_pending:
                nc = frame.extra.get("normal_claimable")
                if nc is None:
                    return TaskRunResult(
                        "dig",
                        TaskStatus.RECOGNITION,
                        "dig_normal_field_missing",
                        tuple(ctx.actions),
                        ctx.writes,
                        business_confirmed=False,
                        cleanup_ok=False,
                        details={"normal_done": False, "rapid_done": rapid_done_count, "rapid_spent": rapid_spent},
                        action_frames=tuple(ctx.action_frames),
                    )
                if nc is True:
                    try:
                        st = ctx.begin_spend(operation_id=normal_op, task_kind="dig", target="normal", expected_cost=0, pre_evidence="normal_ready")
                    except PendingOperationError as exc:
                        return TaskRunResult("dig", TaskStatus.UNKNOWN, str(exc), tuple(ctx.actions), ctx.writes, pending_operation_id=normal_op, action_frames=tuple(ctx.action_frames))
                    if st == "ALREADY_CONFIRMED":
                        normal_done = True
                        normal_checked = True
                    else:
                        ctx.emit("tap:dig_normal_claim", frame_id=frame.frame_id)
                        normal_pending = True
                        continue
                else:
                    # Explicitly normal_claimable is False -> nothing to claim
                    normal_checked = True
                    if not rapid:
                        close_ok = bool(frame.extra.get("close_ok", True))
                        if close_ok:
                            ctx.emit("tap:dig_close_panel", frame_id=frame.frame_id)
                        return TaskRunResult(
                            "dig",
                            TaskStatus.SKIPPED,
                            "dig_normal_already_claimed",
                            tuple(ctx.actions),
                            ctx.writes,
                            business_confirmed=False,
                            cleanup_ok=close_ok,
                            details={"normal_done": False, "rapid_done": 0, "rapid_spent": 0},
                            action_frames=tuple(ctx.action_frames),
                        )
            elif normal_pending and not normal_done:
                if frame.extra.get("normal_claimable") is not False:
                    continue
                ctx.confirm_spend(normal_op, actual_cost=0, ops_count=1, items_count=1, post_evidence="normal_verified")
                normal_done = True
                normal_checked = True

            # 2) Confirm any in-flight rapid claim when back on panel with decremented remaining
            if rapid_pending_op and quote:
                remaining, cost, _ = quote
                after = frame.extra.get("remaining")
                if frame.frame_id <= confirm_frame or after is None or after == remaining:
                    continue
                # diamond_cost is the NEXT price. A free claim can be followed by 50.
                charged = frame.extra.get("last_confirmed_cost", cost)
                if type(after) is not int or after != remaining - 1 or type(charged) is not int or charged != cost:
                    ctx.mark_unknown(rapid_pending_op, reason="rapid_delta_mismatch")
                    return TaskRunResult("dig", TaskStatus.UNKNOWN, "rapid_delta_mismatch", tuple(ctx.actions), ctx.writes, pending_operation_id=rapid_pending_op)
                ctx.confirm_spend(rapid_pending_op, actual_cost=cost, ops_count=1, items_count=1, post_evidence=f"rem={frame.extra.get('remaining')}")
                rapid_spent += cost
                rapid_done_count += 1
                rapid_pending_op = ""
                quote = None

            # 3) Rapid diamond claim (T05) — NEVER opened when rapid=False
            if rapid and rapid_done_count < times:
                rem = frame.extra.get("remaining")
                if type(rem) is not int or not 0 <= rem <= 3 or frame.extra.get("popup_blocking"):
                    return TaskRunResult("dig", TaskStatus.BLOCKED, "rapid_panel_unverified", tuple(ctx.actions), ctx.writes)
                if rem == 0:
                    break
                cost_raw = frame.extra.get("diamond_cost")
                if type(cost_raw) is not int or cost_raw < 0:
                    return TaskRunResult(
                        "dig",
                        TaskStatus.BUDGET,
                        "rapid_cost_unknown_blocked",
                        tuple(ctx.actions),
                        ctx.writes,
                        business_confirmed=normal_done,
                        details={"normal_done": normal_done, "rapid_done": rapid_done_count, "rapid_spent": rapid_spent},
                    )
                if rapid_spent + cost_raw > max_diamonds:
                    return TaskRunResult(
                        "dig",
                        TaskStatus.BUDGET,
                        f"budget_exceeded:{rapid_spent + cost_raw}>{max_diamonds}",
                        tuple(ctx.actions),
                        ctx.writes,
                        business_confirmed=normal_done,
                        details={"normal_done": normal_done, "rapid_done": rapid_done_count, "rapid_spent": rapid_spent},
                    )
                quote = (rem, cost_raw, frame.frame_id)
                ctx.emit("tap:dig_speed_open", frame_id=frame.frame_id)
                continue

            if not rapid or rapid_done_count >= times:
                if frame.extra.get("close_ok", True):
                    ctx.emit("tap:dig_close_panel", frame_id=frame.frame_id)
                    return TaskRunResult(
                        "dig",
                        TaskStatus.SUCCESS,
                        "dig_completed",
                        tuple(ctx.actions),
                        ctx.writes,
                        business_confirmed=True,
                        cleanup_ok=True,
                        details={"normal_done": normal_done, "rapid_done": rapid_done_count, "rapid_spent": rapid_spent},
                        action_frames=tuple(ctx.action_frames),
                    )
                return TaskRunResult(
                    "dig",
                    TaskStatus.SUCCESS,
                    "dig_confirmed_close_failed",
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    cleanup_ok=False,
                    details={"normal_done": normal_done, "rapid_done": rapid_done_count, "rapid_spent": rapid_spent},
                    action_frames=tuple(ctx.action_frames),
                )

    if rapid_pending_op:
        ctx.mark_unknown(rapid_pending_op, reason="rapid_result_unknown")
        return TaskRunResult("dig", TaskStatus.UNKNOWN, "rapid_result_unknown", tuple(ctx.actions), ctx.writes, pending_operation_id=rapid_pending_op)
    if normal_pending and not normal_done:
        ctx.mark_unknown(normal_op, reason="normal_result_unknown")
        return TaskRunResult("dig", TaskStatus.UNKNOWN, "normal_result_unknown", tuple(ctx.actions), ctx.writes, pending_operation_id=normal_op)
    if quote:
        return TaskRunResult("dig", TaskStatus.RECOGNITION, "rapid_dialog_missing", tuple(ctx.actions), ctx.writes)
    if normal_done:
        return TaskRunResult(
            "dig",
            TaskStatus.SUCCESS,
            "dig_normal_verified",
            tuple(ctx.actions),
            ctx.writes,
            business_confirmed=True,
            details={"normal_done": normal_done, "rapid_done": rapid_done_count, "rapid_spent": rapid_spent},
        )
    return TaskRunResult("dig", TaskStatus.RECOGNITION, "dig_entry_missing", tuple(ctx.actions), ctx.writes)
