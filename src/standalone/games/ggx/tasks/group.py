"""T10 Suppression battle (Group) task with independent branches, caps, and team modes."""

from __future__ import annotations

from typing import Mapping, Sequence

from ....contracts import TaskStatus
from ..shared.task_base import TaskContext, TaskFrame, TaskRunResult
from ..shared.team import prepare_team

BRANCH_CAPS = {"first": 3, "challenge": 1, "rescue": 3}
NON_EVENT_WORDS = ("非活动期间", "非活動期間", "未开放", "未開放", "活动已结束", "活動已結束")


def run_group(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    branches: Sequence[str] = ("first",),
    difficulty: str = "EASY",
    teams: Mapping[str, str] | None = None,
) -> TaskRunResult:
    team_map = dict(teams or {})
    counts = {"first": 0, "challenge": 0, "rescue": 0}
    rewards_checked = False
    reward_sent = False
    last_remaining: dict[str, int] = {}
    sorties_total = 0

    for frame in frames:
        if ctx.cancelled():
            return TaskRunResult("group", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)
        if frame.page_tag == "offline":
            return TaskRunResult("group", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        # Real-device fix: live guild screen renders Traditional Chinese '非活動期間' when event is closed
        if (frame.extra.get("inactive_non_event_period") or frame.extra.get("non_event_period")
                or frame.extra.get("active") is False or frame.has_any(*NON_EVENT_WORDS)):
            return TaskRunResult(
                "group",
                TaskStatus.SKIPPED,
                "group_inactive_non_event_period",
                tuple(ctx.actions),
                ctx.writes,
                details={"counts": counts, "inactive": True},
            )

        # Explicitly ignore adjacent 模拟战 entry to avoid cross-mode clicks
        if frame.page_tag == "sim_branch_list":
            continue

        if frame.page_tag == "group_reward":
            if frame.extra.get("claimable") and not reward_sent:
                ctx.emit("tap:group_claim_reward")
                reward_sent = True
            rewards_checked = True
            if not branches:
                return TaskRunResult(
                    "group",
                    TaskStatus.SUCCESS,
                    "group_rewards_only_checked",
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    details={"counts": counts, "rewards_checked": True},
                )
            continue

        if frame.page_tag == "group_stage":
            br = str(frame.extra.get("branch", ""))
            if br not in branches or br not in BRANCH_CAPS:
                continue
            if frame.extra.get("button_disabled"):
                continue
            rem = frame.extra.get("remaining")
            if type(rem) is not int or rem <= 0:
                continue
            if counts[br] >= BRANCH_CAPS[br]:
                continue
            if frame.extra.get("prev_remaining_unchanged") or (br in last_remaining and rem >= last_remaining[br]):
                return TaskRunResult("group", TaskStatus.UNKNOWN, f"group_remaining_unchanged:{br}", tuple(ctx.actions), ctx.writes)
            if frame.extra.get("result_occluded"):
                return TaskRunResult("group", TaskStatus.RECOGNITION, f"group_result_occluded:{br}", tuple(ctx.actions), ctx.writes)
            tr = prepare_team(ctx, frame, team_map.get(br, "default"), scope=f"{br}:{rem}")
            if tr.waiting:
                continue
            if not tr.ok:
                return TaskRunResult("group", TaskStatus.BLOCKED, tr.reason, tuple(ctx.actions), ctx.writes)
            if br == "first":
                ctx.emit(f"tap:group_first_{difficulty}")
            else:
                ctx.emit(f"tap:group_{br}")
            counts[br] += 1
            last_remaining[br] = rem
            sorties_total += 1
            continue

    if not branches:
        return TaskRunResult(
            "group",
            TaskStatus.SUCCESS if rewards_checked else TaskStatus.SKIPPED,
            "group_empty_branches_no_sortie",
            tuple(ctx.actions),
            ctx.writes,
            business_confirmed=rewards_checked,
            details={"counts": counts, "rewards_checked": rewards_checked},
        )
    if sorties_total > 0 or rewards_checked:
        return TaskRunResult(
            "group",
            TaskStatus.SUCCESS,
            "group_completed",
            tuple(ctx.actions),
            ctx.writes,
            business_confirmed=True,
            details={"counts": counts, "sorties_total": sorties_total},
        )
    return TaskRunResult("group", TaskStatus.SKIPPED, "group_no_available_branch", tuple(ctx.actions), ctx.writes, details={"counts": counts})
