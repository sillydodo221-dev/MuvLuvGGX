"""T09 Tactical exercise task (5->0, watch first battle fully when remaining==5)."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ..shared.battle import BattleSettler
from ..shared.task_base import TaskContext, TaskFrame, TaskRunResult
from ..shared.team import prepare_team


def run_exercise(ctx: TaskContext, frames: Sequence[TaskFrame], *, team: str = "default") -> TaskRunResult:
    settler = BattleSettler()
    sorties = 0
    skips = 0
    in_battle = False
    last_remaining: int | None = None
    first_battle_was_full = False
    skip_sent = False
    team_ready = False

    for frame in frames:
        if ctx.cancelled():
            if in_battle:
                return TaskRunResult("exercise", TaskStatus.UNKNOWN, "cancelled_mid_battle", tuple(ctx.actions), ctx.writes)
            return TaskRunResult("exercise", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "offline":
            if in_battle:
                return TaskRunResult("exercise", TaskStatus.UNKNOWN, "offline_during_settlement", tuple(ctx.actions), ctx.writes)
            return TaskRunResult("exercise", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "exercise_prep":
            rem = frame.extra.get("remaining")
            if type(rem) is not int or not 0 <= rem <= 5:
                return TaskRunResult("exercise", TaskStatus.RECOGNITION, "exercise_remaining_unknown", tuple(ctx.actions), ctx.writes)
            if last_remaining is not None and rem >= last_remaining:
                return TaskRunResult("exercise", TaskStatus.UNKNOWN, "exercise_remaining_did_not_decrease", tuple(ctx.actions), ctx.writes)
            if in_battle:
                return TaskRunResult("exercise", TaskStatus.UNKNOWN, "exercise_result_missing", tuple(ctx.actions), ctx.writes)
            in_battle = False
            if rem == 0:
                status = TaskStatus.SUCCESS if sorties > 0 else TaskStatus.SKIPPED
                reason = "exercise_completed" if sorties > 0 else "exercise_remaining_zero"
                return TaskRunResult(
                    "exercise",
                    status,
                    reason,
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=sorties > 0,
                    details={"sorties": sorties, "skips": skips, "remaining": 0},
                )
            if not team_ready:
                tr = prepare_team(ctx, frame, team, scope=str(rem))
                if tr.waiting:
                    continue
                if not tr.ok:
                    return TaskRunResult("exercise", TaskStatus.BLOCKED, tr.reason, tuple(ctx.actions), ctx.writes)
                team_ready = True
            last_remaining = rem
            first_battle_was_full = (rem == 5)
            skip_sent = False
            ctx.emit(f"tap:exercise_sortie:{rem}")
            sorties += 1
            in_battle = True
            continue

        if frame.page_tag == "battle":
            if in_battle and not first_battle_was_full and not skip_sent and frame.extra.get("skip_visible"):
                ctx.emit("tap:exercise_skip")
                skip_sent = True
                skips += 1
            continue

        if frame.page_tag == "battle_result" and in_battle:
            fresh, out = settler.settle(f"ex_{sorties}", frame)
            if fresh:
                ctx.emit("tap:exercise_result_next")
                in_battle = False
            elif out.result == "unknown":
                return TaskRunResult("exercise", TaskStatus.UNKNOWN, out.reason, tuple(ctx.actions), ctx.writes)
            continue

    if in_battle:
        return TaskRunResult("exercise", TaskStatus.UNKNOWN, "exercise_result_missing", tuple(ctx.actions), ctx.writes)
    return TaskRunResult(
        "exercise",
        TaskStatus.SUCCESS if sorties > 0 else TaskStatus.RECOGNITION,
        "exercise_finished" if sorties > 0 else "exercise_no_prep_seen",
        tuple(ctx.actions),
        ctx.writes,
        business_confirmed=sorties > 0,
        details={"sorties": sorties, "skips": skips},
    )
