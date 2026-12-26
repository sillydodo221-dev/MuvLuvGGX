"""T01 Game launch state machine (cold start, notice, region exact verify, login block)."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ....engine.policy import verify_region_exact
from ..shared.task_base import TaskContext, TaskFrame, TaskRunResult


def run_launch(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    region: str = "",
) -> TaskRunResult:
    target_kind, target_name = "", ""
    if region:
        if ":" not in region:
            return TaskRunResult("launch", TaskStatus.BLOCKED, f"invalid_region:{region}", tuple(ctx.actions), ctx.writes)
        target_kind, target_name = region.split(":", 1)

    region_verified = not bool(target_kind)
    region_switch_tried = False
    cold_started = False
    home_confirms = 0
    last_home_id: int | None = None

    for frame in frames:
        if ctx.cancelled():
            return TaskRunResult("launch", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)
        if frame.serial != ctx.serial:
            return TaskRunResult("launch", TaskStatus.BLOCKED, f"device_changed:{frame.serial}", tuple(ctx.actions), ctx.writes)

        # Login form requires manual operator sign-in -> immediate BLOCKED
        if frame.page_tag == "login_form" or frame.has_all("邮箱", "密码"):
            return TaskRunResult("launch", TaskStatus.BLOCKED, "manual_login_required", tuple(ctx.actions), ctx.writes)

        if frame.page_tag == "home":
            if not region_verified:
                return TaskRunResult("launch", TaskStatus.BLOCKED, "region_unverified_at_home", tuple(ctx.actions), ctx.writes)
            if frame.frame_id != last_home_id:
                home_confirms += 1
                last_home_id = frame.frame_id
            if home_confirms >= 2:
                return TaskRunResult(
                    "launch",
                    TaskStatus.SUCCESS,
                    "home_and_region_verified",
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    details={"region": region, "region_verified": region_verified},
                )
            continue
        home_confirms = 0

        if frame.page_tag == "stopped" and not cold_started:
            ctx.emit("lifecycle:stop_app")
            ctx.emit("lifecycle:start_app")
            cold_started = True
            continue

        if frame.page_tag == "notice" or frame.has_any("公告", "通知"):
            ctx.emit("tap:close_notice")
            continue

        if frame.page_tag == "reward" or frame.has_any("获得奖励"):
            ctx.emit("tap:dismiss_launch_reward")
            continue

        if frame.page_tag == "title" or frame.has_any("TOUCH TO START", "TAP TO START"):
            obs_kind = str(frame.extra.get("region_kind", ""))
            obs_name = str(frame.extra.get("region_name", ""))
            if target_kind:
                if verify_region_exact(obs_kind, obs_name, target_kind, target_name):
                    region_verified = True
                elif not region_switch_tried:
                    ctx.emit(f"tap:switch_region:{region}")
                    region_switch_tried = True
                    continue
                else:
                    return TaskRunResult(
                        "launch",
                        TaskStatus.BLOCKED,
                        f"region_mismatch_after_switch:{obs_kind}:{obs_name}",
                        tuple(ctx.actions),
                        ctx.writes,
                    )
            ctx.emit("tap:title_enter")
            continue

    return TaskRunResult("launch", TaskStatus.RECOGNITION, "launch_incomplete", tuple(ctx.actions), ctx.writes)
