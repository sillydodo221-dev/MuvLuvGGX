"""Event all-in-one task state machine (story stages, challenge stages, mission claims)."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ..shared.battle import BattleSettler
from ..shared.task_base import TaskContext, TaskFrame, TaskRunResult
from ..shared.team import prepare_team


def run_event(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    do_story: bool = True,
    difficulty: str = "both",
    do_challenge: bool = True,
    claim_missions: bool = True,
    team: str = "default",
    max_stages: int = 20,
) -> TaskRunResult:
    if difficulty not in ("normal", "hard", "both"):
        return TaskRunResult("event", TaskStatus.BLOCKED, f"invalid_event_difficulty:{difficulty}", tuple(ctx.actions), ctx.writes)
    if not (1 <= max_stages <= 50):
        return TaskRunResult("event", TaskStatus.BLOCKED, f"invalid_event_max_stages:{max_stages}", tuple(ctx.actions), ctx.writes)

    settler = BattleSettler()
    story_wins = 0
    challenge_wins = 0
    missions_claimed = 0
    stages_done = 0
    in_battle = False
    active_kind = ""
    active_stage = ""

    for frame in frames:
        if ctx.cancelled():
            if in_battle:
                return TaskRunResult("event", TaskStatus.UNKNOWN, "cancelled_mid_event_battle", tuple(ctx.actions), ctx.writes)
            return TaskRunResult("event", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "offline":
            if in_battle:
                return TaskRunResult("event", TaskStatus.UNKNOWN, "offline_during_event_battle", tuple(ctx.actions), ctx.writes)
            return TaskRunResult("event", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        page = frame.page_tag
        if page == "event_hub":
            if frame.extra.get("no_active_event"):
                return TaskRunResult(
                    "event",
                    TaskStatus.SKIPPED,
                    "event_no_active_event",
                    tuple(ctx.actions),
                    ctx.writes,
                    details={"story_wins": story_wins, "challenge_wins": challenge_wins, "missions_claimed": missions_claimed},
                )
            if do_story and stages_done < max_stages and frame.extra.get("story_open"):
                ctx.emit("tap:event_story_access")
                continue
            if do_challenge and stages_done < max_stages and frame.extra.get("challenge_open"):
                ctx.emit("tap:event_challenge_access")
                continue
            if claim_missions and frame.extra.get("missions_claimable"):
                ctx.emit("tap:event_missions_open")
                continue
            continue

        if page == "event_stage_prep":
            if in_battle or stages_done >= max_stages:
                continue
            kind = str(frame.extra.get("kind", "story"))
            if kind == "story" and not do_story:
                continue
            if kind == "challenge" and not do_challenge:
                continue
            st_diff = str(frame.extra.get("difficulty", "normal"))
            if kind == "story" and difficulty != "both" and st_diff != difficulty:
                ctx.emit(f"tap:event_difficulty:{difficulty}")
                continue
            stage = str(frame.extra.get("stage", f"{kind}_{stages_done + 1}"))
            tr = prepare_team(ctx, frame, team, scope=f"event:{kind}:{stage}")
            if tr.waiting:
                continue
            if not tr.ok:
                return TaskRunResult("event", TaskStatus.BLOCKED, tr.reason, tuple(ctx.actions), ctx.writes)
            active_kind = kind
            active_stage = stage
            in_battle = True
            ctx.emit(f"tap:event_sortie:{kind}:{stage}")
            continue

        if page == "battle_result" and in_battle:
            fresh, out = settler.settle(f"event_{active_kind}_{active_stage}", frame)
            in_battle = False
            if out.result == "lose":
                return TaskRunResult(
                    "event",
                    TaskStatus.SUCCESS if (story_wins + challenge_wins + missions_claimed) > 0 else TaskStatus.SKIPPED,
                    "event_defeat_stopped_no_retry",
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=(story_wins + challenge_wins + missions_claimed) > 0,
                    details={"story_wins": story_wins, "challenge_wins": challenge_wins, "missions_claimed": missions_claimed},
                )
            if out.result == "unknown":
                return TaskRunResult("event", TaskStatus.UNKNOWN, out.reason, tuple(ctx.actions), ctx.writes)
            if fresh and out.result == "win":
                stages_done += 1
                if active_kind == "challenge":
                    challenge_wins += 1
                else:
                    story_wins += 1
                ctx.emit("tap:event_battle_next")
                continue

        if page == "event_missions" and claim_missions:
            if frame.extra.get("claimable"):
                ctx.emit("tap:event_missions_batch_claim")
                missions_claimed += 1
            continue

    did_any = (story_wins + challenge_wins + missions_claimed) > 0
    return TaskRunResult(
        "event",
        TaskStatus.SUCCESS if did_any else TaskStatus.SKIPPED,
        "event_completed" if did_any else "event_nothing_to_do",
        tuple(ctx.actions),
        ctx.writes,
        business_confirmed=did_any,
        details={
            "story_wins": story_wins,
            "challenge_wins": challenge_wins,
            "missions_claimed": missions_claimed,
            "difficulty": difficulty,
            "team": team,
        },
    )
