"""学园约会头像定位、Tweety 双版本弹窗、跨回调状态与配置一致性测试。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muv import date_vision, env, stop
from muv.actions import date
from muv.date_school import CampusInfo, dismiss_date_popups, dismiss_tweety_popup, is_tweety_popup
from muv.device import Box, CaptureError, Device
from muv.recover import recover_to_main


def word(text, x=100, y=100, w=120, h=24):
    return text, Box([x, y, w, h])


def _draw_circular_avatar(
    canvas: np.ndarray, char_name: str, point: tuple[int, int], *, with_heart: bool = False
) -> None:
    """在 1280×720 合成 BGR 画面上绘制 48px 圆形外框 + 36px 真实角色头像。"""
    entry = date_vision.resolve_character_entry(char_name)
    assert entry is not None, f"未找到角色模板：{char_name}"
    tpl = entry.templates[0]
    cx, cy = point
    yy, xx = np.ogrid[cy - 25 : cy + 25, cx - 25 : cx + 25]
    dist2 = (xx - cx) ** 2 + (yy - cy) ** 2
    ring = (dist2 <= 24 * 24) & (dist2 >= 18 * 18)
    canvas[cy - 25 : cy + 25, cx - 25 : cx + 25][ring] = (240, 175, 115)
    patch = canvas[cy - 18 : cy + 18, cx - 18 : cx + 18]
    patch[tpl.mask36] = tpl.bgr36[tpl.mask36]
    if with_heart:
        # 粉心（BGR: B=155, G=75, R=245）
        canvas[cy + 14 : cy + 28, cx - 26 : cx - 12] = (155, 75, 245)


def _synthetic_avatar_scene(
    char_name: str, point: tuple[int, int], *, with_heart: bool = False
) -> np.ndarray:
    """生成含单个角色头像的 1280×720 合成 BGR 画面。"""
    canvas = np.full((720, 1280, 3), 245, dtype=np.uint8)
    _draw_circular_avatar(canvas, char_name, point, with_heart=with_heart)
    return canvas


def _synthetic_tweety_with_pills() -> np.ndarray:
    """构造含底部两个粉色椭圆留言按钮的 1280×720 BGR Tweety 帧。"""
    canvas = np.full((720, 1280, 3), 240, dtype=np.uint8)
    # 两个粉色横条（BGR: R=248, G=110, B=150）
    canvas[602:626, 420:880] = (150, 110, 248)
    canvas[640:664, 420:880] = (150, 110, 248)
    return canvas


class DateVisionAndCatalogTests(unittest.TestCase):
    def test_catalog_and_interface_dropdown_are_consistent_and_legacy_area_removed(self):
        avatar_dir = ROOT / "resource" / "date_avatars"
        catalog = date_vision.load_catalog(avatar_dir)
        self.assertEqual(len(catalog), 25)
        for entry in catalog:
            self.assertTrue(entry.templates, f"{entry.name} 缺少模板")
            for tpl in entry.templates:
                path = avatar_dir / tpl.template_id
                self.assertTrue(path.is_file(), f"缺少头像文件 {path}")
                with Image.open(path) as img:
                    self.assertEqual(img.size, (36, 36))
                    self.assertEqual(img.mode, "RGBA")
                self.assertGreater(int(tpl.mask36.sum()), 400)

        iface = env.read_json(ROOT / "interface.json")
        options = iface["option"]
        self.assertNotIn("约会校区", options)
        self.assertNotIn("约会角色", options)
        slot_opts = [f"约会角色{i}" for i in range(1, 6)]
        date_task = next(t for t in iface["task"] if t["name"] == "学园约会")
        self.assertEqual(date_task["option"], ["约会次数", *slot_opts])

        pipe = env.read_json(ROOT / "resource" / "pipeline" / "date.json")
        self.assertNotIn("Date_Area", pipe)
        self.assertNotIn("Date_Character", pipe)
        for slot, opt_name in enumerate(slot_opts, start=1):
            self.assertIn(opt_name, options)
            char_opt = options[opt_name]
            self.assertEqual(char_opt["type"], "select")
            self.assertEqual(char_opt["default_case"], "自动（不指定）")
            cases = char_opt["cases"]
            self.assertEqual(cases[0]["name"], "自动（不指定）")
            node_name = f"Date_Character_{slot}"
            self.assertEqual(cases[0]["pipeline_override"][node_name]["custom_action_param"]["character"], "")
            self.assertEqual([c["name"] for c in cases[1:]], [e.name for e in catalog])
            self.assertIn(node_name, pipe)
            self.assertEqual(pipe[node_name]["action"], "Custom")
            self.assertEqual(pipe[node_name]["custom_action"], "TaskSettings")

    def test_avatar_detection_on_homepage_and_map_respects_heart_priority(self):
        # 1) 列表页「登场学员」行扫描
        home_img = _synthetic_avatar_scene("刘翠兰", (425, 354), with_heart=False)
        _draw_circular_avatar(home_img, "鸣泷七彩", (483, 354), with_heart=True)

        row_matches = date_vision.scan_homepage_row_avatars(home_img, 320, 390)
        self.assertEqual([m.name for m in row_matches], ["刘翠兰", "鸣泷七彩"])
        self.assertFalse(row_matches[0].has_heart)
        self.assertTrue(row_matches[1].has_heart)

        # 2) 地图特定角色精准定位
        map_img = _synthetic_avatar_scene("刘翠兰", (502, 432), with_heart=True)
        hits = date_vision.locate_character_on_map(map_img, "刘翠兰")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].point, (502, 432))
        self.assertTrue(hits[0].has_heart)
        self.assertGreater(hits[0].score, 0.95)
        self.assertEqual(date_vision.locate_character_on_map(map_img, "桃园梅露"), [])

        # 3) 地图蓝框气泡自动检测
        map_img[398:468, 462:542] = np.where(
            map_img[398:468, 462:542] == 245,
            255,
            map_img[398:468, 462:542],
        )
        # 气泡蓝框（BGR）
        map_img[398:404, 462:542] = (250, 175, 110)
        map_img[462:468, 462:542] = (250, 175, 110)
        map_img[398:468, 462:468] = (250, 175, 110)
        map_img[398:468, 536:542] = (250, 175, 110)
        bubble_hits = date_vision.detect_map_avatars(map_img)
        self.assertEqual(len(bubble_hits), 1)
        self.assertEqual(bubble_hits[0].name, "刘翠兰")
        self.assertLessEqual(abs(bubble_hits[0].point[0] - 502), 3)
        self.assertLessEqual(abs(bubble_hits[0].point[1] - 432), 3)

    def test_tweety_pink_pill_detector(self):
        img = _synthetic_tweety_with_pills()
        pills = date_vision.find_tweety_reply_pills(img)
        self.assertEqual(len(pills), 2)
        self.assertAlmostEqual(pills[0][1], 613, delta=2)
        self.assertAlmostEqual(pills[1][1], 651, delta=2)


class TweetyPopupTests(unittest.TestCase):
    def setUp(self):
        stop.bind_context(None)
        stop.reset_stop()

    def test_tweety_reply_choice_scrolls_and_picks_message_before_closing(self):
        top_feed = np.full((720, 1280, 3), 240, dtype=np.uint8)
        top_feed[200:320, 400:900] = (180, 180, 180)
        bottom_feed = _synthetic_tweety_with_pills()

        game = SimpleNamespace(
            shot=Mock(side_effect=[top_feed, bottom_feed, np.full((720, 1280, 3), 240, dtype=np.uint8), bottom_feed]),
            ocr=Mock(
                side_effect=[
                    [word("Tweety", 600, 45), word("主界面", 180, 300), word("米莉，误吃了辛辣点心", 420, 260, 300, 30)],
                    [
                        word("Tweety", 600, 45),
                        word("请选择留言", 420, 575, 110, 22),
                        word("哈莉特了解得挺透彻的嘛。", 430, 604, 240, 22),
                        word("其实辣味并不是一种味觉哦。", 430, 642, 240, 22),
                    ],
                    [word("Tweety", 600, 45), word("谢谢，已经不辣了", 420, 540, 220, 24)],
                    [word("学园场景", 120, 35), word("区域详情", 510, 180)],
                    [word("学园场景", 120, 35), word("区域详情", 510, 180)],
                ]
            ),
            tap=Mock(),
            swipe=Mock(),
            shell=Mock(),
            has=Device.has,
            find=Device.find,
        )
        log = Mock()
        self.assertTrue(dismiss_date_popups(game, log))
        game.swipe.assert_called_once()
        tapped = [call.args[:2] for call in game.tap.call_args_list]
        self.assertEqual(tapped[0], (550, 615))  # 点击第一条留言选项
        self.assertEqual(tapped[-1], (1235, 38))  # 留言后点右上角 X 关闭

    def test_tweety_view_only_scrolls_to_bottom_and_closes_without_reply(self):
        # 两次滑动前后画面不变 → 已滑到底，无留言选项，直接关闭
        static_feed = np.full((720, 1280, 3), 230, dtype=np.uint8)
        game = SimpleNamespace(
            shot=Mock(side_effect=[static_feed, static_feed]),
            ocr=Mock(
                side_effect=[
                    [word("Tweety", 600, 45), word("主界面", 180, 300), word("单独", 180, 370)],
                    [word("Tweety", 600, 45), word("主界面", 180, 300), word("单独", 180, 370)],
                    [word("学园场景", 120, 35), word("区域详情", 510, 180)],
                ]
            ),
            tap=Mock(),
            swipe=Mock(),
            shell=Mock(),
            has=Device.has,
            find=Device.find,
        )
        log = Mock()
        self.assertTrue(dismiss_tweety_popup(game, log))
        game.swipe.assert_called_once()
        self.assertEqual(game.tap.call_args_list[0].args[:2], (1235, 38))

    def test_recover_dismisses_tweety_reply_popup_cleanly(self):
        # 恢复途中遇到卡在 Tweety 选择留言界面，能够选留言 → 关弹窗 → 回到主界面
        home_texts = [word(t, 300 + i * 90, 668, 60, 30) for i, t in enumerate(env.MAIN_TABS)] + [
            word("总战力 490164", 200, 60),
            word("礼物", 1210, 220),
        ]
        blank = np.full((720, 1280, 3), 120, dtype=np.uint8)
        frames = [
            (
                _synthetic_tweety_with_pills(),
                [
                    word("Tweety", 600, 45),
                    word("主界面", 180, 300),
                    word("单独", 180, 370),
                    word("哈丽特", 420, 220),
                    word("米莉亚姆", 420, 350),
                    word("请选择留言", 420, 575, 110, 22),
                    word("太好了", 430, 604, 160, 22),
                ],
            ),
            (blank, [word("Tweety", 600, 45)]),
            (blank, home_texts),
            (blank, home_texts),
            (blank, home_texts),
        ]
        taps = []
        idx = {"i": 0}

        def _shot():
            i = min(idx["i"], len(frames) - 1)
            idx["i"] += 1
            return frames[i][0]

        def _ocr(img=None, roi=None, entry="_OCRScan", dismiss_popups=True):
            i = min(max(0, idx["i"] - 1), len(frames) - 1)
            return frames[i][1]

        fake_game = SimpleNamespace(
            shot=_shot,
            ocr=_ocr,
            tap=lambda x, y, d=0.6: taps.append((x, y)),
            tap_text=lambda *a, **kw: False,
            swipe=lambda *a, **kw: None,
            shell=lambda *a, **kw: None,
            is_blank=lambda img: False,
            dismiss_popup=lambda img: False,
            has=Device.has,
            find=Device.find,
            texts=Device.texts,
            on_main_page=lambda t: Device.on_main_page(
                SimpleNamespace(has=Device.has, home_menu_open=Device.home_menu_open), t
            ),
            home_menu_open=Device.home_menu_open,
            on_title=lambda t, img=None: False,
            game_running=lambda: True,
            foreground=lambda: "mCurrentFocus=Window{com.erolabs.kms.muvluvgg}",
            settings=SimpleNamespace(package_name=lambda: "com.erolabs.kms.muvluvgg"),
        )
        self.assertTrue(recover_to_main(fake_game, timeout=10, allow_restart=False))
        self.assertIn((510, 615), taps)
        self.assertIn((1235, 38), taps)


class DatePipelineTests(unittest.TestCase):
    def setUp(self):
        date._DATE_RUNS.clear()
        stop.bind_context(None)
        stop.reset_stop()
        self.addCleanup(date._DATE_RUNS.clear)
        self.context = SimpleNamespace(
            tasker=SimpleNamespace(stopping=False),
            set_anchor=Mock(return_value=True),
            get_node_data=Mock(
                side_effect=lambda node: {"custom_action_param": '{"character":"刘翠兰"}'}
                if node == "Date_Character_1"
                else {"custom_action_param": '{"character":""}'}
            ),
        )
        self.args = SimpleNamespace(
            task_detail=SimpleNamespace(task_id=80),
            custom_action_param={"times": 1},
        )
        self.map_img = _synthetic_avatar_scene("刘翠兰", (499, 432), with_heart=False)
        self.game = SimpleNamespace(
            shot=Mock(return_value=self.map_img),
            ocr=Mock(),
            tap=Mock(),
            swipe=Mock(),
            shell=Mock(),
            has=Device.has,
            find=Device.find,
            is_blank=Mock(return_value=False),
        )

    def test_pipeline_locates_preset_character_picks_matching_card_and_settles_tweety(self):
        scala_info = CampusInfo(
            name="斯卡拉校区",
            row_point=(500, 354),
            avatars=[date_vision.AvatarMatch(name="刘翠兰", point=(542, 354), score=0.98, has_heart=False)],
            has_heart=False,
        )
        self.game.ocr.side_effect = [
            # 1) plan_visits: 读取剩余次数
            [word("今日剩余次数"), word("1/5", 230)],
            # 2) plan_visits loop: 检查是否在校区地图上
            [word("区域详情")],
            # 3) open_visit -> dismiss_date_popups: 当前无遮挡弹窗
            [word("区域详情")],
            # 4) open_visit: 点击地图气泡 → 多角色选择页（左=菲·德雷泽, 中=刘翠兰, 右=菲·德雷泽）
            [
                word("请选择想要约会的角色", 450, 120),
                word("菲·德雷泽", 310, 210),
                word("刘翠兰", 590, 210),
                word("菲·德雷泽", 870, 210),
                word("约会", 310, 647),
                word("约会", 590, 647),
                word("约会", 870, 647),
            ],
            # 4) open_visit: 确认弹窗
            [word("是否与所选学员进行约会"), word("剩余次数 1"), word("刘翠兰", 420, 240)],
            # 5) story_step #1: 剧情分支选项
            [word("喜欢这个选择", 650, 320)],
            # 6) story_step #2: 直接以 LEVEL UP 好感度结束
            [word("LEVEL UP"), word("好感度")],
            # 7) settle -> dismiss_date_popups: 先点掉 LEVEL UP
            [word("LEVEL UP"), word("好感度")],
            # 8) settle -> dismiss_date_popups: 随后弹出 Tweety（请选择留言版）
            [
                word("Tweety", 600, 45),
                word("请选择留言", 420, 575, 110, 22),
                word("很开心能和刘翠兰约会！", 430, 604, 240, 22),
            ],
            # 9) Tweety 回复后仍在 Tweety → 点 X
            [word("Tweety", 600, 45), word("谢谢支持", 420, 540)],
            # 10) X 后关闭完成
            [word("区域详情")],
            # 11) settle 之后下一轮检查剩余次数
            [word("区域详情"), word("今日剩余次数 0")],
            # 12) back_to_school 后再次读剩余次数
            [word("学园场景"), word("今日剩余次数 0")],
        ]

        date_module = "muv.actions.date"
        with patch(f"{date_module}.Device", return_value=self.game), \
             patch(f"{date_module}.recover_task", return_value=True), \
             patch.object(date.DateSchool, "open_school", return_value=True), \
             patch.object(date.DateSchool, "scan_campuses", return_value=[scala_info]), \
             patch.object(date.DateSchool, "open_area", return_value=True) as area, \
             patch.object(date.DateSchool, "back_to_school"):
            self.assertTrue(date.DateRun().run(self.context, self.args))
            self.assertEqual(date._DATE_RUNS[80].character, "刘翠兰")

            self.assertTrue(date.DateVisit().run(self.context, self.args))
            self.context.set_anchor.assert_called_with("Date_Finish", "Date_Story")
            area.assert_called_once_with("斯卡拉校区")

            taps = [c.args[:2] for c in self.game.tap.call_args_list]
            # 精确点击地图上刘翠兰头像坐标
            self.assertEqual(taps[0], (499, 432))
            # 在多角色选择页精确挑选中间「刘翠兰」的「约会」按钮（x=650, 对应 word("刘翠兰", 590, w=120) -> center 650）
            self.assertEqual(taps[1], (650, 659))
            # 点击确认约会
            self.assertEqual(taps[2], date.CONFIRM_OK)

            self.assertTrue(date.DateStory().run(self.context, self.args))
            self.context.set_anchor.assert_called_with("Date_Settle", "Date_Story")
            self.assertTrue(date.DateStory().run(self.context, self.args))
            self.context.set_anchor.assert_called_with("Date_Settle", "Date_Settle")

            self.assertTrue(date.DateSettle().run(self.context, self.args))
            self.assertTrue(date.DateSettle().run(self.context, self.args))
            self.assertEqual(date._DATE_RUNS[80].done, ["刘翠兰"])

            # 验证在结算里选中了 Tweety 留言并关闭 Tweety
            all_taps = [c.args[:2] for c in self.game.tap.call_args_list]
            self.assertIn((550, 615), all_taps)
            self.assertIn((1235, 38), all_taps)

            self.assertTrue(date.DateVisit().run(self.context, self.args))
            self.context.set_anchor.assert_called_with("Date_Finish", "Date_Finish")
            self.assertNotIn(80, date._DATE_RUNS)

        self.assertEqual(sum(c.args[:2] == date.CONFIRM_OK for c in self.game.tap.call_args_list), 1)

    def test_story_ending_directly_on_tweety_transitions_to_settle(self):
        runner = date.DateRunner(self.game, character="哈丽特·米尔斯")
        self.game.ocr.return_value = [word("Tweety", 600, 45), word("请选择留言", 420, 575)]
        self.assertIs(runner.story_step(), date.VisitResult.SETTLE)

    def test_open_visit_choose_screen_with_zero_ocr_buttons_falls_back_cleanly(self):
        runner = date.DateRunner(self.game, character="刘翠兰")
        self.game.ocr.side_effect = [
            [word("区域详情")],
            [word("请选择想要约会的角色", 450, 120)],
            [word("是否与所选学员进行约会"), word("剩余次数 0")],
        ]
        res = runner.open_visit(date.VisitTarget("斯卡拉校区", (499, 432), "刘翠兰"), confirm=False)
        self.assertIs(res, date.VisitResult.ZERO)
        taps = [c.args[:2] for c in self.game.tap.call_args_list]
        self.assertIn(date.CHOOSE_BUTTONS[0], taps)
        self.assertEqual(taps[-1], date.CONFIRM_CANCEL)

    def test_multi_preset_characters_schedule_across_slots_and_reuse_same_campus(self):
        loc_img = _synthetic_avatar_scene("芙露特·梅尔维", (722, 273), with_heart=True)
        _draw_circular_avatar(loc_img, "蕾拉·詹金斯", (776, 273), with_heart=False)
        scala_info = CampusInfo(
            name="斯卡拉校区",
            row_point=(500, 354),
            avatars=[date_vision.AvatarMatch(name="刘翠兰", point=(542, 354), score=0.98, has_heart=False)],
        )
        loc_info = CampusInfo(
            name="LOC校区",
            row_point=(500, 598),
            avatars=[
                date_vision.AvatarMatch(name="芙露特·梅尔维", point=(424, 598), score=0.95, has_heart=True),
                date_vision.AvatarMatch(name="蕾拉·詹金斯", point=(483, 598), score=0.95, has_heart=False),
            ],
            has_heart=True,
        )
        multi_ctx = SimpleNamespace(
            tasker=SimpleNamespace(stopping=False),
            set_anchor=Mock(return_value=True),
            get_node_data=Mock(
                side_effect=lambda node: {
                    "Date_Character_1": {"custom_action_param": '{"character":"刘翠兰"}'},
                    "Date_Character_2": {"custom_action_param": '{"character":"芙露特·梅尔维"}'},
                    "Date_Character_3": {"custom_action_param": '{"character":"蕾拉·詹金斯"}'},
                }.get(node, {"custom_action_param": '{"character":""}'})
            ),
        )
        multi_args = SimpleNamespace(task_detail=SimpleNamespace(task_id=81), custom_action_param={"times": 3})
        game = SimpleNamespace(
            shot=Mock(side_effect=[self.map_img, loc_img, loc_img]),
            ocr=Mock(),
            tap=Mock(),
            swipe=Mock(),
            shell=Mock(),
            has=Device.has,
            find=Device.find,
            is_blank=Mock(return_value=False),
        )
        with patch("muv.actions.date.Device", return_value=game), \
             patch("muv.actions.date.recover_task", return_value=True):
            self.assertTrue(date.DateRun().run(multi_ctx, multi_args))
            runner = date._DATE_RUNS[81]
            self.assertEqual(runner.characters, ["刘翠兰", "芙露特·梅尔维", "蕾拉·詹金斯"])

        game.ocr.side_effect = [
            [word("今日剩余次数"), word("3/5", 230)],
            [word("区域详情")],
            [word("区域详情"), word("今日剩余次数 2")],
            [word("学园场景"), word("今日剩余次数 2")],
            [word("区域详情")],
            [word("区域详情"), word("今日剩余次数 1")],
            [word("区域详情")],
            [word("区域详情"), word("今日剩余次数 0")],
            [word("学园场景"), word("今日剩余次数 0")],
        ]
        yielded: list[date.VisitTarget] = []
        with patch.object(runner.school, "open_school", return_value=True), \
             patch.object(runner.school, "scan_campuses", return_value=[scala_info, loc_info]), \
             patch.object(runner.school, "open_area", return_value=True) as area, \
             patch.object(runner.school, "back_to_school"):
            nxt = None
            while True:
                try:
                    t = runner.visits.send(nxt)
                except StopIteration as done:
                    self.assertTrue(done.value)
                    break
                yielded.append(t)
                runner.done.append(t.character_name)
                nxt = date.VisitResult.DONE

        self.assertEqual([t.character_name for t in yielded], ["刘翠兰", "芙露特·梅尔维", "蕾拉·詹金斯"])
        # 同在 LOC 校区的两位预设角色只进一次 LOC 校区地图
        self.assertEqual([c.args[0] for c in area.call_args_list], ["斯卡拉校区", "LOC校区"])

    def test_zero_quota_selfcheck_never_confirms(self):
        campus = CampusInfo(
            name="斯卡拉校区",
            row_point=(500, 354),
            avatars=[date_vision.AvatarMatch(name="刘翠兰", point=(542, 354), score=0.98, has_heart=False)],
        )
        runner = date.DateRunner(self.game, character="刘翠兰", selfcheck=True)
        # 3) zero_quota_selfcheck
        self.game.ocr.side_effect = [
            [word("今日剩余次数 0")],
            [word("区域详情")],
            [word("区域详情")],
            [word("是否与所选学员进行约会")],
        ]
        with patch.object(runner.school, "open_school", return_value=True), \
             patch.object(runner.school, "scan_campuses", return_value=[campus]), \
             patch.object(runner.school, "open_area", return_value=True), \
             patch.object(runner.school, "back_to_school"):
            with self.assertRaises(StopIteration) as result:
                next(runner.visits)
        self.assertTrue(result.exception.value)
        self.assertEqual(self.game.tap.call_args.args[:2], date.CONFIRM_CANCEL)
        self.assertFalse(runner.done)

    def test_disconnect_and_capture_failure_leave_pipeline_to_resume(self):
        for frame in ("network", "capture"):
            with self.subTest(frame=frame):
                runner = date.DateRunner(self.game)
                date._DATE_RUNS[80] = runner
                self.game.ocr.return_value = [word("连接超时")]
                self.game.shot.side_effect = CaptureError("capture") if frame == "capture" else None
                with patch("muv.actions.date.Device", return_value=self.game):
                    self.assertFalse(date.DateStory().run(self.context, self.args))
                self.assertNotIn(80, date._DATE_RUNS)
        self.context.set_anchor.assert_not_called()
        self.game.tap.assert_not_called()
