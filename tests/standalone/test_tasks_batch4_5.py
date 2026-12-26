"""Multi-frame replay tests for T15-T22 (daily, date, maze) and full 13-task registry."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.ledger import LedgerStore
from standalone.contracts import TaskStatus
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame, TaskRunResult
from standalone.games.ggx.tasks import TASK_REGISTRY
from standalone.games.ggx.tasks.daily import run_daily
from standalone.games.ggx.tasks.date import run_date, select_date_target
from standalone.games.ggx.tasks.maze import choose_floor_route, run_maze


class TasksBatch4And5Tests(unittest.TestCase):
    def test_registry_has_all_13_tasks(self) -> None:
        self.assertEqual(len(TASK_REGISTRY), 13)
        self.assertEqual(
            set(TASK_REGISTRY.keys()),
            {"launch", "recover", "rank", "dig", "activity", "enhance", "exercise", "group", "quest", "sim", "daily", "date", "maze"},
        )

    def test_t15_t16_daily_tabs_and_child_no_paid_inheritance(self) -> None:
        seen_caps = []

        def fake_child(name: str, cctx: TaskContext) -> TaskRunResult:
            seen_caps.append((name, cctx.granted_capabilities))
            return TaskRunResult(name, TaskStatus.SUCCESS, "child_ok", (f"child:{name}",), 1, business_confirmed=True)

        parent_ctx = TaskContext(granted_capabilities=frozenset({"dig.rapid"}))
        res = run_daily(
            parent_ctx,
            [
                TaskFrame(1, page_tag="daily_tab", extra={"tab": "daily", "pink_claim_enabled": True, "pending_child": "gacha"}),
                TaskFrame(2, page_tag="reward", texts=("获得了以下奖励",)),
                TaskFrame(3, page_tag="daily_tab", extra={"tab": "daily", "pink_claim_enabled": False}),
                TaskFrame(4, page_tag="daily_tab", extra={"tab": "weekly", "pink_claim_enabled": False, "pending_child": "dig_normal"}),
                TaskFrame(5, page_tag="daily_tab", extra={"tab": "achievement", "pink_claim_enabled": True}),
                TaskFrame(6, page_tag="reward", texts=("获得了以下奖励",)),
                TaskFrame(7, page_tag="daily_tab", extra={"tab": "achievement", "pink_claim_enabled": False}),
            ],
            allow_children=("dig_normal",),
            child_runner=fake_child,
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)
        # gacha skipped; dig_normal received EMPTY paid capabilities
        self.assertEqual(seen_caps, [("dig_normal", frozenset())])
        self.assertEqual(res.details["tabs"], {"daily": "claimed", "weekly": "nothing_to_claim", "achievement": "claimed"})

    def test_t17_t18_date_preferred_no_fallback_tweety_and_beta(self) -> None:
        cands = [{"name": "鉴纯夏", "pink_heart": False, "campus": "A"}, {"name": "御剑冥夜", "pink_heart": True, "campus": "B"}]
        # Preferred absent & allow_fallback=False -> refuses silent swap
        self.assertEqual(select_date_target(cands, preferred_slots=("桃园梅露",), allow_fallback=False)[0], None)
        # Auto mode prefers pink heart deterministically
        self.assertEqual(select_date_target(cands, preferred_slots=(), seed=7)[0], "御剑冥夜")

        res = run_date(
            TaskContext(),
            [
                TaskFrame(1, page_tag="date_campus", extra={"remaining": 2, "candidates": cands}),
                TaskFrame(2, page_tag="date_confirm", extra={"character": "鉴纯夏"}),
                TaskFrame(3, page_tag="date_story"),
                TaskFrame(4, page_tag="date_settle", extra={"character": "鉴纯夏", "remaining_after": 1}),
                TaskFrame(5, page_tag="tweety_reply"),
                TaskFrame(6, page_tag="tweety_browse"),
            ],
            times=1,
            characters=("鉴纯夏",),
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)
        self.assertTrue(res.details["beta"])
        self.assertEqual(res.details["completed"], ["鉴纯夏"])
        self.assertEqual(res.details["tweety"], ["reply", "browse"])

    def test_t19_t22_maze_hp_threshold_shop_ledger_and_loops(self) -> None:
        cands = [
            {"name": "战斗", "kind": "battle", "in_select_col": True},
            {"name": "休息", "kind": "rest", "in_select_col": True},
            {"name": "邻列休息", "kind": "rest", "in_select_col": False},
        ]
        self.assertEqual(choose_floor_route(cands, hp_pct=29, hp_threshold=30)[0]["name"], "休息")
        self.assertEqual(choose_floor_route(cands, hp_pct=30, hp_threshold=30)[0]["name"], "休息")
        self.assertEqual(choose_floor_route(cands, hp_pct=31, hp_threshold=30)[0]["name"], "战斗")
        self.assertIsNone(choose_floor_route(cands, hp_pct=None, hp_threshold=30)[0])
        # Single reliable route allowed when HP unknown
        self.assertIsNotNone(choose_floor_route([cands[0]], hp_pct=None, hp_threshold=30)[0])

        # Area mismatch blocks start (move one area toward 50 instead of starting at 40)
        r_area = run_maze(TaskContext(), [TaskFrame(1, page_tag="maze_lobby", extra={"current_area": 40})], area=50, loop=1)
        self.assertNotIn("tap:maze_start:50", r_area.actions)
        self.assertIn("tap:maze_area_right", r_area.actions)

        # Disabled disk/unit rejected
        self.assertEqual(run_maze(TaskContext(), [], exchange={"disk": "勇猛"}).status, TaskStatus.BLOCKED)

        # Shop multi-item purchase ledger + round completion only after exit to lobby
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "live.sqlite3"
            with LedgerStore(db, mode="live") as store:
                ctx = TaskContext(ledger=store)
                res = run_maze(
                    ctx,
                    [
                        TaskFrame(1, page_tag="maze_lobby", extra={"current_area": 50}),
                        TaskFrame(2, page_tag="maze_floor", extra={"hp_pct": 80, "candidates": [cands[0]]}),
                        TaskFrame(3, page_tag="maze_shop", extra={"balance": 500, "currency": "龙宫矿", "exchange_item": {"slot": "report1", "name": "勇猛", "qty": 3, "total_price": 60, "action": "购买", "owned": 7, "remaining": 14, "enabled": True, "ocr_ok": True}}),
                        TaskFrame(4, page_tag="maze_shop", extra={"balance": 440, "exchange_item": {"slot": "report1", "name": "勇猛", "owned": 10, "remaining": 11, "ocr_ok": True}, "upgrade_available": True}),
                        TaskFrame(5, page_tag="maze_lobby", extra={"current_area": 50}),
                    ],
                    area=50,
                    loop=1,
                    exchange={"report1": "勇猛"},
                    auto_upgrade=False,  # separate from exchange!
                )
                self.assertEqual(res.status, TaskStatus.SUCCESS)
                self.assertEqual(res.details["rounds_completed"], 1)
                self.assertEqual(res.details["shop_ops"], 1)
                self.assertEqual(res.details["shop_items"], 3)
                self.assertEqual(res.details["shop_spend"], 60)
                self.assertEqual(res.details["upgrades_done"], 0)
                rec = store.get(ctx.scoped_operation_id("maze_shop", "report1:勇猛", "round_1"))
                self.assertEqual(rec.items_count, 3)
                self.assertEqual(rec.actual_cost, 60)

        # Unknown shop purchase blocks auto_upgrade too
        r_unk = run_maze(
            TaskContext(),
            [
                TaskFrame(1, page_tag="maze_shop", extra={"balance": 500, "currency": "龙宫矿", "exchange_item": {"slot": "report1", "name": "勇猛", "qty": 1, "total_price": 20, "action": "购买", "owned": 7, "remaining": 14, "enabled": True, "ocr_ok": True}}),
                TaskFrame(2, page_tag="maze_shop", extra={"purchase_unknown": True, "upgrade_available": True}),
            ],
            exchange={"report1": "勇猛"},
            auto_upgrade=True,
        )
        self.assertEqual(r_unk.status, TaskStatus.UNKNOWN)
        self.assertFalse(any(a.startswith("tap:maze_upgrade") for a in r_unk.actions))


if __name__ == "__main__":
    unittest.main(verbosity=2)
