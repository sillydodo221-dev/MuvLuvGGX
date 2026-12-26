"""T17 Date target selection & T18 confirmation/settlement/Tweety (beta)."""

from __future__ import annotations

import random
from typing import Sequence

from ....contracts import TaskStatus
from ..shared.task_base import PendingOperationError, TaskContext, TaskFrame, TaskRunResult


def select_date_target(
    candidates: Sequence[dict[str, object]],
    *,
    preferred_slots: Sequence[str] = (),
    completed: set[str] | None = None,
    allow_fallback: bool = False,
    seed: int = 42,
) -> tuple[str | None, str]:
    """Select next date character deterministically with pink-heart priority."""
    done = completed or set()
    avail = [c for c in candidates if isinstance(c, dict) and isinstance(c.get("name"), str)
             and c["name"].strip() and c["name"] not in done
             and not any(c.get(k) for k in ("already_dated", "affinity_maxed", "locked"))]
    if not avail:
        return None, "no_available_candidates"

    specified = [s for s in preferred_slots if s]
    if specified:
        for slot_name in specified:
            matches = [c for c in avail if c.get("name") == slot_name]
            if matches:
                # Pink heart priority
                matches.sort(key=lambda c: (not bool(c.get("pink_heart", False)), str(c.get("campus", ""))))
                return str(matches[0]["name"]), "matched_preferred"
        if not allow_fallback:
            return None, "preferred_absent_no_fallback"

    # Auto mode or explicit fallback: pink heart first, then seeded deterministic order
    rng = random.Random(seed)
    pool = list(avail)
    rng.shuffle(pool)
    pool.sort(key=lambda c: (not bool(c.get("pink_heart", False)), str(c.get("name", ""))))
    return str(pool[0]["name"]), "auto_or_fallback_selected"


def run_date(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    times: int = 1,
    characters: Sequence[str] = (),
    allow_fallback: bool = False,
    seed: int = 42,
) -> TaskRunResult:
    if not (1 <= times <= 5):
        return TaskRunResult("date", TaskStatus.BLOCKED, f"invalid_date_times:{times}", tuple(ctx.actions), ctx.writes)

    completed_names: set[str] = set()
    dates_done = 0
    selected_target = ""
    pending_op = ""
    remaining_before: int | None = None
    awaiting_stable_campus = False
    tweety_events: list[str] = []

    for frame in frames:
        if ctx.cancelled():
            if pending_op:
                ctx.mark_unknown(pending_op, reason="cancelled_during_date")
                return TaskRunResult("date", TaskStatus.UNKNOWN, "cancelled_during_date", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            return TaskRunResult("date", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "offline":
            if pending_op:
                ctx.mark_unknown(pending_op, reason="offline_during_date")
                return TaskRunResult("date", TaskStatus.UNKNOWN, "offline_during_date", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            return TaskRunResult("date", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "date_campus":
            if selected_target or pending_op:
                continue
            if frame.extra.get("popup_blocking") or frame.has_any("LEVEL UP", "等级提升"):
                continue
            rem = frame.extra.get("remaining")
            if type(rem) is not int or not 0 <= rem <= 5:
                return TaskRunResult("date", TaskStatus.RECOGNITION, "date_remaining_unknown", tuple(ctx.actions), ctx.writes)
            if dates_done and remaining_before is not None and rem != remaining_before - 1:
                return TaskRunResult("date", TaskStatus.UNKNOWN, "date_remaining_mismatch", tuple(ctx.actions), ctx.writes)
            if rem == 0 or dates_done >= times:
                return TaskRunResult(
                    "date",
                    TaskStatus.SUCCESS if dates_done > 0 else TaskStatus.SKIPPED,
                    "date_completed" if dates_done > 0 else "date_remaining_zero",
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=dates_done > 0,
                    details={"beta": True, "dates_done": dates_done, "completed": sorted(completed_names), "tweety": tweety_events},
                )
            if awaiting_stable_campus:
                # The map briefly returns before the affinity level-up animation.
                if not frame.extra.get("settlement_cleared"):
                    continue
                awaiting_stable_campus = False
            candidates = [{"name": c} if isinstance(c, str) else c for c in frame.extra.get("candidates") or ()]
            picked, pick_reason = select_date_target(
                candidates,
                preferred_slots=characters,
                completed=completed_names,
                allow_fallback=allow_fallback,
                seed=seed,
            )
            if picked is None:
                return TaskRunResult(
                    "date",
                    TaskStatus.SKIPPED,
                    pick_reason,
                    tuple(ctx.actions),
                    ctx.writes,
                    details={"beta": True, "dates_done": dates_done, "completed": sorted(completed_names)},
                )
            selected_target = picked
            remaining_before = rem
            ctx.emit(f"tap:date_select:{picked}")
            continue

        if frame.page_tag == "date_confirm" and selected_target:
            if pending_op:
                continue
            if (frame.extra.get("character") != selected_target or frame.extra.get("cost", 0) != 0
                    or frame.extra.get("remaining", remaining_before) != remaining_before
                    or frame.extra.get("popup_blocking")):
                return TaskRunResult("date", TaskStatus.BLOCKED, "date_confirmation_mismatch", tuple(ctx.actions), ctx.writes)
            if frame.extra.get("already_dated") or frame.extra.get("affinity_maxed"):
                completed_names.add(selected_target)
                selected_target = ""
                continue
            op_id = f"{ctx.period_key}:date:{selected_target}"
            try:
                st = ctx.begin_spend(operation_id=op_id, task_kind="date", target=selected_target, expected_cost=1, pre_evidence="confirm_visible")
            except PendingOperationError as exc:
                return TaskRunResult("date", TaskStatus.UNKNOWN, str(exc), tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
            if st == "ALREADY_CONFIRMED":
                completed_names.add(selected_target)
                selected_target = ""
                continue
            pending_op = op_id
            ctx.emit(f"tap:date_confirm:{selected_target}")
            continue

        if frame.page_tag == "date_story" and pending_op:
            ctx.emit("tap:date_story_advance")
            continue

        if frame.page_tag == "date_settle" and pending_op:
            if (frame.extra.get("character") != selected_target or remaining_before is None
                    or type(frame.extra.get("remaining_after")) is not int
                    or frame.extra["remaining_after"] != remaining_before - 1):
                ctx.mark_unknown(pending_op, reason="date_settlement_mismatch")
                return TaskRunResult("date", TaskStatus.UNKNOWN, "date_settlement_mismatch", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            ctx.confirm_spend(pending_op, actual_cost=1, ops_count=1, items_count=1, post_evidence=f"settled:{selected_target}")
            completed_names.add(selected_target)
            dates_done += 1
            awaiting_stable_campus = True
            pending_op = ""
            selected_target = ""
            ctx.emit("tap:date_settle_ok")
            continue

        if frame.page_tag == "tweety_reply":
            tweety_events.append("reply")
            ctx.emit("tap:tweety_pick_reply")
            continue

        if frame.page_tag == "tweety_browse":
            tweety_events.append("browse")
            ctx.emit("tap:tweety_close")
            continue

    if pending_op:
        ctx.mark_unknown(pending_op, reason="date_settlement_missing")
        return TaskRunResult("date", TaskStatus.UNKNOWN, "date_settlement_missing", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
    if dates_done > 0:
        return TaskRunResult(
            "date",
            TaskStatus.SUCCESS,
            "date_done",
            tuple(ctx.actions),
            ctx.writes,
            business_confirmed=True,
            details={"beta": True, "dates_done": dates_done, "completed": sorted(completed_names), "tweety": tweety_events},
        )
    return TaskRunResult("date", TaskStatus.SKIPPED, "date_no_action", tuple(ctx.actions), ctx.writes, details={"beta": True, "tweety": tweety_events})
