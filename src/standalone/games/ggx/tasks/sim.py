"""T13 Sim battle branch planning & T14 execution with separated quota/victory evidence."""

from __future__ import annotations

from typing import Mapping, Sequence

from ....contracts import TaskStatus
from ..catalog import SIM_BRANCHES
from ..shared.battle import BattleSettler
from ..shared.task_base import PendingOperationError, TaskContext, TaskFrame, TaskRunResult
from ..shared.team import prepare_team


def plan_sim_branches(selected: Sequence[str]) -> tuple[str, ...]:
    """Keep layout order strictly; empty selection NEVER auto-adds main."""
    chosen = set(selected)
    return tuple(b for b in SIM_BRANCHES if b in chosen)


def run_sim(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    branches: Sequence[str] = ("main",),
    main_limit: int = 1,
    teams: Mapping[str, str] | None = None,
) -> TaskRunResult:
    if not (1 <= main_limit <= 20):
        return TaskRunResult("sim", TaskStatus.BLOCKED, f"invalid_main_limit:{main_limit}", tuple(ctx.actions), ctx.writes)

    ordered = plan_sim_branches(branches)
    if not ordered:
        return TaskRunResult("sim", TaskStatus.SKIPPED, "sim_empty_branches_selected", tuple(ctx.actions), ctx.writes, details={"branches": []})

    team_map = dict(teams or {})
    settler = BattleSettler()
    branch_results: dict[str, dict[str, object]] = {}
    pending_op = ""
    pending_cost = 0
    active_branch = ""
    in_battle = False
    last_remaining: dict[str, int] = {}
    main_stages: set[str] = set()
    sorties_by_branch: dict[str, int] = {b: 0 for b in ordered}
    wins_by_branch: dict[str, int] = {b: 0 for b in ordered}
    consumed_only_by_branch: dict[str, int] = {b: 0 for b in ordered}

    for frame in frames:
        if ctx.cancelled():
            if pending_op:
                ctx.mark_unknown(pending_op, reason="cancelled_with_pending_sim")
                return TaskRunResult("sim", TaskStatus.UNKNOWN, "cancelled_with_pending_sim", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            return TaskRunResult("sim", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "offline":
            if pending_op or in_battle:
                if pending_op:
                    ctx.mark_unknown(pending_op, reason="offline_during_sim")
                return TaskRunResult("sim", TaskStatus.UNKNOWN, "offline_during_sim", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            return TaskRunResult("sim", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        # Detail view != 5-branch list
        if frame.page_tag == "sim_detail":
            continue

        if frame.page_tag == "sim_branch_list":
            if pending_op:
                return TaskRunResult("sim", TaskStatus.UNKNOWN, "sim_pending_blocks_branch_switch", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            if active_branch:
                continue
            in_battle = False
            b_state = frame.extra.get("branches", {})
            chosen = ""
            for br in ordered:
                info = b_state.get(br)
                if not info or info.get("locked") or info.get("gray_arrow"):
                    continue
                if br in branch_results:
                    continue
                rem = info.get("remaining")
                # All Attributes has a current stage and no daily counter.
                if not (br == "main" and rem is None) and (type(rem) is not int or rem <= 0):
                    branch_results[br] = {"exit": "no_remaining", "wins": wins_by_branch[br], "consumed_only": consumed_only_by_branch[br]}
                    continue
                if br == "main" and sorties_by_branch[br] >= main_limit:
                    branch_results[br] = {"exit": "limit_reached", "wins": wins_by_branch[br], "consumed_only": consumed_only_by_branch[br]}
                    continue
                chosen = br
                break
            if chosen:
                active_branch = chosen
                ctx.emit(f"tap:sim_branch:{chosen}")
            continue

        if frame.page_tag == "sim_prep" and active_branch:
            if pending_op or in_battle:
                continue
            if frame.extra.get("branch", active_branch) != active_branch:
                return TaskRunResult("sim", TaskStatus.BLOCKED, "sim_wrong_branch", tuple(ctx.actions), ctx.writes)
            if frame.extra.get("prev_remaining_unchanged"):
                branch_results[active_branch] = {"exit": "remaining_unchanged", "wins": wins_by_branch[active_branch]}
                active_branch = ""
                continue
            rem = frame.extra.get("remaining")
            stage = str(frame.extra.get("stage") or "").strip()
            if active_branch == "main" and rem is None:
                if not stage.isdecimal() or int(stage) <= 0 or stage in main_stages:
                    return TaskRunResult("sim", TaskStatus.BLOCKED, "sim_main_stage_unverified", tuple(ctx.actions), ctx.writes)
            elif type(rem) is not int or rem <= 0:
                branch_results[active_branch] = {"exit": "no_remaining", "wins": wins_by_branch[active_branch]}
                active_branch = ""
                continue
            if rem is not None and active_branch in last_remaining and rem >= last_remaining[active_branch]:
                return TaskRunResult("sim", TaskStatus.UNKNOWN, "sim_remaining_not_decreased", tuple(ctx.actions), ctx.writes)
            tr = prepare_team(ctx, frame, team_map.get(active_branch, "default"), scope=f"{active_branch}:{stage}:{rem}")
            if tr.waiting:
                continue
            if not tr.ok:
                return TaskRunResult("sim", TaskStatus.BLOCKED, tr.reason, tuple(ctx.actions), ctx.writes)
            scope = f"stage_{stage}" if rem is None else f"remaining_{rem}"
            op_id = ctx.scoped_operation_id("sim", active_branch, scope)
            try:
                st = ctx.begin_spend(operation_id=op_id, task_kind="sim", target=active_branch, expected_cost=int(rem is not None), pre_evidence=scope)
            except PendingOperationError as exc:
                return TaskRunResult("sim", TaskStatus.UNKNOWN, str(exc), tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
            if st == "ALREADY_CONFIRMED":
                branch_results[active_branch] = {"exit": "ledger_already_confirmed", "wins": wins_by_branch[active_branch], "consumed_only": consumed_only_by_branch[active_branch]}
                active_branch = ""
                continue
            pending_op = op_id
            pending_cost = int(rem is not None)
            if rem is None:
                main_stages.add(stage)
            else:
                last_remaining[active_branch] = rem
            sorties_by_branch[active_branch] += 1
            in_battle = True
            ctx.emit(f"tap:sim_sortie:{active_branch}")
            continue

        if frame.page_tag == "battle_result" and in_battle and active_branch:
            fresh, out = settler.settle(f"sim_{active_branch}_{sorties_by_branch[active_branch]}", frame)
            quota_decreased = bool(frame.extra.get("quota_decreased", False))
            if out.result == "win" and fresh:
                ctx.confirm_spend(pending_op, actual_cost=pending_cost, ops_count=1, items_count=1, post_evidence="win_verified")
                wins_by_branch[active_branch] += 1
                pending_op = ""
                in_battle = False
                if out.retry_present and not frame.extra.get("next_button_verified"):
                    return TaskRunResult("sim", TaskStatus.RECOGNITION, "sim_next_button_unverified", tuple(ctx.actions), ctx.writes)
                ctx.emit("tap:sim_victory_next")
                active_branch = ""
            elif out.result == "lose" and fresh:
                ctx.confirm_spend(pending_op, actual_cost=pending_cost if quota_decreased else 0, ops_count=1, items_count=0, post_evidence="defeat")
                pending_op = ""
                in_battle = False
                branch_results[active_branch] = {"exit": "defeat", "wins": wins_by_branch[active_branch]}
                active_branch = ""
            elif out.result == "unknown":
                # Separate quota evidence from victory evidence!
                if quota_decreased:
                    ctx.confirm_spend(pending_op, actual_cost=1, ops_count=1, items_count=0, post_evidence="quota_decreased_result_unknown", reason="consumed_only")
                    consumed_only_by_branch[active_branch] += 1
                    pending_op = ""
                    in_battle = False
                    branch_results[active_branch] = {"exit": "consumed_only_unknown_win", "wins": wins_by_branch[active_branch], "consumed_only": consumed_only_by_branch[active_branch]}
                    active_branch = ""
                else:
                    ctx.mark_unknown(pending_op, reason=out.reason)
                    return TaskRunResult("sim", TaskStatus.UNKNOWN, out.reason, tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            continue

    if pending_op:
        ctx.mark_unknown(pending_op, reason="sim_pending_at_end")
        return TaskRunResult("sim", TaskStatus.UNKNOWN, "sim_pending_at_end", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)

    total_wins = sum(wins_by_branch.values())
    total_consumed_only = sum(consumed_only_by_branch.values())
    return TaskRunResult(
        "sim",
        TaskStatus.SUCCESS if (total_wins > 0 or total_consumed_only > 0 or branch_results) else TaskStatus.SKIPPED,
        "sim_completed",
        tuple(ctx.actions),
        ctx.writes,
        business_confirmed=(total_wins > 0),
        details={
            "ordered_branches": list(ordered),
            "wins": wins_by_branch,
            "consumed_only": consumed_only_by_branch,
            "branch_results": branch_results,
        },
    )
