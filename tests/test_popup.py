"""礼包、升级提示、战斗结算必须使用不同的退出方式。"""

import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muv import env, stop
from muv.device import Device


class PopupTests(unittest.TestCase):
    def setUp(self):
        self.saved_stop = dict(stop._STATE)
        stop.reset_stop()
        stop.bind_context(None)
        self.clicks = []

    def tearDown(self):
        stop._STATE.update(self.saved_stop)

    def game(self, hit, texts=()):
        game = Device.__new__(Device)
        game.context = SimpleNamespace(run_recognition=lambda entry, image:
                                       SimpleNamespace(hit=entry == hit))
        game.ocr = lambda *args, **kwargs: texts
        game.tap = lambda x, y, delay: self.clicks.append((x, y))
        from muv.log import LOG
        game.log = LOG.tagged("PopupTest")
        return game

    def test_ocr_only_clicks_when_popup_handling_is_requested(self):
        from unittest.mock import Mock

        game = object.__new__(Device)
        fresh = object()
        initial = object()
        game.shot = Mock(return_value=fresh)
        game.dismiss_popup = Mock(side_effect=[True, False])
        game.context = Mock()
        game.context.run_recognition.return_value = None

        self.assertEqual(game.ocr(initial), [])
        game.dismiss_popup.assert_not_called()
        game.shot.assert_not_called()
        self.assertIs(game.context.run_recognition.call_args.args[1], initial)

        self.assertEqual(game.ocr(initial, dismiss_popups=True), [])
        self.assertEqual(game.dismiss_popup.call_count, 2)
        game.shot.assert_called_once()
        self.assertIs(game.context.run_recognition.call_args.args[1], fresh)

    def test_sale_uses_close_x(self):
        self.assertTrue(self.game("Popup_FlashSale").dismiss_popup(None))
        self.assertEqual(self.clicks, [(1235, 42)])

    def test_level_up_uses_confirmation_button(self):
        box = SimpleNamespace(center=lambda: (640, 600))
        self.assertTrue(self.game("Popup_LevelUp", [("关闭", box)]).dismiss_popup(None))
        self.assertEqual(self.clicks, [(640, 600)])

    def test_unrecognized_page_is_not_clicked(self):
        self.assertFalse(self.game(None).dismiss_popup(None))
        self.assertEqual(self.clicks, [])

    def test_battle_progress_is_not_an_upgrade_popup(self):
        nodes = env.read_json(env.PIPELINE_DIR / "popup.json")
        generic = nodes["Popup_GenericTitle"]["expected"]
        level = nodes["Popup_LevelUp"]["expected"]
        for text in ("指挥官等级", "通关主线关卡或模拟战斗5次即可提升等级！", "加成通行证",
                     "全员技能等级提升1级（可叠加）"):
            self.assertIsNone(re.search(generic, text))
            self.assertIsNone(re.search(level, text))
        for text in ("LEVEL UP", "RANK UP", "指挥官等级提升", "采掘等级提升"):
            self.assertIsNotNone(re.search(level, text))

    def test_cross_day_popup_patterns_and_interrupt_wiring(self):
        nodes = env.read_json(env.PIPELINE_DIR / "popup.json")
        interrupt_any = nodes["Popup_Interrupt"]["any_of"]
        self.assertIn("Popup_DailyCheckIn", interrupt_any)
        self.assertIn("Popup_DateChange", interrupt_any)

        checkin_pat = nodes["Popup_DailyCheckIn"]["expected"]
        for text in ("每日签到", "每月登录奖励", "精选登录奖励", "活动登录奖励", "DAILY LOGIN", "LOGIN BONUS"):
            self.assertIsNotNone(re.search(checkin_pat, text), f"应命中签到弹窗：{text}")
        for text in ("每日任务", "批量领取", "指挥官等级", "加成通行证", "首页"):
            self.assertIsNone(re.search(checkin_pat, text), f"不应误触：{text}")

        date_pat = nodes["Popup_DateChange"]["expected"]
        for text in ("日期已更新，将返回标题界面", "日期已变更", "已更新日期"):
            self.assertIsNotNone(re.search(date_pat, text), f"应命中跨日弹窗：{text}")
        # 首页菜单的「返回标题界面」不含「将」，不能误触
        self.assertIsNone(re.search(date_pat, "返回标题界面"))

    def test_daily_checkin_popup_escalates_fallbacks_and_clears_followup_reward(self):
        shells = []
        game = self.game("Popup_DailyCheckIn", texts=[])
        game.shell = lambda cmd: shells.append(cmd)

        # 连续 4 次未关闭时依次尝试：右上 X -> 下方空白 -> 内层 X -> 系统返回键，不死磕单一坐标
        for _ in range(4):
            self.assertTrue(game.dismiss_popup(None))
        self.assertEqual(self.clicks, [(1235, 42), (640, 652), (1190, 61)])
        self.assertEqual(shells, ["input keyevent 4"])

        # 签到后弹出「获得了以下奖励」也能顺带清理
        game.context = SimpleNamespace(
            run_recognition=lambda entry, image: SimpleNamespace(hit=entry == "Popup_Reward")
        )
        self.assertTrue(game.dismiss_popup(None))
        self.assertEqual(self.clicks[-1], (640, 652))

    def test_date_change_popup_clicks_ok_button(self):
        box = SimpleNamespace(center=lambda: (720, 510))
        game = self.game("Popup_DateChange", texts=[("OK", box)])
        self.assertTrue(game.dismiss_popup(None))
        self.assertEqual(self.clicks, [(720, 510)])

    def test_clear_popups_handles_five_layer_cross_day_stack(self):
        stack = [
            "Popup_DateChange",
            "Popup_DailyCheckIn",
            "Popup_Reward",
            "Popup_DailyCheckIn",
            "Popup_FlashSale",
            None,
        ]
        idx = {"i": 0}
        game = Device.__new__(Device)
        from muv.log import LOG
        game.log = LOG.tagged("PopupTest")
        game.ocr = lambda *args, **kwargs: []
        game.tap = lambda x, y, delay: self.clicks.append((x, y))
        game.shell = lambda cmd: None

        def _shot():
            idx["i"] += 1
            return f"frame-{idx['i']}"

        game.shot = _shot
        game.context = SimpleNamespace(
            run_recognition=lambda entry, image: SimpleNamespace(hit=entry == stack[idx["i"]])
        )
        final_frame = game.clear_popups("frame-0")
        self.assertEqual(final_frame, "frame-5")
        self.assertEqual(len(self.clicks), 5)

    def test_maze_cross_day_reset_recovers_without_consuming_fail_budget(self):
        from unittest.mock import patch
        from muv.actions import maze_run
        from muv.maze import Maze

        fake_game = SimpleNamespace(
            shot=lambda: "img",
            is_blank=lambda img: False,
            clear_popups=lambda img: img,
            ocr=lambda *a, **kw: [("日期已更新", SimpleNamespace(x=400, y=300, w=200, h=40))],
            has=Device.has,
            on_title=lambda texts, image: False,
            on_main_page=lambda texts: False,
            context=None,
        )
        maze = Maze(fake_game)
        self.assertEqual(maze.step(), "daily_reset")

        runner = maze_run.MazeRun()
        st = {
            "phase": "floor",
            "game": fake_game,
            "maze": maze,
            "fails": 0,
            "last_state": None,
            "same": 0,
            "done": 0,
            "loop_target": -1,
            "infinite": True,
            "area": 0,
            "exchange": {},
        }
        with patch.object(maze_run, "recover_task", return_value=True) as mock_rec:
            next_phase = runner._tick(st)
        mock_rec.assert_called_once()
        self.assertEqual(next_phase, "start")
        self.assertEqual(st["fails"], 0)


if __name__ == "__main__":
    unittest.main()
