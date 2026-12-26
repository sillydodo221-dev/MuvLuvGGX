"""Real GGX 13-task registry binding task functions to QueueRunner & RuntimeExecutor (P04)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence

from .catalog import GGX_CATALOG
from .shared.task_base import TaskContext, TaskFrame, TaskRunResult
from .tasks.activity import run_activity
from .tasks.daily import run_daily
from .tasks.date import run_date
from .tasks.dig import run_dig
from .tasks.enhance import run_enhance
from .tasks.event import run_event
from .tasks.exercise import run_exercise
from .tasks.group import run_group
from .tasks.launch import run_launch
from .tasks.maze import run_maze
from .tasks.quest import run_quest
from .tasks.rank import run_rank
from .tasks.recover import run_recover
from .tasks.sim import run_sim

TaskEntryFn = Callable[[TaskContext, Sequence[TaskFrame], dict[str, Any]], TaskRunResult]


@dataclass(frozen=True)
class TaskRegistration:
    task_key: str
    fn: TaskEntryFn
    modes_supported: tuple[str, ...] = ("replay", "observe")
    required_resources: tuple[str, ...] = ()
    capability_note: str = ""


def _wrap_launch(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    region = str(params.get("region", "") or ctx.region)
    return run_launch(ctx, frames, region=region)


def _wrap_recover(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    mode = str(params.get("mode", "wait"))
    timeout_s = int(params.get("timeout_s", 180))
    ckpt = str(params.get("allowed_maze_checkpoint", ""))
    return run_recover(ctx, frames, mode=mode, timeout_s=timeout_s, allowed_maze_checkpoint=ckpt)


def _wrap_rank(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    allow_tpl = bool(params.get("allow_template", True))
    return run_rank(ctx, frames, allow_template=allow_tpl)


def _wrap_dig(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    rapid = bool(params.get("rapid", params.get("rapid_dig", False)))
    times = int(params.get("times", params.get("rapid_times", 3)))
    max_diamonds = int(params.get("max_diamonds", params.get("rapid_diamond_limit", 0)))
    return run_dig(ctx, frames, rapid=rapid, times=times, max_diamonds=max_diamonds)


def _wrap_activity(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    _ = params
    return run_activity(ctx, frames)


def _wrap_enhance(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    _ = params
    return run_enhance(ctx, frames)


def _wrap_exercise(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    team = str(params.get("team", "default"))
    return run_exercise(ctx, frames, team=team)


def _wrap_group(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    branches = params.get("branches", ("first",))
    if not isinstance(branches, (list, tuple)):
        branches = ("first",)
    diff = str(params.get("difficulty", "EASY"))
    teams = params.get("teams") if isinstance(params.get("teams"), dict) else None
    return run_group(ctx, frames, branches=tuple(str(b) for b in branches), difficulty=diff, teams=teams)


def _wrap_quest(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    times = int(params.get("times", 1))
    difficulty = str(params.get("difficulty", "normal"))
    team = str(params.get("team", "default"))
    return run_quest(ctx, frames, times=times, difficulty=difficulty, team=team)


def _wrap_event(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    return run_event(
        ctx,
        frames,
        do_story=bool(params.get("do_story", True)),
        difficulty=str(params.get("difficulty", "both")),
        do_challenge=bool(params.get("do_challenge", True)),
        claim_missions=bool(params.get("claim_missions", True)),
        team=str(params.get("team", "default")),
        max_stages=int(params.get("max_stages", 20)),
    )


def _wrap_sim(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    branches = params.get("branches", ("main",))
    if not isinstance(branches, (list, tuple)):
        branches = ("main",)
    main_limit = int(params.get("main_limit", 1))
    teams = params.get("teams") if isinstance(params.get("teams"), dict) else None
    return run_sim(ctx, frames, branches=tuple(str(b) for b in branches), main_limit=main_limit, teams=teams)


def _wrap_daily(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    children = params.get("children", params.get("allow_children", ()))
    if not isinstance(children, (list, tuple)):
        children = ()
    return run_daily(ctx, frames, allow_children=tuple(str(c) for c in children))


def _wrap_date(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    times = int(params.get("times", 1))
    slots = params.get("characters", params.get("slots", ()))
    if not isinstance(slots, (list, tuple)):
        slots = ()
    allow_fallback = bool(params.get("allow_fallback", False))
    seed = int(params.get("seed", 42))
    return run_date(
        ctx,
        frames,
        times=times,
        characters=tuple(str(c) for c in slots if str(c)),
        allow_fallback=allow_fallback,
        seed=seed,
    )


def _wrap_maze(ctx: TaskContext, frames: Sequence[TaskFrame], params: dict[str, Any]) -> TaskRunResult:
    area = int(params.get("area", 0))
    loop = int(params.get("loop", 1))
    hp_threshold = int(params.get("hp_threshold", 30))
    team = str(params.get("team", "default"))
    exchange = params.get("exchange") if isinstance(params.get("exchange"), dict) else None
    auto_upgrade = bool(params.get("auto_upgrade", False))
    return run_maze(
        ctx,
        frames,
        area=area,
        loop=loop,
        hp_threshold=hp_threshold,
        team=team,
        exchange=exchange,
        auto_upgrade=auto_upgrade,
    )


GGX_REGISTRY: dict[str, TaskRegistration] = {
    "launch": TaskRegistration("launch", _wrap_launch, ("replay", "observe", "live"), ()),
    "recover": TaskRegistration("recover", _wrap_recover, ("replay", "observe", "live"), ()),
    "rank": TaskRegistration("rank", _wrap_rank, ("replay", "observe", "live"), ("image/level_rank.png",)),
    "dig": TaskRegistration("dig", _wrap_dig, ("replay", "observe", "live"), ("image/home_dig_cart.png",)),
    "activity": TaskRegistration("activity", _wrap_activity, ("replay", "observe", "live"), ()),
    "enhance": TaskRegistration("enhance", _wrap_enhance, ("replay", "observe", "live"), ()),
    "exercise": TaskRegistration("exercise", _wrap_exercise, ("replay", "observe", "live"), ()),
    "group": TaskRegistration("group", _wrap_group, ("replay", "observe", "live"), ()),
    "quest": TaskRegistration("quest", _wrap_quest, ("replay", "observe", "live"), ()),
    "sim": TaskRegistration("sim", _wrap_sim, ("replay", "observe", "live"), ()),
    "daily": TaskRegistration("daily", _wrap_daily, ("replay", "observe", "live"), ()),
    "date": TaskRegistration("date", _wrap_date, ("replay", "observe", "live"), ()),
    "maze": TaskRegistration("maze", _wrap_maze, ("replay", "observe", "live"), ()),
    "event": TaskRegistration("event", _wrap_event, ("replay", "observe", "live"), ()),
}


def validate_registry_matches_catalog() -> list[str]:
    cat_keys = {t.key for t in GGX_CATALOG.tasks}
    reg_keys = set(GGX_REGISTRY.keys())
    issues: list[str] = []
    for missing in sorted(cat_keys - reg_keys):
        issues.append(f"missing_registry_handler:{missing}")
    for extra in sorted(reg_keys - cat_keys):
        issues.append(f"unknown_registry_handler:{extra}")
    return issues
