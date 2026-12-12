"""Stage C (C1-C4) tests: replay baseline, same-frame consistency, local OCR safety, and condition polling."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import c1_replay_bench
from muv import env, stop
from muv.actions.team import apply_team
from muv.device import Box, Device, ocr_number, poll_until
from muv.maze import Maze
from muv import maze_vision as vision
from muv.maze_shop import MazeShop
from muv.sim import battle_result


def word(text, x=400, y=250, w=100, h=24):
    return text, Box([x, y, w, h])


class StageC1ReplayTests(unittest.TestCase):
    def test_offline_replay_is_deterministic_and_covers_all_six_scenes(self):
        report = c1_replay_bench.run_logic_replay(repeats=5)
        self.assertTrue(report["consistent"])
        self.assertEqual(report["mismatches"], [])
        self.assertEqual(report["samples"], 6)
        self.assertEqual(report["resolution"], "1280x720")
        self.assertEqual(
            set(report["fixtures"].keys()),
            {"home", "route", "battle_result", "shop", "popup", "blank"},
        )


class StageC2SameFrameTests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()

    def test_popup_in_frame_a_closed_to_frame_b_uses_frame_b_for_both_pixels_and_ocr(self):
        # 帧 A 被弹窗遮挡（无蓝色列）；帧 B 关掉弹窗后出现清晰蓝色列
        frame_a = np.full((720, 1280, 3), (30, 30, 30), dtype=np.uint8)
        frame_b = np.full((720, 1280, 3), (40, 80, 30), dtype=np.uint8)
        frame_b[70:575, 410:630] = (200, 95, 25)

        texts_b = [
            word("SELECT", 470, 60),
            word("REST", 415, 100),
            word("BATTLE", 415, 400),
            word("HP90%", 300, 670),
            word("中断探索", 938, 641),
        ]
        seen_ocr_frames = []
        seen_route_frames = []
        clicks = []

        class FrameSpyGame:
            has = staticmethod(Device.has)
            is_blank = staticmethod(lambda img: False)

            def __init__(self):
                self.shots = 0

            def shot(self):
                self.shots += 1
                return frame_a if self.shots == 1 else frame_b

            def clear_popups(self, img):
                # 弹窗在 A 帧被关闭，返回新截的 B 帧
                return frame_b if img is frame_a else img

            def ocr(self, img=None, dismiss_popups=False):
                self.assert_dismiss_false = not dismiss_popups
                seen_ocr_frames.append(img)
                if clicks:
                    return [word("SELECT", 470, 460)]
                return texts_b

            def tap(self, x, y, delay=0):
                clicks.append((x, y))

        game = FrameSpyGame()
        maze = Maze(game, hp_threshold=30)
        orig_read_choices = maze.read_route_choices

        def spy_read_choices(img, texts, column):
            seen_route_frames.append(img)
            return vision.route_choices(img, texts, column)

        maze.read_route_choices = spy_read_choices
        maze.read_party_hp = lambda img, t: 90

        self.assertEqual(maze.step(), "route")
        self.assertIs(seen_ocr_frames[0], frame_b, "OCR 必须使用去弹窗后的 B 帧")
        self.assertIs(seen_route_frames[0], frame_b, "路线像素判定必须使用去弹窗后的 B 帧")
        self.assertTrue(game.assert_dismiss_false)

    def test_select_fullscreen_and_crop_rescan_take_only_one_screenshot_without_popup(self):
        frame = np.full((720, 1280, 3), (40, 80, 30), dtype=np.uint8)
        column = vision.SelectColumn(410, 630, 520, "SELECT + 蓝色列")
        shot_count = {"n": 0}
        crop_called = {"n": 0}

        def fake_run_reco(entry, enlarged, override):
            crop_called["n"] += 1
            return SimpleNamespace(
                hit=True,
                all_results=[SimpleNamespace(text="SELECT", box=[30, 140, 120, 40])],
            )

        game = SimpleNamespace(
            context=SimpleNamespace(run_recognition=fake_run_reco),
            shot=lambda: (shot_count.__setitem__("n", shot_count["n"] + 1), frame)[1],
            clear_popups=lambda img: img,
            ocr=lambda img=None, dismiss_popups=False: [],  # 全屏漏读 SELECT
        )
        maze = Maze(game)
        self.assertTrue(maze._select_confirmed(column, 180))
        self.assertEqual(crop_called["n"], 1)
        self.assertEqual(shot_count["n"], 1, "无弹窗无变化时全屏+局部补扫合计只能截图 1 次")

        # 顶部卡片（y=110）的 SELECT 位于 y=75，裁剪上界不得把 90px 以上切掉
        seen_rois = []

        def spy_run_reco(entry, enlarged, override):
            seen_rois.append(enlarged.shape[:2])
            # 裁剪 top=60, bottom=160 -> 高度 100 * scale(3) = 300; y=75 对应 crop_y = (75-60)*3 = 45
            return SimpleNamespace(
                hit=True,
                all_results=[SimpleNamespace(text="SELECT", box=[30, 35, 120, 20])],
            )

        game_top = SimpleNamespace(
            context=SimpleNamespace(run_recognition=spy_run_reco),
            shot=lambda: frame,
            clear_popups=lambda img: img,
            ocr=lambda img=None, dismiss_popups=False: [],
        )
        self.assertTrue(Maze(game_top)._select_confirmed(column, 110))
        self.assertEqual(seen_rois[0][0], 300)  # (160 - 60) * 3 = 300


class StageC3LocalOcrSafetyTests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()

    def test_ocr_number_validates_format_range_and_falls_back_to_fullscreen(self):
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        roi = [1050, 10, 230, 90]

        def make_game(crop_results):
            detail = SimpleNamespace(
                hit=bool(crop_results),
                all_results=[SimpleNamespace(text=t, box=[10, 10, 40, 20]) for t in crop_results],
            )
            return SimpleNamespace(context=SimpleNamespace(run_recognition=lambda *a: detail))

        # 1) 局部放大命中有效数字
        self.assertEqual(ocr_number(make_game(["1,250"]), image, roi), 1250)
        # 2) 局部数字残缺 / 乱码 / 超范围 / 多义数字 → 拒绝，返回 None
        for bad in (["12a"], ["??"], [""], ["99999999"], ["20", "30"]):
            with self.subTest(bad=bad):
                self.assertIsNone(ocr_number(make_game(bad), image, roi, max_value=100000))
        # 3) 局部空结果时，保留全屏复核
        self.assertEqual(
            ocr_number(make_game([]), image, roi, full_texts=[word("320", 1150, 30, 50, 24)]),
            320,
        )
        # 4) 局部和全屏都为空 → 返回 None，绝不编造数字
        self.assertIsNone(ocr_number(make_game([]), image, roi, full_texts=[]))

    def test_shop_never_buys_on_empty_or_corrupt_coin_and_unknown_battle_is_not_win(self):
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        empty_game = SimpleNamespace(
            context=SimpleNamespace(run_recognition=lambda *a: SimpleNamespace(hit=False, all_results=[])),
        )
        shop = MazeShop(empty_game, {}, SimpleNamespace(inf=lambda *a: None, wrn=lambda *a: None))
        self.assertIsNone(shop.coin([word("12?", 1180, 30)], image=image))
        self.assertIsNone(shop.coin([], image=image))
        # 未知结算页绝不当作胜利
        self.assertEqual(battle_result([word("战斗报告", 100, 640)]), "unknown")
        self.assertEqual(battle_result([]), "unknown")

    def test_high_frequency_pipeline_nodes_have_local_roi_and_no_false_positive_fallback(self):
        # 1) 不确定/移动位置节点保留局部优先 + 全屏复核
        common = env.read_json(env.PIPELINE_DIR / "common.json")
        flag = common["Flag_MainPage"]
        self.assertEqual(flag["recognition"], "Or")
        flag_rois = [sub.get("roi") for sub in flag["any_of"] if sub.get("recognition") == "OCR"]
        self.assertNotEqual(flag_rois[0], [0, 0, 1280, 720])
        self.assertEqual(flag_rois[-1], [0, 0, 1280, 720])

        # 2) 固定位置高频节点与存在同名标题冲突的节点仅使用单一局部 ROI，避免未命中双倍 OCR 与误判
        single_local = (
            ("activity.json", "Activity_OnLevel"),
            ("activity.json", "Activity_OnPanel"),
            ("extra.json", "Rank_OnLevelPage"),
            ("dig.json", "Dig_OnPanel"),
            ("sim_battle.json", "Sim_SkipBattle"),
            ("quest_main.json", "Quest_BattlePrep"),
            ("quest_main.json", "Quest_BattleSkip"),
        )
        for filename, node_name in single_local:
            node = env.read_json(env.PIPELINE_DIR / filename)[node_name]
            self.assertEqual(node["recognition"], "OCR", node_name)
            self.assertIn("roi", node, node_name)
            self.assertNotEqual(node["roi"], [0, 0, 1280, 720], node_name)

        # 3) 多角位结算节点使用有界局部 ROI 组合，不再在未命中时追加全屏 OCR
        for filename, node_name in (("sim_battle.json", "Sim_VictoryNext"), ("quest_main.json", "Quest_BattleEnd")):
            node = env.read_json(env.PIPELINE_DIR / filename)[node_name]
            self.assertEqual(node["recognition"], "Or", node_name)
            rois = [sub.get("roi") for sub in node["any_of"]]
            self.assertTrue(all(r != [0, 0, 1280, 720] for r in rois), node_name)


class StageC4ConditionPollingTests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()

    def test_poll_until_covers_immediate_slow_timeout_and_stop(self):
        clock = [0.0]

        def fake_sleep(sec):
            stop.check_stop()
            clock[0] += sec

        # 1) 立即出现：仅等动画缓冲 0.2s，1 次探针即结束
        probes = {"n": 0}
        with patch("muv.device.time.monotonic", lambda: clock[0]), patch("muv.device.sleep", fake_sleep):
            val = poll_until(lambda: (probes.__setitem__("n", probes["n"] + 1), "ready")[1],
                             timeout=5.0, initial_delay=0.2, interval=0.3)
        self.assertEqual(val, "ready")
        self.assertEqual(probes["n"], 1)
        self.assertAlmostEqual(clock[0], 0.2, places=3)

        # 2) 慢加载：第 4 次探针出现，总耗时 0.2 + 3*0.3 = 1.1s
        clock[0] = 0.0
        probes["n"] = 0

        def slow_probe():
            probes["n"] += 1
            return "ok" if probes["n"] >= 4 else None

        with patch("muv.device.time.monotonic", lambda: clock[0]), patch("muv.device.sleep", fake_sleep):
            val = poll_until(slow_probe, timeout=5.0, initial_delay=0.2, interval=0.3)
        self.assertEqual(val, "ok")
        self.assertEqual(probes["n"], 4)
        self.assertAlmostEqual(clock[0], 1.1, places=3)

        # 3) 始终不出现：到总超时返回 None，绝不死循环
        clock[0] = 0.0
        with patch("muv.device.time.monotonic", lambda: clock[0]), patch("muv.device.sleep", fake_sleep):
            val = poll_until(lambda: None, timeout=1.0, initial_delay=0.2, interval=0.3)
        self.assertIsNone(val)
        self.assertAlmostEqual(clock[0], 1.0, places=3)

        # 4) 中途收到停止请求：立即抛出 StopRequested
        clock[0] = 0.0
        probes["n"] = 0

        def stop_midway():
            probes["n"] += 1
            if probes["n"] == 2:
                stop.request_stop("测试停止")
            return None

        with patch("muv.device.time.monotonic", lambda: clock[0]), patch("muv.device.sleep", fake_sleep):
            with self.assertRaises(stop.StopRequested):
                poll_until(stop_midway, timeout=10.0, initial_delay=0.1, interval=0.3)
        self.assertLess(clock[0], 1.0)

    def test_apply_team_polling_immediate_slow_missing_and_no_extra_clicks(self):
        # 1) 立即出现 & 立即关闭：仅点「一键编队」1 次 + 「火力」1 次，等待总耗时远小于旧版 5.1s
        clock = [0.0]
        clicks = []
        frames = iter([
            [word("关卡准备", 100, 20), word("一键编队", 1150, 595)],
            [word("请选择一键编队的类型", 450, 250), word("火力", 480, 420)],
            [word("关卡准备", 100, 20)],
        ])

        def fake_sleep(sec):
            stop.check_stop()
            clock[0] += sec

        class FastGame:
            has = staticmethod(Device.has)
            find = staticmethod(Device.find)
            texts = staticmethod(Device.texts)

            def ocr(self, **_):
                return next(frames)

            def tap(self, x, y, delay=0):
                clicks.append((x, y))
                fake_sleep(delay)

            def tap_text(self, texts, *keywords, delay=0):
                b = self.find(texts, *keywords)
                if b is None:
                    return False
                self.tap(*b.center(), delay)
                return True

        with patch("muv.device.time.monotonic", lambda: clock[0]), \
             patch("muv.device.sleep", fake_sleep):
            self.assertTrue(apply_team(FastGame(), "power"))
        self.assertEqual(len(clicks), 2)
        self.assertLess(clock[0], 1.0, "面板立即出现并关闭时总等待应 < 1.0s（优化前为 5.1s）")

        # 2) 面板始终不出现：不点击类型按钮，超时返回 False
        clock[0] = 0.0
        clicks.clear()

        class StuckGame(FastGame):
            def ocr(self, **_):
                return [word("关卡准备", 100, 20), word("一键编队", 1150, 595)]

        with patch("muv.device.time.monotonic", lambda: clock[0]), \
             patch("muv.device.sleep", fake_sleep):
            self.assertFalse(apply_team(StuckGame(), "power"))
        self.assertEqual(len(clicks), 1, "弹窗未出现时绝不能点击配队类型")

    def test_shop_tab_polling_waits_without_reclicking_and_launch_avoids_blind_repeat(self):
        clock = [0.0]
        clicks = []
        checks = {"n": 0}

        def fake_sleep(sec):
            stop.check_stop()
            clock[0] += sec

        game = SimpleNamespace(
            ocr=lambda **_: [word("每日", 62, 220, 40, 24)],
            tap=lambda x, y, d=0: (clicks.append((x, y)), fake_sleep(d)),
            has=Device.has,
        )
        shop = MazeShop(game, {}, SimpleNamespace(inf=lambda *a: None, wrn=lambda *a: None, err=lambda *a: None))

        def delayed_highlight(pos, image=None):
            checks["n"] += 1
            return checks["n"] >= 3

        shop.tab_active = delayed_highlight
        with patch("muv.device.time.monotonic", lambda: clock[0]), \
             patch("muv.device.sleep", fake_sleep):
            self.assertTrue(shop.tap_section("每日"))
        self.assertEqual(len(clicks), 1, "轮询等待页签高亮期间只点击 1 次")
        self.assertEqual(checks["n"], 3)
        self.assertLess(clock[0], 1.0)

        # 启动流程 Launch_Click 移除盲目 3 连点，同时保留慢加载容错次数
        launch = env.read_json(env.PIPELINE_DIR / "launch.json")
        self.assertNotIn("repeat", launch["Launch_Click"])
        self.assertLessEqual(launch["Launch_Click"]["post_delay"], 3000)
        self.assertGreaterEqual(launch["Launch_Click"]["max_hit"], 6)
        self.assertGreaterEqual(launch["Launch_Notice"]["max_hit"], 5)


if __name__ == "__main__":
    unittest.main()
