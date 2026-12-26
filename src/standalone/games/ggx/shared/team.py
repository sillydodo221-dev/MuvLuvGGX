"""Shared auto-team preparation rules (T08)."""

from __future__ import annotations

from dataclasses import dataclass

from ..catalog import TEAM_MODES
from .popup import has_network_error
from .task_base import TaskContext, TaskFrame


@dataclass(frozen=True)
class TeamResult:
    ok: bool
    reason: str
    actions: tuple[str, ...] = ()
    waiting: bool = False


def prepare_team(ctx: TaskContext, frame: TaskFrame, mode: str, *, scope: str = "") -> TeamResult:
    """Validate and apply team formation strategy (`default` keeps current lineup)."""
    if mode not in TEAM_MODES:
        return TeamResult(False, f"invalid_team_mode:{mode}")
    if ctx.cancelled():
        return TeamResult(False, "cancelled")

    squad_count = frame.extra.get("squad_count")
    if squad_count == 0:
        return TeamResult(False, "empty_squad_blocked")

    if frame.is_blank or frame.extra.get("popup_blocking") or has_network_error(" ".join(frame.texts)):
        return TeamResult(False, "team_popup_still_open")

    if ctx.pending_team is not None:
        previous_scope, selected, sent_at = ctx.pending_team
        if (scope, mode) != (previous_scope, selected):
            return TeamResult(False, "team_context_changed")
        if frame.frame_id <= sent_at or frame.extra.get("team_verified") is not True:
            return TeamResult(False, "await_team_confirmation", waiting=True)
        if frame.extra.get("team_mode") != selected:
            return TeamResult(False, "team_mode_mismatch")
        ctx.pending_team = None
        return TeamResult(True, "team_confirmed")

    if not frame.extra.get("team_verified", True):
        return TeamResult(False, "team_not_verified")

    if mode == "default":
        return TeamResult(True, "keep_current_team")

    if frame.extra.get("team_verified") is True and frame.extra.get("team_mode") == mode:
        return TeamResult(True, "team_already_verified")
    action = f"tap:team_{mode}" if mode.startswith("preset_") else f"tap:auto_team_{mode}"
    if not ctx.emit(action):
        return TeamResult(False, "cancelled")
    ctx.pending_team = (scope, mode, frame.frame_id)
    return TeamResult(False, "await_team_confirmation", (action,), waiting=True)
