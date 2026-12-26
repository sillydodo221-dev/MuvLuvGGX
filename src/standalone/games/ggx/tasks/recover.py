"""T02 Explicit disconnect/freeze recovery task using K08 RecoveryCoordinator."""

from __future__ import annotations

from typing import Sequence

from ....contracts import TaskStatus
from ....engine.recovery import GuardMonitor, RecoveryCoordinator
from ..shared.task_base import TaskContext, TaskFrame, TaskRunResult


def run_recover(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    mode: str = "wait",
    timeout_s: int = 180,
    allowed_maze_checkpoint: str = "",
) -> TaskRunResult:
    if not frames:
        return TaskRunResult("recover", TaskStatus.RECOGNITION, "no_frames", tuple(ctx.actions), ctx.writes)

    monitor = GuardMonitor(load_timeout_ms=25_000, stuck_timeout_ms=25_000)
    restarts = 0
    emu_launches = 0

    def _restart(serial: str) -> bool:
        nonlocal restarts
        restarts += 1
        ctx.emit(f"lifecycle:restart_app:{serial}")
        return True

    coord = RecoveryCoordinator(
        mode=mode,
        bound_serial=ctx.serial,
        max_retries=1,  # recover itself never retries recursively
        timeout_ms=timeout_s * 1000,
        cancel_token=ctx.cancel_token,
        wait_probe_fn=lambda: any(f.page_tag == "home" or (allowed_maze_checkpoint and f.page_tag == allowed_maze_checkpoint) for f in frames),
        restart_app_fn=_restart,
    )

    last_home_id: int | None = None
    home_confirms = 0
    for frame in frames:
        if ctx.cancelled():
            return TaskRunResult("recover", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)
        if frame.page_tag == "login_form":
            return TaskRunResult("recover", TaskStatus.BLOCKED, "login_blocked", tuple(ctx.actions), ctx.writes)
        if frame.page_tag == "home":
            if frame.frame_id != last_home_id:
                home_confirms += 1
                last_home_id = frame.frame_id
            if home_confirms >= 2:
                return TaskRunResult(
                    "recover",
                    TaskStatus.SUCCESS,
                    "home_recovered",
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    details={"mode": mode, "restarts": restarts, "emulator_launches": emu_launches},
                )
            continue
        if allowed_maze_checkpoint and frame.page_tag == allowed_maze_checkpoint:
            return TaskRunResult(
                "recover",
                TaskStatus.SUCCESS,
                f"maze_checkpoint_recovered:{allowed_maze_checkpoint}",
                tuple(ctx.actions),
                ctx.writes,
                business_confirmed=True,
                details={"mode": mode, "restarts": restarts},
            )
        home_confirms = 0
        if frame.page_tag in ("offline", "blank", "loading_timeout", "stuck", "wrong_foreground", "date_change"):
            rep = monitor.inspect(
                now_ms=int(frame.extra.get("now_ms", 0)),
                online=(frame.page_tag != "offline"),
                foreground_ok=(frame.page_tag != "wrong_foreground"),
                network_error=(frame.page_tag == "offline"),
                is_loading=(frame.page_tag in ("blank", "loading_timeout")),
                state_key=frame.page_tag,
            )
            out = coord.recover(rep)
            if not out.ok:
                return TaskRunResult(
                    "recover",
                    out.status,
                    out.reason,
                    tuple(ctx.actions),
                    ctx.writes,
                    details={"mode": mode, "restarts": restarts, "emulator_launches": emu_launches},
                )
            if mode == "wait":
                return TaskRunResult(
                    "recover",
                    TaskStatus.SUCCESS,
                    out.reason,
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    details={"mode": mode, "restarts": 0, "emulator_launches": 0},
                )

    return TaskRunResult("recover", TaskStatus.RECOVERY, "recover_no_evidence", tuple(ctx.actions), ctx.writes, details={"mode": mode, "restarts": restarts})
