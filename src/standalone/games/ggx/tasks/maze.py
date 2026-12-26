"""T19-T22 Maze navigation, floor routing, shop/upgrade ledger, and full loop runner."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from ....contracts import TaskStatus
from ..shared.task_base import PendingOperationError, TaskContext, TaskFrame, TaskRunResult
from ..shared.team import prepare_team
from .maze_shop import OreOrder, read_order


@dataclass
class AreaSelector:
    """The lobby arrows move one area. An unchanged number never warrants another tap."""
    target: int
    expected: int | None = None
    previous: int | None = None
    last_frame: int | None = None
    hits: int = 0
    earliest_ms: int | None = None

    def observe(self, frame: TaskFrame) -> str:
        ex = frame.extra
        if frame.page_tag != "maze_lobby" or frame.is_blank or ex.get("popup_blocking"):
            return "wait"
        if self.last_frame is not None and frame.frame_id <= self.last_frame:
            return "wait"
        self.last_frame = frame.frame_id
        current = ex.get("current_area", ex.get("area"))
        if type(current) is not int or not 1 <= current <= 200:
            self.hits = 0
            return "wait"
        now = ex.get("monotonic_ms")
        if self.expected is not None:
            if current == self.previous:
                self.hits = 0
                return "wait"
            if current != self.expected:
                return "mismatch"
            self.hits += 1
            if self.hits < 2 or (self.earliest_ms is not None and
                                 (type(now) is not int or now < self.earliest_ms)):
                return "wait"
            self.expected = None
        if self.target == 0 or current == self.target:
            return "ready"
        delta = 1 if current < self.target else -1
        self.previous, self.expected = current, current + delta
        self.hits = 0
        self.earliest_ms = now + 320 if type(now) is int else None
        return "right" if delta > 0 else "left"


def choose_floor_route(
    candidates: Sequence[dict[str, object]],
    *,
    hp_pct: int | None,
    hp_threshold: int,
) -> tuple[dict[str, object] | None, str]:
    """Select next route strictly from the current SELECT column (T20)."""
    valid = [
        c
        for c in candidates
        if c.get("in_select_col")
        and not c.get("disabled")
        and not c.get("broken_band")
        and str(c.get("name", "")).strip()
    ]
    if not valid:
        return None, "no_valid_route_candidate"

    # Single reliable route may proceed even when HP is unknown
    if len(valid) == 1:
        return valid[0], "single_reliable_route"

    if hp_pct is None:
        return None, "hp_unknown_multiple_routes_blocked"

    if hp_pct <= hp_threshold:
        rest = [c for c in valid if c.get("kind") == "rest" or "休息" in str(c.get("name", ""))]
        if rest:
            return rest[0], "low_hp_prefer_rest"

    return valid[0], "default_route_selected"


def run_maze(
    ctx: TaskContext,
    frames: Sequence[TaskFrame],
    *,
    area: int = 0,
    loop: int = 1,
    hp_threshold: int = 30,
    team: str = "default",
    exchange: Mapping[str, str] | None = None,
    auto_upgrade: bool = False,
) -> TaskRunResult:
    if type(area) is not int or not 0 <= area <= 200:
        return TaskRunResult("maze", TaskStatus.BLOCKED, f"invalid_area:{area}", tuple(ctx.actions), ctx.writes)
    if loop != -1 and loop <= 0:
        return TaskRunResult("maze", TaskStatus.BLOCKED, f"invalid_loop:{loop}", tuple(ctx.actions), ctx.writes)
    if not (0 <= hp_threshold <= 100):
        return TaskRunResult("maze", TaskStatus.BLOCKED, f"invalid_hp_threshold:{hp_threshold}", tuple(ctx.actions), ctx.writes)

    ex_map = dict(exchange or {})
    for disabled_key in ("disk", "unit"):
        if disabled_key in ex_map:
            return TaskRunResult("maze", TaskStatus.BLOCKED, f"disabled_exchange:{disabled_key}", tuple(ctx.actions), ctx.writes)

    rounds_completed = 0
    shop_spend = 0
    shop_items = 0
    shop_ops = 0
    upgrades_done = 0
    in_run = False
    upgrade_spend = 0
    pending_order: OreOrder | None = None
    submitted: set[str] = set()
    exit_sent = False
    pending_op = ""
    checkpoint = "start"
    selector = AreaSelector(area)

    for frame in frames:
        if ctx.cancelled():
            if pending_op:
                ctx.mark_unknown(pending_op, reason="cancelled_during_maze_shop")
                return TaskRunResult("maze", TaskStatus.UNKNOWN, "cancelled_during_maze_shop", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            return TaskRunResult(
                "maze",
                TaskStatus.STOPPED,
                "cancelled",
                tuple(ctx.actions),
                ctx.writes,
                details={"rounds_completed": rounds_completed, "checkpoint": checkpoint},
            )

        if frame.page_tag == "offline":
            if pending_op:
                ctx.mark_unknown(pending_op, reason="offline_during_maze_shop")
                return TaskRunResult("maze", TaskStatus.UNKNOWN, "offline_during_maze_shop", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            return TaskRunResult("maze", TaskStatus.OFFLINE, "offline", tuple(ctx.actions), ctx.writes, details={"checkpoint": checkpoint, "rounds_completed": rounds_completed})

        if pending_op and frame.page_tag != "maze_shop":
            if frame.page_tag in ("maze_lobby", "home", "maze_floor"):
                ctx.mark_unknown(pending_op, reason="shop_exit_without_receipt")
                return TaskRunResult("maze", TaskStatus.UNKNOWN, "shop_exit_without_receipt", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
            continue

        if frame.page_tag == "maze_lobby":
            exit_sent = False
            if frame.extra.get("mid_run_resume"):
                in_run = True
                checkpoint = str(frame.extra.get("resume_stage", "floor"))
                continue
            if in_run:
                if checkpoint == "start" and not frame.extra.get("round_complete"):
                    # The lobby can stay visible for several captures after START.
                    continue
                # Confirm exit from shop/floor back to maze lobby/home before counting round complete
                if frame.extra.get("round_failed") or frame.extra.get("aborted_by_button"):
                    in_run = False
                    continue
                rounds_completed += 1
                in_run = False
                checkpoint = "wrap"
                if loop != -1 and rounds_completed >= loop:
                    return TaskRunResult(
                        "maze",
                        TaskStatus.SUCCESS,
                        "maze_loops_completed",
                        tuple(ctx.actions),
                        ctx.writes,
                        business_confirmed=True,
                        details={"rounds_completed": rounds_completed, "shop_spend": shop_spend, "shop_items": shop_items, "shop_ops": shop_ops, "upgrades_done": upgrades_done, "upgrade_spend": upgrade_spend, "checkpoint": checkpoint},
                    )
            cur_area = frame.extra.get("current_area", frame.extra.get("area"))
            move = selector.observe(frame)
            if move == "mismatch":
                return TaskRunResult("maze", TaskStatus.BLOCKED, "maze_unexpected_area", tuple(ctx.actions), ctx.writes)
            if move == "wait":
                continue
            if move != "ready":
                ctx.emit(f"tap:maze_area_{move}")
                continue
            tr = prepare_team(ctx, frame, team, scope=str(cur_area))
            if tr.waiting:
                continue
            if not tr.ok:
                return TaskRunResult("maze", TaskStatus.BLOCKED, tr.reason, tuple(ctx.actions), ctx.writes)
            ctx.emit(f"tap:maze_start:{area or cur_area or 'current'}")
            in_run = True
            checkpoint = "start"
            continue

        if frame.page_tag == "maze_floor":
            checkpoint = "floor"
            in_run = True
            if frame.extra.get("select_moved") is False:
                return TaskRunResult("maze", TaskStatus.RECOGNITION, "select_marker_did_not_move", tuple(ctx.actions), ctx.writes, details={"checkpoint": checkpoint})
            route, r_reason = choose_floor_route(
                list(frame.extra.get("candidates", [])),
                hp_pct=frame.extra.get("hp_pct"),
                hp_threshold=hp_threshold,
            )
            if route is None:
                return TaskRunResult("maze", TaskStatus.RECOGNITION, r_reason, tuple(ctx.actions), ctx.writes, details={"checkpoint": checkpoint})
            ctx.emit(f"tap:maze_route:{route['name']}")
            continue

        if frame.page_tag == "maze_shop":
            checkpoint = "shop"
            in_run = True
            if frame.extra.get("discard_ore_confirm") and not pending_order:
                return TaskRunResult("maze", TaskStatus.BLOCKED, "ore_would_be_discarded", tuple(ctx.actions), ctx.writes)
            if exit_sent:
                continue
            if pending_order is not None:
                check = pending_order.verify(frame)
                if check == "wait":
                    continue
                if check == "unknown":
                    ctx.mark_unknown(pending_op, reason="ore_delta_mismatch")
                    return TaskRunResult("maze", TaskStatus.UNKNOWN, "ore_delta_mismatch", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
                cost, qty = pending_order.price, pending_order.qty
                ctx.confirm_spend(pending_op, actual_cost=cost, items_count=qty,
                                  post_evidence=f"bal={pending_order.balance-cost},after={pending_order.before+qty},qty={qty}")
                if pending_order.upgrade:
                    upgrades_done += qty
                    upgrade_spend += cost
                else:
                    shop_spend += cost
                    shop_items += qty
                    shop_ops += 1
                pending_op = ""
                pending_order = None
                # A receipt may still show the original (or now disabled) button.
                continue

            if frame.extra.get("purchase_unknown") or frame.extra.get("upgrade_unknown"):
                return TaskRunResult("maze", TaskStatus.UNKNOWN, "unresolved_shop_action", tuple(ctx.actions), ctx.writes)
            if frame.is_blank or frame.extra.get("popup_blocking"):
                continue
            try:
                order = read_order(frame, ex_map, auto_upgrade)
            except ValueError as exc:
                return TaskRunResult("maze", TaskStatus.BLOCKED, str(exc), tuple(ctx.actions), ctx.writes)
            if order is not None:
                kind = "maze_upgrade" if order.upgrade else "maze_shop"
                op_id = ctx.scoped_operation_id(kind, order.target, f"round_{rounds_completed+1}")
                if op_id in submitted:
                    continue
                try:
                    st = ctx.begin_spend(operation_id=op_id, task_kind=kind, target=order.target,
                                         expected_cost=order.price, pre_evidence=f"bal={order.balance},before={order.before},qty={order.qty}")
                except PendingOperationError as exc:
                    return TaskRunResult("maze", TaskStatus.UNKNOWN, str(exc), tuple(ctx.actions), ctx.writes, pending_operation_id=op_id)
                submitted.add(op_id)
                if st != "ALREADY_CONFIRMED":
                    pending_op, pending_order = op_id, order
                    ctx.emit(f"tap:maze_upgrade:{order.name}" if order.upgrade else f"tap:maze_buy:{order.target}")
                continue

            ctx.emit("tap:maze_shop_exit")
            exit_sent = True
            continue

        if frame.page_tag == "home" and in_run:
            if (checkpoint == "start" or frame.extra.get("mid_run_resume")) and not frame.extra.get("round_complete"):
                return TaskRunResult("maze", TaskStatus.UNKNOWN, "maze_no_round_evidence", tuple(ctx.actions), ctx.writes)
            if not frame.extra.get("round_failed") and not frame.extra.get("aborted_by_button"):
                rounds_completed += 1
                checkpoint = "wrap"
            in_run = False
            if loop != -1 and rounds_completed >= loop:
                return TaskRunResult(
                    "maze",
                    TaskStatus.SUCCESS,
                    "maze_loops_completed",
                    tuple(ctx.actions),
                    ctx.writes,
                    business_confirmed=True,
                    details={"rounds_completed": rounds_completed, "shop_spend": shop_spend, "shop_items": shop_items, "shop_ops": shop_ops, "upgrades_done": upgrades_done, "upgrade_spend": upgrade_spend, "checkpoint": checkpoint},
                )

    if pending_op:
        ctx.mark_unknown(pending_op, reason="maze_shop_pending_end")
        return TaskRunResult("maze", TaskStatus.UNKNOWN, "maze_shop_pending_end", tuple(ctx.actions), ctx.writes, pending_operation_id=pending_op)
    if rounds_completed > 0:
        return TaskRunResult(
            "maze",
            TaskStatus.SUCCESS,
            "maze_completed",
            tuple(ctx.actions),
            ctx.writes,
            business_confirmed=True,
            details={"rounds_completed": rounds_completed, "shop_spend": shop_spend, "shop_items": shop_items, "shop_ops": shop_ops, "upgrades_done": upgrades_done, "upgrade_spend": upgrade_spend, "checkpoint": checkpoint},
        )
    return TaskRunResult(
        "maze",
        TaskStatus.RECOGNITION,
        "maze_incomplete",
        tuple(ctx.actions),
        ctx.writes,
        details={"rounds_completed": rounds_completed, "shop_spend": shop_spend, "checkpoint": checkpoint},
    )
