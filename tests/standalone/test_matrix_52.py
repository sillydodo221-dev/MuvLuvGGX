"""R03 prep: 52-scenario offline coverage matrix (4 scenarios x 13 GGX tasks)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.contracts import TaskStatus
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.tasks import TASK_REGISTRY

EXPECTED_TASKS: tuple[str, ...] = (
    "launch",
    "recover",
    "rank",
    "dig",
    "activity",
    "enhance",
    "exercise",
    "group",
    "quest",
    "sim",
    "daily",
    "date",
    "maze",
)


def _cancelled_ctx() -> TaskContext:
    ctx = TaskContext()
    ctx.cancel_token.cancel("matrix_cancel")
    return ctx


class TaskMatrix52Tests(unittest.TestCase):
    """4 scenarios (normal, skip_or_budget, offline_or_unknown, cancel) x 13 tasks = 52 assertions."""

    def test_registry_matches_13_expected_tasks(self) -> None:
        self.assertEqual(set(TASK_REGISTRY.keys()), set(EXPECTED_TASKS))
        self.assertEqual(len(TASK_REGISTRY), 13)

    # --- 1. launch ---
    def test_01_launch_normal(self) -> None:
        res = TASK_REGISTRY["launch"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="stopped"),
                TaskFrame(2, page_tag="title", extra={"region_kind": "server", "region_name": "Asia"}),
                TaskFrame(3, page_tag="home"),
                TaskFrame(4, page_tag="home"),
            ],
            region="server:Asia",
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_02_launch_blocked_login(self) -> None:
        res = TASK_REGISTRY["launch"](TaskContext(), [TaskFrame(1, page_tag="login_form")])
        self.assertEqual(res.status, TaskStatus.BLOCKED)

    def test_03_launch_incomplete_recognition(self) -> None:
        res = TASK_REGISTRY["launch"](TaskContext(), [TaskFrame(1, page_tag="unknown")])
        self.assertEqual(res.status, TaskStatus.RECOGNITION)

    def test_04_launch_cancel(self) -> None:
        res = TASK_REGISTRY["launch"](_cancelled_ctx(), [TaskFrame(1, page_tag="stopped")])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 2. recover ---
    def test_05_recover_normal(self) -> None:
        res = TASK_REGISTRY["recover"](
            TaskContext(),
            [TaskFrame(1, page_tag="offline"), TaskFrame(2, page_tag="home"), TaskFrame(3, page_tag="home")],
            mode="wait",
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_06_recover_blocked_login(self) -> None:
        res = TASK_REGISTRY["recover"](TaskContext(), [TaskFrame(1, page_tag="login_form")])
        self.assertEqual(res.status, TaskStatus.BLOCKED)

    def test_07_recover_incomplete_unknown_or_recognition(self) -> None:
        res = TASK_REGISTRY["recover"](TaskContext(), [TaskFrame(1, page_tag="offline")], mode="wait")
        self.assertEqual(res.status, TaskStatus.RECOVERY)

    def test_08_recover_cancel(self) -> None:
        res = TASK_REGISTRY["recover"](_cancelled_ctx(), [TaskFrame(1, page_tag="offline")])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 3. rank ---
    def test_09_rank_normal(self) -> None:
        res = TASK_REGISTRY["rank"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="level_list", texts=("主线关卡", "排行榜")),
                TaskFrame(2, page_tag="rank_page", texts=("批量领取",)),
                TaskFrame(3, page_tag="reward"),
                TaskFrame(4, page_tag="home"),
                TaskFrame(5, page_tag="home"),
            ],
            allow_template=False,
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_10_rank_skip_already_claimed(self) -> None:
        res = TASK_REGISTRY["rank"](TaskContext(), [TaskFrame(1, page_tag="rank_page", extra={"already_claimed": True})])
        self.assertEqual(res.status, TaskStatus.SKIPPED)

    def test_11_rank_offline_unknown(self) -> None:
        res = TASK_REGISTRY["rank"](
            TaskContext(),
            [TaskFrame(1, page_tag="rank_page", texts=("批量领取",)), TaskFrame(2, page_tag="offline")],
        )
        self.assertEqual(res.status, TaskStatus.UNKNOWN)

    def test_12_rank_cancel(self) -> None:
        res = TASK_REGISTRY["rank"](_cancelled_ctx(), [TaskFrame(1, page_tag="rank_page", texts=("批量领取",))])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 4. dig ---
    def test_13_dig_normal(self) -> None:
        res = TASK_REGISTRY["dig"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="home", templates=("home_dig_cart.png",)),
                TaskFrame(2, page_tag="dig_panel", extra={"normal_claimable": True}),
                TaskFrame(3, page_tag="dig_panel", extra={"normal_claimable": False, "close_ok": True}),
            ],
            rapid=False,
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_14_dig_budget(self) -> None:
        res = TASK_REGISTRY["dig"](
            TaskContext(),
            [TaskFrame(1, page_tag="dig_panel", extra={"normal_claimable": False, "remaining": 3, "diamond_cost": 50})],
            rapid=True,
            times=1,
            max_diamonds=0,
        )
        self.assertEqual(res.status, TaskStatus.BUDGET)

    def test_15_dig_offline_unknown(self) -> None:
        res = TASK_REGISTRY["dig"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="dig_panel", extra={"normal_claimable": False, "remaining": 2, "diamond_cost": 50}),
                TaskFrame(2, page_tag="dig_rapid_confirm", extra={"diamond_cost": 50}),
                TaskFrame(3, page_tag="offline"),
            ],
            rapid=True,
            times=1,
            max_diamonds=50,
        )
        self.assertEqual(res.status, TaskStatus.UNKNOWN)

    def test_16_dig_cancel(self) -> None:
        res = TASK_REGISTRY["dig"](_cancelled_ctx(), [TaskFrame(1, page_tag="home")])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 5. activity ---
    def test_17_activity_normal(self) -> None:
        res = TASK_REGISTRY["activity"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="activity_panel", extra={"claimable": True, "dispatch_remaining": 1, "dispatch_enabled": True}),
                TaskFrame(2, page_tag="activity_panel", extra={"claimable": False, "dispatch_remaining": 1, "dispatch_enabled": True}),
                TaskFrame(3, page_tag="activity_confirm", extra={"is_activity_confirm": True}),
            ],
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_18_activity_skip(self) -> None:
        res = TASK_REGISTRY["activity"](
            TaskContext(),
            [TaskFrame(1, page_tag="activity_panel", extra={"claimable": False, "dispatch_remaining": 0})],
        )
        self.assertEqual(res.status, TaskStatus.SKIPPED)

    def test_19_activity_offline_unknown(self) -> None:
        res = TASK_REGISTRY["activity"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="activity_panel", extra={"dispatch_remaining": 1, "dispatch_enabled": True}),
                TaskFrame(2, page_tag="offline"),
            ],
        )
        self.assertIn(res.status, (TaskStatus.UNKNOWN, TaskStatus.RECOGNITION, TaskStatus.BLOCKED))

    def test_20_activity_cancel(self) -> None:
        res = TASK_REGISTRY["activity"](_cancelled_ctx(), [TaskFrame(1, page_tag="activity_panel")])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 6. enhance ---
    def test_21_enhance_normal(self) -> None:
        res = TASK_REGISTRY["enhance"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="level_link", extra={"level": 75, "button_enabled": True}),
                TaskFrame(2, page_tag="level_link", extra={"level": 76, "button_enabled": True}),
            ],
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_22_enhance_skip(self) -> None:
        res = TASK_REGISTRY["enhance"](
            TaskContext(),
            [TaskFrame(1, page_tag="level_link", extra={"button_enabled": False, "missing_materials": True})],
        )
        self.assertEqual(res.status, TaskStatus.SKIPPED)

    def test_23_enhance_unknown(self) -> None:
        res = TASK_REGISTRY["enhance"](
            TaskContext(),
            [TaskFrame(1, page_tag="level_link", extra={"level": 75, "button_enabled": True})],
        )
        self.assertEqual(res.status, TaskStatus.UNKNOWN)

    def test_24_enhance_cancel(self) -> None:
        res = TASK_REGISTRY["enhance"](_cancelled_ctx(), [TaskFrame(1, page_tag="level_link")])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 7. exercise ---
    def test_25_exercise_normal(self) -> None:
        res = TASK_REGISTRY["exercise"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="exercise_prep", extra={"remaining": 5}),
                TaskFrame(2, page_tag="battle", extra={"skip_visible": True}),
                TaskFrame(3, page_tag="battle_result", texts=("VICTORY",)),
                TaskFrame(4, page_tag="exercise_prep", extra={"remaining": 0}),
            ],
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_26_exercise_skip_zero(self) -> None:
        res = TASK_REGISTRY["exercise"](TaskContext(), [TaskFrame(1, page_tag="exercise_prep", extra={"remaining": 0})])
        self.assertEqual(res.status, TaskStatus.SKIPPED)

    def test_27_exercise_unknown_stuck_remaining(self) -> None:
        res = TASK_REGISTRY["exercise"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="exercise_prep", extra={"remaining": 3}),
                TaskFrame(2, page_tag="exercise_prep", extra={"remaining": 3}),
            ],
        )
        self.assertEqual(res.status, TaskStatus.UNKNOWN)

    def test_28_exercise_cancel(self) -> None:
        res = TASK_REGISTRY["exercise"](_cancelled_ctx(), [TaskFrame(1, page_tag="exercise_prep", extra={"remaining": 5})])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 8. group ---
    def test_29_group_normal(self) -> None:
        res = TASK_REGISTRY["group"](
            TaskContext(),
            [TaskFrame(1, page_tag="group_reward", extra={"claimable": True})],
            branches=(),
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_30_group_skip_no_remaining(self) -> None:
        res = TASK_REGISTRY["group"](
            TaskContext(),
            [TaskFrame(1, page_tag="group_stage", extra={"branch": "rescue", "remaining": 0})],
            branches=("rescue",),
        )
        self.assertIn(res.status, (TaskStatus.SKIPPED, TaskStatus.SUCCESS))

    def test_31_group_unknown_offline(self) -> None:
        res = TASK_REGISTRY["group"](
            TaskContext(),
            [TaskFrame(1, page_tag="group_stage", extra={"branch": "first", "remaining": 3}), TaskFrame(2, page_tag="offline")],
            branches=("first",),
        )
        self.assertEqual(res.status, TaskStatus.OFFLINE)

    def test_32_group_cancel(self) -> None:
        res = TASK_REGISTRY["group"](_cancelled_ctx(), [TaskFrame(1, page_tag="group_reward", extra={"claimable": True})])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 9. quest ---
    def test_33_quest_normal(self) -> None:
        res = TASK_REGISTRY["quest"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="quest_prep", extra={"stage": "4-19", "expected_stage": "4-19"}),
                TaskFrame(2, page_tag="battle_result", texts=("VICTORY",), extra={"next_stage": "4-20"}),
            ],
            times=1,
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)
        self.assertEqual(res.details.get("advanced"), 1)
        # Victory WITHOUT next-stage proof must NOT claim advancement (B09)
        res_no_proof = TASK_REGISTRY["quest"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="quest_prep", extra={"stage": "4-19", "expected_stage": "4-19"}),
                TaskFrame(2, page_tag="battle_result", texts=("VICTORY",)),
            ],
            times=1,
        )
        self.assertEqual(res_no_proof.status, TaskStatus.RECOGNITION)
        self.assertEqual(res_no_proof.reason, "quest_victory_no_advance_proof")
        self.assertEqual(res_no_proof.details.get("advanced"), 0)

    def test_34_quest_repeated_prep_sends_once(self) -> None:
        res = TASK_REGISTRY["quest"](
            TaskContext(),
            [TaskFrame(n, page_tag="quest_prep", extra={"stage": "4-19"}) for n in (1, 2)],
        )
        self.assertEqual(res.status, TaskStatus.UNKNOWN)
        self.assertEqual(res.actions.count("tap:quest_sortie:4-19"), 1)

    def test_35_quest_unknown_wrong_stage(self) -> None:
        res = TASK_REGISTRY["quest"](
            TaskContext(),
            [TaskFrame(1, page_tag="quest_prep", extra={"stage": "4-18", "expected_stage": "4-19"})],
        )
        self.assertEqual(res.status, TaskStatus.BLOCKED)

    def test_36_quest_cancel(self) -> None:
        res = TASK_REGISTRY["quest"](_cancelled_ctx(), [TaskFrame(1, page_tag="quest_prep")])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 10. sim ---
    def test_37_sim_normal(self) -> None:
        res = TASK_REGISTRY["sim"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="sim_branch_list", extra={"branches": {"main": {"remaining": 1}}}),
                TaskFrame(2, page_tag="sim_prep", extra={"remaining": 1}),
                TaskFrame(3, page_tag="battle_result", texts=("VICTORY",), extra={"quota_decreased": True}),
            ],
            branches=("main",),
            main_limit=1,
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_38_sim_skip_empty(self) -> None:
        res = TASK_REGISTRY["sim"](TaskContext(), [], branches=())
        self.assertEqual(res.status, TaskStatus.SKIPPED)

    def test_39_sim_unknown_quota_without_victory(self) -> None:
        res = TASK_REGISTRY["sim"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="sim_branch_list", extra={"branches": {"main": {"remaining": 1}}}),
                TaskFrame(2, page_tag="sim_prep", extra={"remaining": 1}),
                TaskFrame(3, page_tag="battle_result", texts=("战斗报告",), extra={"quota_decreased": True}),
            ],
            branches=("main",),
            main_limit=1,
        )
        self.assertEqual(res.details["wins"]["main"], 0)
        self.assertEqual(res.details["consumed_only"]["main"], 1)

    def test_40_sim_cancel(self) -> None:
        res = TASK_REGISTRY["sim"](_cancelled_ctx(), [TaskFrame(1, page_tag="sim_branch_list")], branches=("main",))
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 11. daily ---
    def test_41_daily_normal(self) -> None:
        res = TASK_REGISTRY["daily"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="daily_tab", extra={"tab": "daily", "pink_claim_enabled": True}),
                TaskFrame(2, page_tag="reward", texts=("获得了以下奖励",)),
                TaskFrame(3, page_tag="daily_tab", extra={"tab": "daily", "pink_claim_enabled": False}),
                TaskFrame(4, page_tag="daily_tab", extra={"tab": "weekly", "pink_claim_enabled": False}),
                TaskFrame(5, page_tag="daily_tab", extra={"tab": "achievement", "pink_claim_enabled": True}),
                TaskFrame(6, page_tag="reward", texts=("获得了以下奖励",)),
                TaskFrame(7, page_tag="daily_tab", extra={"tab": "achievement", "pink_claim_enabled": False}),
            ],
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_42_daily_skip_nothing_to_claim(self) -> None:
        res = TASK_REGISTRY["daily"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="daily_tab", extra={"tab": "daily", "pink_claim_enabled": False}),
                TaskFrame(2, page_tag="daily_tab", extra={"tab": "weekly", "pink_claim_enabled": False}),
                TaskFrame(3, page_tag="daily_tab", extra={"tab": "achievement", "pink_claim_enabled": False}),
            ],
        )
        self.assertIn(res.status, (TaskStatus.SKIPPED, TaskStatus.SUCCESS))

    def test_43_daily_unknown_offline(self) -> None:
        res = TASK_REGISTRY["daily"](TaskContext(), [TaskFrame(1, page_tag="offline")])
        self.assertEqual(res.status, TaskStatus.OFFLINE)

    def test_44_daily_cancel(self) -> None:
        res = TASK_REGISTRY["daily"](_cancelled_ctx(), [TaskFrame(1, page_tag="daily_tab")])
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 12. date ---
    def test_45_date_normal(self) -> None:
        cands = [{"name": "鉴纯夏", "pink_heart": False, "campus": "A"}]
        res = TASK_REGISTRY["date"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="date_campus", extra={"remaining": 1, "candidates": cands}),
                TaskFrame(2, page_tag="date_confirm", extra={"character": "鉴纯夏"}),
                TaskFrame(3, page_tag="date_story"),
                TaskFrame(4, page_tag="date_settle", extra={"character": "鉴纯夏", "remaining_after": 0}),
            ],
            times=1,
            characters=("鉴纯夏",),
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_46_date_skip_no_remaining(self) -> None:
        res = TASK_REGISTRY["date"](
            TaskContext(),
            [TaskFrame(1, page_tag="date_campus", extra={"remaining": 0, "candidates": []})],
            times=1,
        )
        self.assertIn(res.status, (TaskStatus.SKIPPED, TaskStatus.BUDGET))

    def test_47_date_unknown_offline(self) -> None:
        res = TASK_REGISTRY["date"](TaskContext(), [TaskFrame(1, page_tag="offline")], times=1)
        self.assertEqual(res.status, TaskStatus.OFFLINE)

    def test_48_date_cancel(self) -> None:
        res = TASK_REGISTRY["date"](_cancelled_ctx(), [TaskFrame(1, page_tag="date_campus")], times=1)
        self.assertEqual(res.status, TaskStatus.STOPPED)

    # --- 13. maze ---
    def test_49_maze_normal(self) -> None:
        cands = [{"name": "战斗", "kind": "battle", "in_select_col": True}]
        res = TASK_REGISTRY["maze"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="maze_lobby", extra={"current_area": 50}),
                TaskFrame(2, page_tag="maze_floor", extra={"hp_pct": 80, "candidates": cands}),
                TaskFrame(3, page_tag="maze_lobby", extra={"current_area": 50}),
            ],
            area=50,
            loop=1,
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)

    def test_50_maze_blocked_disabled_disk(self) -> None:
        res = TASK_REGISTRY["maze"](TaskContext(), [], exchange={"disk": "勇猛"})
        self.assertEqual(res.status, TaskStatus.BLOCKED)

    def test_51_maze_unknown_shop_purchase(self) -> None:
        res = TASK_REGISTRY["maze"](
            TaskContext(),
            [
                TaskFrame(1, page_tag="maze_shop", extra={"balance": 500, "currency": "龙宫矿", "exchange_item": {"slot": "report1", "name": "勇猛", "qty": 1, "total_price": 20, "action": "购买", "owned": 7, "remaining": 14, "enabled": True, "ocr_ok": True}}),
                TaskFrame(2, page_tag="maze_shop", extra={"purchase_unknown": True, "upgrade_available": True}),
            ],
            exchange={"report1": "勇猛"},
            auto_upgrade=True,
        )
        self.assertEqual(res.status, TaskStatus.UNKNOWN)

    def test_52_maze_cancel(self) -> None:
        res = TASK_REGISTRY["maze"](_cancelled_ctx(), [TaskFrame(1, page_tag="maze_lobby")], area=50, loop=1)
        self.assertEqual(res.status, TaskStatus.STOPPED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
