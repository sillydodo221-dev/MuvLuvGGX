import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muv import state
from muv.actions.daily import DailyClaim, DailyWork
from muv.actions.exercise import ExerciseLoop, exercise_remaining
from muv.actions.group import GroupCheck
from muv.device import Box, Device
from muv.env import read_json
from muv.maze_navigation import leave_shop
from muv.recover import _handle_startup, recover_task


def word(text, x=0, y=0, w=90, h=24):
    return text, Box([x, y, w, h])


class SevenBugfixTests(unittest.TestCase):
    def test_bug1_group_exits_when_second_half_buttons_disabled_without_quota_text(self):
        game = SimpleNamespace(back=lambda delay: None, has=Device.has, ocr_crop=lambda *a, **kw: [])
        task = GroupCheck(game, {"challenge": "power", "rescue": "power"})
        # 全黑图模拟暗灰/暗红不可点按钮，且无「今日还剩N次」文字
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        texts = [word("发起挑战", 1095, 668), word("救援", 860, 668), word("0件", 965, 670, 44)]
        with patch.object(game, "back") as back, patch("muv.actions.group.save_frame"):
            self.assertTrue(task.check_boss(image, texts))
        self.assertTrue(task.checked)
        self.assertEqual(task.finished, {"challenge", "rescue"})
        back.assert_called_once()

    def test_bug2_enhance_back_clicks_only_once_to_avoid_opening_profile(self):
        root = Path(__file__).resolve().parents[1]
        data = read_json(root / "resource/pipeline/enhance.json")
        self.assertNotIn("repeat", data["Enhance_Back"])

    def test_bug3_recover_startup_closes_login_announcement_and_enters_title(self):
        clicks = []
        game = SimpleNamespace(
            has=Device.has,
            home_menu_open=lambda t: False,
            on_title=lambda t, im: Device.has(t, "TOUCH TO START"),
            tap=lambda x, y, d=0: clicks.append((x, y)),
            title_enter=lambda t, delay=4.0: clicks.append(("title", delay)),
        )
        log = SimpleNamespace(inf=lambda *a: None)
        self.assertTrue(_handle_startup(game, None, [word("公告", 600, 40)], log))
        self.assertEqual(clicks[-1], (1190, 61))
        self.assertTrue(_handle_startup(game, None, [word("TOUCH TO START", 500, 620)], log))
        self.assertEqual(clicks[-1], ("title", 4.0))

    def test_bug4_recover_task_skips_duplicate_restart_within_cooldown(self):
        state.put("last_game_restart", time.monotonic())
        restarted = []
        game = SimpleNamespace(
            ensure_device=lambda timeout=90: True,
            shot=lambda: np.zeros((720, 1280, 3), dtype=np.uint8),
            is_blank=lambda im: False,
            ocr=lambda im, dismiss_popups=False: [word("TOUCH TO START", 500, 620)],
            restart_game=lambda: restarted.append(True),
        )
        try:
            with patch("muv.recover.recover_to_main", return_value=True) as rec:
                self.assertTrue(recover_task(game, force_restart=True))
            self.assertEqual(restarted, [])
            rec.assert_called_once()
        finally:
            state.put("last_game_restart", 0.0)
            state.put("recovering", False)

    def test_bug5_leave_shop_clicks_ok_button_on_remaining_coin_dialog(self):
        shop_bg = [word("调装", 80, 20), word("购买倍率", 1000, 110),
                   word("中断探索", 930, 643), word("完成", 1130, 644, 60, 28)]
        dialog = shop_bg + [
            word("确认", 600, 160),
            word("龙宫矿还有剩余，确定要结束吗？", 420, 360, 360),
            word("取消", 450, 535),
            word("OK", 730, 535, 60, 28),
        ]
        frames = iter([shop_bg, dialog, [word("探索准备", 1080, 590)]])
        clicks = []
        game = SimpleNamespace(
            ocr=lambda **_: next(frames),
            has=Device.has,
            texts=Device.texts,
            on_main_page=lambda t: False,
            tap=lambda x, y, d=0: clicks.append((x, y)),
        )
        self.assertTrue(leave_shop(game))
        self.assertEqual(clicks, [(1160, 658), (760, 549)])

    def test_bug6_daily_claim_and_work_do_not_stall_when_all_completed(self):
        done_page = [word("每日", 60, 265), word("每周", 60, 350), word("成就", 60, 435),
                     word("已通关所有每日任务", 450, 350, 260)]
        clicks = []
        game = SimpleNamespace(
            ocr=lambda *a, **kw: done_page,
            shot=lambda: np.zeros((720, 1280, 3), dtype=np.uint8),
            has=Device.has,
            on_main_page=lambda t: False,
            tap=lambda x, y, d=0: clicks.append((x, y)),
        )
        # DailyWork.open_daily_page 看到已通关后直接确认并返回 []，不再狂点 8 次
        self.assertTrue(DailyWork().open_daily_page(None, game))
        self.assertEqual(clicks, [])
        self.assertEqual(DailyWork().scan_undone(None, game), [])

        # DailyClaim 扫完 每日 / 每周 / 成就 后点一次左上返回退出
        ctx = SimpleNamespace(tasker=SimpleNamespace(stopping=False))
        with patch("muv.actions.daily.Device", return_value=game):
            self.assertTrue(DailyClaim().run(ctx, SimpleNamespace(task_detail=SimpleNamespace(task_id=1))))
        self.assertEqual(len(clicks), 4)  # 3 个页签 + 1 次返回 (65, 37)
        self.assertEqual(clicks[-1], (65, 37))

    def test_bug7_exercise_never_skips_first_battle_and_skips_remaining_four(self):
        clicks = []
        game = SimpleNamespace(
            has=Device.has,
            on_main_page=lambda t: False,
            tap=lambda x, y, d=0: clicks.append((x, y)),
            back=lambda d=0: clicks.append(("back", d)),
        )
        loop = ExerciseLoop(game)
        img = np.zeros((720, 1280, 3), dtype=np.uint8)
        with patch("muv.actions.exercise.close_blocker", return_value=False), \
             patch("muv.actions.exercise.sleep"):
            # 主页：今日还剩 5 次 → 第 1 次不跳过
            home5 = [word("战术演习", 100, 25), word("今日还剩5次", 1080, 540), word("出击准备", 1150, 580)]
            self.assertEqual(exercise_remaining(home5, min_y=505, max_y=595), 5)
            self.assertEqual(loop.step(img, home5), "continue")
            self.assertFalse(loop.skip_allowed)
            clicks.clear()

            # 第 1 次战斗中：有 SKIP 也不点击
            battle = [word("TURN 01/05", 890, 25), word("SKIP", 1160, 58, 74, 24)]
            self.assertEqual(loop.step(img, battle), "continue")
            self.assertEqual(clicks, [])

            # 结算后：剩余 4 次 → 允许跳过
            result = [word("下一步", 1120, 660, 80, 28)]
            self.assertEqual(loop.step(img, result), "continue")
            self.assertTrue(loop.skip_allowed)
            clicks.clear()

            # 第 2~5 次战斗中：点击 SKIP
            self.assertEqual(loop.step(img, battle), "continue")
            self.assertEqual(clicks, [(1197, 70)])

            # 剩余 0 次 → 退出并返回 done
            clicks.clear()
            home0 = [word("战术演习", 100, 25), word("今日还剩0次", 1080, 540)]
            self.assertEqual(loop.step(img, home0), "done")
            self.assertEqual(clicks, [("back", 1.5)])


if __name__ == "__main__":
    unittest.main()
