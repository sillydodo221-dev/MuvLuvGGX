"""Multi-frame replay tests for T08-T14 (team/battle, exercise, group, quest, sim)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.contracts import TaskStatus
from standalone.games.ggx.shared.battle import BattleSettler, classify_battle_result
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.shared.team import prepare_team
from standalone.games.ggx.tasks.exercise import run_exercise
from standalone.games.ggx.tasks.group import run_group
from standalone.games.ggx.tasks.quest import run_quest
from standalone.games.ggx.tasks.sim import run_sim


class TasksBatch3Tests(unittest.TestCase):
    def test_t08_team_and_battle_same_frame_rules(self) -> None:
        self.assertFalse(prepare_team(TaskContext(), TaskFrame(1, extra={"squad_count": 0}), "power").ok)
        self.assertTrue(prepare_team(TaskContext(), TaskFrame(1, extra={"squad_count": 5}), "default").ok)
        # Defeat + victory template conflict -> unknown, NEVER win
        self.assertEqual(classify_battle_result(TaskFrame(1, texts=("败北",), templates=("sim/victory.png",))).result, "unknown")
        # Report title alone -> unknown
        self.assertEqual(classify_battle_result(TaskFrame(1, texts=("战斗报告",))).result, "unknown")
        # Settler dedups repeated frames
        settler = BattleSettler()
        f_win = TaskFrame(1, texts=("VICTORY", "再战"))
        first, out1 = settler.settle("k1", f_win)
        second, _ = settler.settle("k1", f_win)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertTrue(out1.retry_present)

    def test_t09_exercise_5_to_0_watches_first_battle_without_skip(self) -> None:
        frames = [
            TaskFrame(1, page_tag="exercise_prep", extra={"remaining": 5}),
            TaskFrame(2, page_tag="battle", extra={"skip_visible": True}),
            TaskFrame(3, page_tag="battle_result", texts=("VICTORY",), extra={"next_stage": "4-20"}),
            TaskFrame(4, page_tag="exercise_prep", extra={"remaining": 4}),
            TaskFrame(5, page_tag="battle", extra={"skip_visible": True}),
            TaskFrame(6, page_tag="battle_result", texts=("VICTORY",)),
            TaskFrame(7, page_tag="exercise_prep", extra={"remaining": 0}),
        ]
        res = run_exercise(TaskContext(), frames)
        self.assertEqual(res.status, TaskStatus.SUCCESS)
        self.assertEqual(res.details["sorties"], 2)
        self.assertEqual(res.details["skips"], 1)  # ONLY skipped remaining=4 battle, NOT remaining=5

        # Remaining did not decrease -> UNKNOWN
        r_stuck = run_exercise(
            TaskContext(),
            [
                TaskFrame(1, page_tag="exercise_prep", extra={"remaining": 3}),
                TaskFrame(2, page_tag="exercise_prep", extra={"remaining": 3}),
            ],
        )
        self.assertEqual(r_stuck.status, TaskStatus.UNKNOWN)

    def test_t10_group_branches_empty_rewards_and_no_sim_misclick(self) -> None:
        # Empty branches -> reward only, 0 sorties
        r_empty = run_group(TaskContext(), [TaskFrame(1, page_tag="group_reward", extra={"claimable": True})], branches=())
        self.assertEqual(r_empty.status, TaskStatus.SUCCESS)
        self.assertEqual(r_empty.actions, ("tap:group_claim_reward",))

        # Caps: first<=3, challenge<=1, rescue<=visible remaining; ignores sim_branch_list
        frames = [
            TaskFrame(1, page_tag="sim_branch_list"),
            TaskFrame(2, page_tag="group_stage", extra={"branch": "first", "remaining": 3, "team_mode": "power", "team_verified": True}),
            TaskFrame(3, page_tag="group_stage", extra={"branch": "challenge", "remaining": 5}),
            TaskFrame(4, page_tag="group_stage", extra={"branch": "challenge", "remaining": 5}),
            TaskFrame(5, page_tag="group_stage", extra={"branch": "rescue", "remaining": 0}),
        ]
        r_ok = run_group(TaskContext(), frames, branches=("first", "challenge", "rescue"), difficulty="HARD", teams={"first": "power"})
        self.assertEqual(r_ok.details["counts"], {"first": 1, "challenge": 1, "rescue": 0})
        self.assertIn("tap:group_first_HARD", r_ok.actions)

    def test_t11_t12_quest_story_stage_verify_and_infinite_cancel(self) -> None:
        frames = [
            TaskFrame(1, page_tag="quest_detail", texts=("主线关卡",), extra={"title_in_top_left": True}),
            TaskFrame(2, page_tag="quest_prep", extra={"stage": "4-19", "expected_stage": "4-19"}),
            TaskFrame(3, page_tag="battle_result", texts=("VICTORY",), extra={"next_stage": "4-20"}),
            TaskFrame(4, page_tag="story", extra={"stage": "4-20", "story_choice_pink": True}),
            TaskFrame(5, page_tag="story", extra={"stage": "4-20", "story_complete": True}),
        ]
        res = run_quest(TaskContext(), frames, times=2)
        self.assertEqual(res.status, TaskStatus.SUCCESS)
        self.assertEqual(res.details["advanced"], 2)

        # Wrong stage blocked
        r_wrong = run_quest(TaskContext(), [TaskFrame(1, page_tag="quest_prep", extra={"stage": "4-18", "expected_stage": "4-19"})])
        self.assertEqual(r_wrong.status, TaskStatus.BLOCKED)

        # Legacy flags from previous replays do not block the real stage.
        legacy = run_quest(TaskContext(), [TaskFrame(1, page_tag="quest_prep", extra={"stage": "4-19", "no_stamina": True})])
        self.assertIn("tap:quest_sortie:4-19", legacy.actions)

    def test_t13_t14_sim_empty_and_quota_separate_from_victory(self) -> None:
        # Empty selection NEVER adds main
        self.assertEqual(run_sim(TaskContext(), [], branches=()).status, TaskStatus.SKIPPED)

        # Quota decreased but battle result unknown -> consumed_only=1, wins=0
        r_sep = run_sim(
            TaskContext(),
            [
                TaskFrame(1, page_tag="sim_branch_list", extra={"branches": {"main": {"remaining": 2}, "shy": {"locked": True, "remaining": 2}}}),
                TaskFrame(2, page_tag="sim_prep", extra={"remaining": 2}),
                TaskFrame(3, page_tag="battle_result", texts=("战斗报告",), extra={"quota_decreased": True}),
            ],
            branches=("shy", "main"),
            main_limit=2,
        )
        self.assertEqual(r_sep.details["ordered_branches"], ["main", "shy"])
        self.assertEqual(r_sep.details["wins"]["main"], 0)
        self.assertEqual(r_sep.details["consumed_only"]["main"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
