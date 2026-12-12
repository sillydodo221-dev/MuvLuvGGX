import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muv.actions.group import GroupCheck
from muv.device import Box, Device
from muv.env import read_json
from muv.group import FIRST_DIFFICULTIES, branch_teams, first_difficulty, remaining
from tools.sync_instance import migrate_group_options


def word(text, x, y, width=100):
    return text, Box([x, y, width, 20])


class GroupTests(unittest.TestCase):
    def test_two_quotas_are_independent_even_with_split_ocr_and_zero(self):
        texts = [word("今日还剩", 1090, 626, 78), word("0 次", 1173, 627, 35),
                 word("今日还剩3次", 870, 626), word("0件", 972, 672, 44)]
        self.assertEqual(remaining(texts, 810, 1050), 3)
        self.assertEqual(remaining(texts, 1050, 1280), 0)
        self.assertIsNone(remaining(texts[:-2], 810, 1050))

    def test_second_half_reads_both_counts_and_only_backs_out(self):
        game = SimpleNamespace(back=lambda delay: None)
        task = GroupCheck(game)
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        texts = [word("发起挑战", 1095, 668), word("救援", 860, 668),
                 word("今日还剩1次", 1095, 626), word("今日还剩3次", 870, 626)]
        with patch.object(game, "back") as back, patch("muv.actions.group.save_frame"):
            self.assertTrue(task.check_boss(image, texts))
        back.assert_called_once()
        self.assertTrue(task.checked)

    def test_disabled_claim_is_successful_noop_after_quota_check(self):
        task = GroupCheck(SimpleNamespace())
        task.checked = True
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        texts = [word("任务", 105, 25), word("批量领取", 1095, 652)]
        with patch("muv.actions.group.close_blocker", return_value=False):
            self.assertEqual(task.step(image, texts), "done")
        self.assertFalse(task.claim_clicked)

    def test_nested_options_select_independent_teams_for_checked_branches(self):
        root = Path(__file__).resolve().parents[1]
        options = read_json(root / "interface.json")["option"]
        config = {}
        wanted = {"first": "balance", "challenge": "power", "rescue": "defense"}
        for item in options["压制战分支"]["cases"]:
            key = item["name"]
            config.update(item["pipeline_override"])
            toggle = options[item["option"][0]]["cases"][0]
            config.update(toggle["pipeline_override"])
            case = next(c for c in options[toggle["option"][0]]["cases"] if c["name"] == wanted[key])
            config.update(case["pipeline_override"])
        context = SimpleNamespace(get_node_data=config.get)
        self.assertEqual(branch_teams(context), wanted)
        config["Group_Branch_rescue"]["enabled"] = False
        self.assertEqual(branch_teams(context), {"first": "balance", "challenge": "power"})

    def test_first_half_options_apply_only_the_selected_difficulty_card(self):
        root = Path(__file__).resolve().parents[1]
        options = read_json(root / "interface.json")["option"]
        first, challenge, rescue = options["压制战分支"]["cases"]
        name = "压制战前半战难度"
        self.assertIn(name, first["option"])
        self.assertNotIn(name, challenge["option"] + rescue["option"])
        self.assertEqual(options[name]["default_case"], "EASY")
        self.assertEqual([case["name"] for case in options[name]["cases"]], list(FIRST_DIFFICULTIES))
        cards = [word("EASY", 200, 335), word("Normal", 590, 335), word("H A R D", 980, 335)]
        header = [word("选择制压正赛", 540, 115, 200)]
        game = SimpleNamespace(has=Device.has, tap=lambda *args: None, ocr_crop=lambda *args, **kwargs: [])
        for case, (_, box) in zip(options[name]["cases"], cards):
            with self.subTest(difficulty=case["name"]), patch.object(game, "tap") as tap:
                context = SimpleNamespace(get_node_data=case["pipeline_override"].get)
                task = GroupCheck(game, {"first": "default"}, first_difficulty(context))
                task.active = "first"
                self.assertFalse(task.fight_step(None, header + [card for card in cards if card[1] is not box]))
                tap.assert_not_called()
                self.assertTrue(task.fight_step(None, header + cards))
                tap.assert_called_once_with(*box.center(), 1.6)
                self.assertFalse(task.fight_step(None, header + cards))
                tap.assert_called_once()

    def test_legacy_group_task_defaults_to_easy(self):
        self.assertEqual(first_difficulty(SimpleNamespace(get_node_data=lambda name: None)), "EASY")

    def test_reuse_the_branch_team_template_in_both_tasks(self):
        root = Path(__file__).resolve().parents[1]
        options = read_json(root / "interface.json")["option"]
        for title in ("模拟战", "压制战"):
            branches = options[f"{title}分支"]
            self.assertEqual(branches["type"], "checkbox")
            for branch in branches["cases"]:
                with self.subTest(task=title, branch=branch["name"]):
                    toggle = options[branch["option"][0]]
                    self.assertEqual(toggle["type"], "checkbox")
                    self.assertEqual(toggle["default_case"], [])
                    self.assertEqual([case["name"] for case in toggle["cases"]], ["enabled"])
                    team = options[toggle["cases"][0]["option"][0]]
                    self.assertEqual(team["type"], "select")
                    self.assertEqual(team["default_case"], "power")
                    self.assertEqual([case["name"] for case in team["cases"]], ["power", "defense", "balance"])

    def test_migration_preserves_the_branch_selection_and_existing_team_modes(self):
        root = {"name": "压制战分支", "selected_cases": ["challenge"], "sub_options": [
            {"name": "压制战编队·challenge", "selected_case": "balance", "index": 3},
            {"name": "压制战编队·rescue", "selected_case": "default", "index": 0},
        ]}
        items = [{"name": "压制战", "default_check": False, "option": [root]}]
        self.assertTrue(migrate_group_options(items))
        self.assertEqual(root["selected_cases"], ["challenge"])
        self.assertFalse(items[0]["default_check"])
        children = {option["name"]: option for option in root["sub_options"]}
        challenge = children["压制战编队·challenge"]
        self.assertEqual(challenge["selected_cases"], ["enabled"])
        self.assertEqual(challenge["sub_options"][0]["selected_case"], "balance")
        self.assertNotIn("index", challenge)
        self.assertEqual(children["压制战编队·rescue"]["selected_cases"], [])
        self.assertIn("压制战前半战难度", children)
        self.assertFalse(migrate_group_options(items))

    def test_selected_team_is_applied_once_then_fresh_prep_can_launch(self):
        task = GroupCheck(SimpleNamespace(has=Device.has, tap=lambda *args: None), {"challenge": "power"})
        task.active = "challenge"
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        image[650:711, 1050:1280] = (120, 40, 250)
        prep = [word("关卡准备", 105, 25), word("正赛", 1124, 150), word("出击", 1095, 663)]
        with patch("muv.actions.group.apply_team", return_value=True) as team, patch.object(task.game, "tap") as tap:
            self.assertTrue(task.fight_step(image, prep))
            team.assert_called_once_with(task.game, "power")
            tap.assert_not_called()
            self.assertFalse(task.issued)
            self.assertTrue(task.fight_step(image, prep))
            team.assert_called_once()
            tap.assert_called_once()
        self.assertTrue(task.issued)

    def test_rescue_zero_entries_preserves_the_available_attempts(self):
        task = GroupCheck(SimpleNamespace(back=lambda delay: None), {"rescue": "defense"})
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        texts = [word("发起挑战", 1095, 668), word("救援", 855, 668), word("0件", 975, 671, 40),
                 word("今日还剩0次", 1095, 626), word("今日还剩3次", 870, 626)]
        with patch("muv.actions.group.save_frame"):
            self.assertTrue(task.check_boss(image, texts))
        self.assertEqual(task.finished, {"rescue"})
        self.assertIsNone(task.active)
