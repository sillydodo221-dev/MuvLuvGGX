"""T15 Three-tab daily claim & T16 allowed-children work with zero diamond inheritance."""

from __future__ import annotations

from typing import Callable, Sequence

from ....contracts import TaskStatus
from ..shared.task_base import TaskContext, TaskFrame, TaskRunResult

CLAIM_TABS = ("daily", "weekly", "achievement")
ALLOWED_DAILY_CHILDREN = frozenset({"sim_main", "dig_normal", "activity", "enhance"})
FORBIDDEN_DAILY_CHILDREN = frozenset({"gacha", "date", "shop", "module_enhance"})


def run_daily(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    allow_children: Sequence[str] = (),
    child_runner: Callable[[str, TaskContext], TaskRunResult] | None = None,
) -> TaskRunResult:
    allowed = [c for c in allow_children if c in ALLOWED_DAILY_CHILDREN]
    tab_results: dict[str, str] = {}
    children_done: list[str] = []
    children_ran: set[str] = set()
    rounds = 0
    pending_tab = ""
    sent_frame = -1
    dismissed = False

    for frame in frames:
        if pending_tab and (ctx.cancelled() or frame.page_tag == "offline"):
            return TaskRunResult("daily", TaskStatus.UNKNOWN, "daily_claim_interrupted", tuple(ctx.actions), ctx.writes)
        if ctx.cancelled():
            return TaskRunResult("daily", TaskStatus.STOPPED, "cancelled", tuple(ctx.actions), ctx.writes)
        if frame.page_tag == "offline":
            return TaskRunResult("daily", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes)

        if frame.is_blank or frame.extra.get("popup_blocking") or frame.frame_id <= sent_frame:
            continue
        if frame.page_tag == "reward":
            if pending_tab and not dismissed and frame.has_any("获得了以下奖励", "获得奖励"):
                ctx.emit("tap:daily_dismiss_reward")
                dismissed = True
                sent_frame = frame.frame_id
            continue

        if frame.page_tag == "daily_tab":
            tab = str(frame.extra.get("tab", ""))
            if tab not in CLAIM_TABS:
                return TaskRunResult("daily", TaskStatus.RECOGNITION, f"unknown_daily_tab:{tab}", tuple(ctx.actions), ctx.writes)
            enabled = frame.extra.get("pink_claim_enabled")
            if type(enabled) is not bool:
                continue
            if pending_tab:
                if tab != pending_tab:
                    return TaskRunResult("daily", TaskStatus.UNKNOWN, "daily_tab_changed_before_receipt", tuple(ctx.actions), ctx.writes)
                if enabled or not (dismissed or frame.extra.get("claim_verified")):
                    continue
                tab_results[tab] = "claimed"
                pending_tab = ""
            elif tab not in tab_results:
                if enabled:
                    ctx.emit(f"tap:daily_claim:{tab}")
                    pending_tab, sent_frame, dismissed = tab, frame.frame_id, False
                    continue
                else:
                    tab_results[tab] = "nothing_to_claim"
            # Optional allowed child backfill (max 5 rounds, NEVER inherits paid/diamond caps!)
            pending_child = str(frame.extra.get("pending_child", ""))
            if pending_child and rounds < 5:
                if pending_child in FORBIDDEN_DAILY_CHILDREN or pending_child not in allowed:
                    continue
                if pending_child in children_ran:
                    continue
                if child_runner is None:
                    continue
                rounds += 1
                # Strip paid/diamond capabilities when spawning child context
                child_ctx = TaskContext(
                    run_id=ctx.run_id,
                    item_id=f"{ctx.item_id}:{pending_child}",
                    serial=ctx.serial,
                    region=ctx.region,
                    anon_account_id=ctx.anon_account_id,
                    period_key=ctx.period_key,
                    ledger=ctx.ledger,
                    cancel_token=ctx.cancel_token,
                    granted_capabilities=frozenset(),  # zero paid inheritance
                )
                child_res = child_runner(pending_child, child_ctx)
                ctx.actions.extend(child_ctx.actions)
                ctx.writes += child_ctx.writes
                children_ran.add(pending_child)
                if child_res.status in (TaskStatus.UNKNOWN, TaskStatus.BLOCKED, TaskStatus.RECOVERY, TaskStatus.OFFLINE, TaskStatus.RECOGNITION):
                    return TaskRunResult(
                        "daily",
                        child_res.status,
                        f"child_failed:{pending_child}:{child_res.reason}",
                        tuple(ctx.actions),
                        ctx.writes,
                        pending_operation_id=child_res.pending_operation_id,
                        details={"tabs": tab_results, "children_done": children_done},
                    )
                children_done.append(pending_child)

    if pending_tab:
        return TaskRunResult("daily", TaskStatus.UNKNOWN, "daily_receipt_missing", tuple(ctx.actions), ctx.writes)
    if not tab_results:
        return TaskRunResult("daily", TaskStatus.RECOGNITION, "daily_tabs_not_recognized", tuple(ctx.actions), ctx.writes)

    missing_tabs = [t for t in CLAIM_TABS if t not in tab_results]
    if missing_tabs:
        return TaskRunResult(
            "daily",
            TaskStatus.RECOGNITION,
            "daily_tabs_incomplete",
            tuple(ctx.actions),
            ctx.writes,
            business_confirmed=False,
            details={"tabs": tab_results, "missing_tabs": missing_tabs, "children_done": children_done, "rounds": rounds},
        )

    return TaskRunResult(
        "daily",
        TaskStatus.SUCCESS,
        "daily_completed",
        tuple(ctx.actions),
        ctx.writes,
        business_confirmed=True,
        details={"tabs": tab_results, "missing_tabs": [], "children_done": children_done, "rounds": rounds},
    )
