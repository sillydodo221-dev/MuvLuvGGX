"""Registry of all 13 independent GGX task implementations (T01-T22)."""

from __future__ import annotations

from typing import Callable

from .activity import run_activity
from .daily import run_daily
from .date import run_date
from .dig import run_dig
from .enhance import run_enhance
from .exercise import run_exercise
from .group import run_group
from .launch import run_launch
from .maze import run_maze
from .quest import run_quest
from .rank import run_rank
from .recover import run_recover
from .sim import run_sim

TASK_REGISTRY: dict[str, Callable[..., object]] = {
    "launch": run_launch,
    "recover": run_recover,
    "rank": run_rank,
    "dig": run_dig,
    "activity": run_activity,
    "enhance": run_enhance,
    "exercise": run_exercise,
    "group": run_group,
    "quest": run_quest,
    "sim": run_sim,
    "daily": run_daily,
    "date": run_date,
    "maze": run_maze,
}

__all__ = ["TASK_REGISTRY"]
