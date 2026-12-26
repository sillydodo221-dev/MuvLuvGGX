"""T11 Main quest pages/story & T12 continuous push with stage verification."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ..shared.battle import BattleSettler
from ..shared.task_base import TaskContext, TaskFrame, TaskRunResult
from ..shared.team import prepare_team


def classify_quest_page(frame: TaskFrame) -> str:
    if frame.page_tag == "menu" or frame.has_any("各项设置", "返回标题界面"):
        return "blocker_menu"
    if frame.has_any("CAUTION") and frame.page_tag != "story":
        return "blocker_caution"
    if frame.extra.get("title_in_top_left"):
        return "detail_not_list"
    return frame.page_tag


def run_quest(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    times: int = 1,
    difficulty: str = "normal",
    team: str = "default",
) -> TaskRunResult:
    if times != -1 and times <= 0:
        return TaskRunResult("quest", TaskStatus.BLOCKED, f"invalid_quest_times:{times}", tuple(ctx.actions), ctx.writes)
    if difficulty not in ("normal", "hard"):
        return TaskRunResult("quest", TaskStatus.BLOCKED, f"invalid_quest_difficulty:{difficulty}", tuple(ctx.actions), ctx.writes)

    settler = BattleSettler()
    advanced = 0
    victories = 0
    seen_stages: set[str] = set()
    active_stage = ""
    pending_advance_from = ""
    in_battle = False
    last_story_text = ""

    for frame in frames:
        if ctx.cancelled():
            if in_battle:
                return TaskRunResult("quest", TaskStatus.UNKNOWN, "cancelled_mid_battle", tuple(ctx.actions), ctx.writes)
            return TaskRunResult("quest", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes, details={"advanced": advanced})

        if frame.page_tag == "offline":
            if in_battle:
                return TaskRunResult("quest", TaskStatus.UNKNOWN, "offline_during_quest_battle", tuple(ctx.actions), ctx.writes)
            return TaskRunResult("quest", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        page = classify_quest_page(frame)
        if in_battle and page != "battle_result":
            # A delayed prep/story frame is never permission to send another action.
            continue
        if page in ("blocker_menu", "blocker_caution", "detail_not_list"):
            continue

        if page == "story":
            cur_text = " ".join(frame.texts)
            if frame.extra.get("story_choice_pink"):
                ctx.emit("tap:story_choice_pink")
                last_story_text = cur_text
                continue
            if frame.extra.get("story_skip_visible"):
                ctx.emit("tap:story_skip")
                last_story_text = cur_text
                continue
            if frame.extra.get("story_complete"):
                stage = str(frame.extra.get("stage", f"story_{advanced + 1}"))
                if stage not in seen_stages:
                    seen_stages.add(stage)
                    advanced += 1
                    if times != -1 and advanced >= times:
                        return TaskRunResult("quest", TaskStatus.SUCCESS, "quest_target_reached", tuple(ctx.actions), ctx.writes, business_confirmed=True, details={"advanced": advanced})
            elif cur_text and cur_text == last_story_text:
                return TaskRunResult("quest", TaskStatus.RECOGNITION, "story_dialogue_stalled", tuple(ctx.actions), ctx.writes, details={"advanced": advanced})
            last_story_text = cur_text
            continue

        if page == "quest_prep":
            stage = str(frame.extra.get("stage", "")).strip()
            if not stage:
                return TaskRunResult("quest", TaskStatus.RECOGNITION, "quest_stage_missing", tuple(ctx.actions), ctx.writes)
            if stage in seen_stages and stage == pending_advance_from:
                return TaskRunResult("quest", TaskStatus.BLOCKED, f"stale_stage_blocked:{stage}", tuple(ctx.actions), ctx.writes, details={"advanced": advanced, "victories": victories})
            if pending_advance_from and stage != pending_advance_from:
                advanced += 1
                pending_advance_from = ""
                if times != -1 and advanced >= times:
                    return TaskRunResult("quest", TaskStatus.SUCCESS, "quest_target_reached", tuple(ctx.actions), ctx.writes, business_confirmed=True, details={"advanced": advanced, "victories": victories, "new_stage": stage, "difficulty": difficulty})
            if stage in seen_stages:
                return TaskRunResult("quest", TaskStatus.BLOCKED, f"stale_stage_blocked:{stage}", tuple(ctx.actions), ctx.writes)
            if frame.extra.get("expected_stage") and stage != frame.extra["expected_stage"]:
                return TaskRunResult("quest", TaskStatus.BLOCKED, f"wrong_stage:{stage}!={frame.extra['expected_stage']}", tuple(ctx.actions), ctx.writes)
            tr = prepare_team(ctx, frame, team, scope=stage)
            if tr.waiting:
                continue
            if not tr.ok:
                return TaskRunResult("quest", TaskStatus.BLOCKED, tr.reason, tuple(ctx.actions), ctx.writes)
            active_stage = stage
            ctx.emit(f"tap:quest_sortie:{stage}")
            in_battle = True
            continue

        if page == "battle_result" and in_battle:
            fresh, out = settler.settle(f"quest_{active_stage}", frame)
            in_battle = False
            if out.result == "lose":
                return TaskRunResult("quest", TaskStatus.SKIPPED, "quest_defeat_stopped", tuple(ctx.actions), ctx.writes, details={"advanced": advanced, "stage": active_stage})
            if out.result == "unknown":
                return TaskRunResult("quest", TaskStatus.UNKNOWN, out.reason, tuple(ctx.actions), ctx.writes, details={"advanced": advanced})
            if fresh and out.result == "win":
                seen_stages.add(active_stage)
                victories += 1
                next_stage = str(frame.extra.get("next_stage", "")).strip()
                if out.retry_present and not frame.extra.get("next_button_verified"):
                    return TaskRunResult("quest", TaskStatus.RECOGNITION, "quest_next_button_unverified", tuple(ctx.actions), ctx.writes)
                ctx.emit("tap:quest_next")
                if next_stage and next_stage != active_stage:
                    advanced += 1
                    pending_advance_from = ""
                    if times != -1 and advanced >= times:
                        return TaskRunResult("quest", TaskStatus.SUCCESS, "quest_target_reached", tuple(ctx.actions), ctx.writes, business_confirmed=True, details={"advanced": advanced, "victories": victories, "new_stage": next_stage})
                else:
                    # Wait for concrete next-stage proof before incrementing advanced (B09)
                    pending_advance_from = active_stage
            continue

    if in_battle:
        return TaskRunResult("quest", TaskStatus.UNKNOWN, "quest_result_missing", tuple(ctx.actions), ctx.writes)
    if advanced > 0:
        return TaskRunResult("quest", TaskStatus.SUCCESS, "quest_advanced", tuple(ctx.actions), ctx.writes, business_confirmed=True, details={"advanced": advanced, "victories": victories})
    if victories > 0 and pending_advance_from:
        return TaskRunResult("quest", TaskStatus.RECOGNITION, "quest_victory_no_advance_proof", tuple(ctx.actions), ctx.writes, business_confirmed=False, details={"advanced": advanced, "victories": victories, "last_stage": pending_advance_from})
    return TaskRunResult("quest", TaskStatus.RECOGNITION, "quest_no_progress", tuple(ctx.actions), ctx.writes)
