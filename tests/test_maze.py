import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muv.device import Box, Device
from muv.maze import Maze, BTN_ROUTE_CONFIRM
from muv import maze_vision as vision
from muv.maze_navigation import leave_shop
from muv.recover import leave_maze
from muv.actions.maze_run import MazeRun


def text(value, x=0, y=0, w=100, h=22):
    return value, Box([x, y, w, h])


def route_frame(left):
    image = np.full((720, 1280, 3), (40, 80, 30), dtype=np.uint8)
    image[70:575, left:left + 220] = (200, 95, 25)  # 当前蓝色列
    # 彩色已走过的 BOSS 在另一列，不能成为候选。
    other = 35 if left > 270 else 650
    image[255:400, other:other + 210] = (30, 80, 190)
    texts = [text("SELECT", left + 60, 60), text("REST", left + 5, 100),
             text("BATTLE", left + 5, 400), text("BOSS BATTLE", other + 10, 250),
             text("BATTLE", 930, 100)]  # 右侧详情也必须排除
    return image, texts


class MazeVisionTests(unittest.TestCase):
    def test_optional_support_type_and_attribute_screens(self):
        for word in ("外援类型", "外援属性"):
            texts = [text("请选择想要编入的" + word), text("物理型"),
                     text("探索状况", 900, 650), text("离开", 1120, 655, 56, 30)]
            self.assertEqual(vision.optional_event(texts), "support_type_exit")
            self.assertEqual(vision.event_exit_point(texts), (1148, 670))

    def test_exchange_survives_split_ocr_and_missing_english_title(self):
        texts = [text("选择一个想用"), text("龙宫矿交换的"), text("遗物吧"),
                 text("购买"), text("离开", 1100, 650)]
        self.assertEqual(vision.optional_event(texts), "transmission_exit")
        self.assertIsNone(vision.optional_event([text("遗物选择"), text("购买")]))

    def test_select_column_moves_without_selecting_other_colored_nodes(self):
        for left in (30, 290, 410, 650):
            image, texts = route_frame(left)
            column = vision.select_column(image, texts)
            self.assertIsNotNone(column)
            choices = vision.route_choices(image, texts, column)
            self.assertEqual([choice.kind for choice in choices], ["rest", "battle"])
            self.assertTrue(all(left <= choice.x <= left + 220 for choice in choices))

    def test_unconfirmed_column_never_falls_back_to_rightmost_colored_node(self):
        # 没有 SELECT 也没有蓝光带 → 不能猜列；有 SELECT 时按列宽兜底是允许的。
        image, texts = route_frame(410)
        image[:] = (40, 80, 30)
        self.assertIsNone(vision.select_column(image, []))
        self.assertIsNotNone(vision.select_column(image, texts))

    def test_cards_can_partly_occlude_the_current_blue_column(self):
        image, texts = route_frame(350)
        image[70:400, 415:480] = (30, 70, 50)
        column = vision.select_column(image, texts)
        self.assertIsNotNone(column)
        self.assertLess(column.left, 415)
        self.assertGreater(column.right, 480)

    def test_rest_threshold_and_unknown_hp(self):
        choices = [vision.RouteChoice("boss", 460, 180), vision.RouteChoice("rest", 460, 480)]
        self.assertEqual(vision.choose_route(choices, 29, 30).kind, "rest")
        self.assertEqual(vision.choose_route(choices, 30, 30).kind, "rest")
        self.assertEqual(vision.choose_route(choices, 31, 30).kind, "boss")
        self.assertEqual(vision.choose_route(choices, 40, 50).kind, "rest")
        self.assertIsNone(vision.choose_route(choices, None, 30))
        self.assertEqual(vision.choose_route([choices[0]], None, 30).kind, "boss")

    def test_single_route_column_proceeds_when_party_hp_is_unknown(self):
        image = np.full((720, 1280, 3), (40, 80, 30), dtype=np.uint8)
        image[70:575, 641:867] = (200, 95, 25)
        texts = [text("BOSS_BATTLE", 653, 244, 183, 24), text("SELECT", 716, 312, 84, 25)]

        class FakeGame:
            has = staticmethod(Device.has)

            def __init__(self):
                self.clicks = []

            def tap(self, x, y, delay):
                self.clicks.append((x, y))

            def ocr(self, **_):
                return [text("SELECT", 716, 312, 84, 25)]

        for hp_reading in (None, 20):
            with self.subTest(hp=hp_reading):
                game = FakeGame()
                maze = Maze(game)
                maze.read_party_hp = lambda img, txts, val=hp_reading: val
                maze.read_route_choices = vision.route_choices
                self.assertTrue(maze.choose_route(image, texts))
                self.assertEqual(game.clicks[-1], BTN_ROUTE_CONFIRM)

    def test_combat_priority_above_rest_threshold(self):
        choices = [vision.RouteChoice(kind, 460, 180) for kind in
                   ("rest", "event", "battle", "risky", "boss")]
        self.assertEqual(vision.choose_route(choices, 100, 30).kind, "boss")
        self.assertEqual(vision.choose_route(choices[:-1], 100, 30).kind, "risky")
        self.assertEqual(vision.choose_route(choices[:-2], 100, 30).kind, "battle")

    def test_actual_cave_background_and_three_card_column(self):
        for name, texts, kinds in (
            ("maze_cave_route.png", [text("SELECT", 405, 63, 95, 19),
                                    text("RISKY", 346, 244), text("BATTLE", 642, 84)], ["risky"]),
            ("maze_three_routes.png", [text("SELECT", 414, 60, 96, 22), text("RISKY", 358, 87),
                                      text("REST", 357, 248), text("EVENT", 356, 407)],
             ["risky", "rest", "event"]),
        ):
            fixture = Path(__file__).parent / "fixtures" / name
            if not fixture.is_file():
                self.skipTest("需要本机游戏截图")
            image = np.array(Image.open(fixture))[:, :, ::-1]
            column = vision.select_column(image, texts)
            self.assertIsNotNone(column, name)
            self.assertLess(column.left, 360)
            self.assertGreater(column.right, 550)
            self.assertEqual([c.kind for c in vision.route_choices(image, texts, column)], kinds)

    def test_live_route_column_survives_fragmented_light_band_and_missing_select(self):
        """实机列框被卡面截断 / 发光 SELECT 漏读时，仍要定位到当前列并给出候选。"""
        fixture = Path(__file__).parent / "fixtures" / "maze_live_three_cards.png"
        if not fixture.is_file():
            self.skipTest("需要本机游戏截图")
        image = np.array(Image.open(fixture))[:, :, ::-1]
        texts = [text("SELECT", 393, 60, 100, 22),
                 text("RISKY", 352, 87, 74, 18), text("BATTLE", 430, 87, 100, 18),
                 text("BATTLE", 352, 247, 90, 20), text("BATTLE", 350, 410, 90, 20),
                 text("BATTLE", 60, 247, 90, 20), text("REST", 655, 410, 70, 20),
                 text("中断探索", 938, 641, 84, 27)]
        column = vision.select_column(image, texts)
        self.assertIsNotNone(column)
        self.assertTrue(column.left <= 430 <= column.right)
        self.assertEqual([c.kind for c in vision.route_choices(image, texts, column)],
                         ["risky", "battle", "battle"])
        # SELECT 整行漏读：蓝色列自身就能定位，不能再退回 route_wait 死等。
        silent = [item for item in texts if not vision.is_select_label(item[0])]
        fallback = vision.select_column(image, silent)
        self.assertIsNotNone(fallback)
        self.assertTrue(fallback.left <= 430 <= fallback.right)
        self.assertEqual([c.kind for c in vision.route_choices(image, silent, fallback)],
                         ["risky", "battle", "battle"])

    def test_live_two_card_column_keeps_rest_below_select(self):
        fixture = Path(__file__).parent / "fixtures" / "maze_live_two_cards.png"
        if not fixture.is_file():
            self.skipTest("需要本机游戏截图")
        image = np.array(Image.open(fixture))[:, :, ::-1]
        texts = [text("SELECT", 408, 60, 100, 22),
                 text("RISKY", 352, 87, 74, 18), text("BATTLE", 430, 87, 100, 18),
                 text("REST", 358, 418, 70, 20),
                 text("BATTLE", 655, 87, 90, 20), text("EVENT", 655, 412, 80, 20)]
        column = vision.select_column(image, texts)
        self.assertIsNotNone(column)
        choices = vision.route_choices(image, texts, column)
        self.assertEqual([c.kind for c in choices], ["risky", "rest"])
        self.assertEqual(vision.choose_route(choices, 25, 30).kind, "rest")
        self.assertEqual(vision.choose_route(choices, 100, 30).kind, "risky")

    def test_code_stamp_flags_a_running_process_with_stale_code(self):
        from muv.actions.maze_run import code_stamp
        self.assertIn("maze_vision.py", code_stamp())
        with patch("os.path.exists", return_value=True), \
                patch("os.path.getmtime", return_value=vision.LOADED_AT + 3600):
            self.assertIn("重启", code_stamp())

    def test_hp_ignores_event_buffs_and_parses_joined_enlarged_row(self):
        values = vision.hp_values([text("HP提升14%", 910, 180), text("HP29%", 295, 670),
                                   text("HP83%", 500, 670), text("1", 381, 676)])
        self.assertEqual(values, [29, 83])
        self.assertEqual(min(values), 29)
        row = [text("HP73%HP92%HP83%HP69%HP83%")]
        self.assertEqual(vision.hp_values(row, roster_only=False), [73, 92, 83, 69, 83])
        mixed = [text("HP100%100%90%HP97%1100%")]
        self.assertEqual(vision.hp_values(mixed, roster_only=False), [100, 100, 90, 97])
        self.assertEqual(vision.hp_values([text("90", 641, 665, 19, 11)]), [90])

    def test_enlarged_hp_scan_keeps_low_reading_from_full_frame(self):
        detail = SimpleNamespace(hit=True, all_results=[
            SimpleNamespace(text="HP85%HP90%", box=[0, 0, 100, 20])])
        game = SimpleNamespace(context=SimpleNamespace(run_recognition=lambda *args: detail))
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.assertEqual(Maze(game).read_party_hp(image, [text("HP29%", 295, 670)]), 29)

    def test_default_card_band_when_every_route_name_is_missed(self):
        image, texts = route_frame(410)
        unnamed = [item for item in texts if vision.route_kind(item[0]) is None]

        class FakeGame:
            has = staticmethod(Device.has)

            def __init__(self, selected):
                self.clicks = []
                self.selected = selected

            def tap(self, x, y, delay):
                self.clicks.append((x, y))

            def ocr(self, **_):
                return self.selected

        game = FakeGame([])
        maze = Maze(game)
        maze.read_party_hp = lambda image, texts: 100
        maze.read_route_choices = vision.route_choices
        self.assertFalse(maze.choose_route(image, unnamed))
        self.assertEqual([y for _x, y in game.clicks], list(vision.DEFAULT_CARD_Y))
        self.assertNotIn(BTN_ROUTE_CONFIRM, game.clicks)

        # 默认带命中后要真的下发「路线选择」。
        game = FakeGame([text("SELECT", 465, 118, 84, 22)])
        maze = Maze(game)
        maze.read_party_hp = lambda image, texts: 100
        maze.read_route_choices = vision.route_choices
        self.assertTrue(maze.choose_route(image, unnamed))
        self.assertEqual(game.clicks[-1], BTN_ROUTE_CONFIRM)

    def test_no_confirmation_click_until_target_select_marker_is_seen(self):
        image, texts = route_frame(410)

        class FakeGame:
            has = staticmethod(Device.has)

            def __init__(self):
                self.clicks = []
                self.selected = []

            def tap(self, x, y, delay):
                self.clicks.append((x, y))

            def ocr(self, **_):
                return self.selected

        game = FakeGame()
        maze = Maze(game)
        maze.read_party_hp = lambda image, texts: 20
        maze.read_route_choices = vision.route_choices
        self.assertFalse(maze.choose_route(image, texts))
        self.assertNotIn(BTN_ROUTE_CONFIRM, game.clicks)
        game.selected = [text("SELEC", 465, 165)]
        self.assertTrue(maze.choose_route(image, texts))
        self.assertEqual(game.clicks[-1], BTN_ROUTE_CONFIRM)


class MazeExitTests(unittest.TestCase):
    shop = [text("调装"), text("购买倍率", 1000, 110),
            text("中断探索", 930, 643), text("完成", 1130, 644, 60, 28)]
    home = [text("探索准备")]

    def test_shop_done_is_to_the_right_of_interrupt(self):
        self.assertEqual(vision.shop_done_point(self.shop), (1160, 658))
        self.assertIsNone(vision.shop_done_point([text("中断探索", 930, 643)]))

    def test_completion_requires_confirmation_then_home(self):
        frames = [self.shop, self.shop + [text("确定要结束探索？还有剩余龙宫矿"),
                             text("取消", 400, 540), text("确定", 750, 540, 60, 28)], self.home]

        class Game:
            has = staticmethod(Device.has)
            texts = staticmethod(Device.texts)
            on_main_page = staticmethod(lambda texts: False)

            def __init__(self):
                self.index, self.clicks = 0, []

            def ocr(self, **_):
                return frames[self.index]

            def tap(self, x, y, delay):
                self.clicks.append((x, y))
                self.index += 1

        game = Game()
        self.assertTrue(leave_shop(game))
        self.assertEqual(game.clicks, [(1160, 658), (780, 554)])

    def test_recovery_detects_shop_before_interrupt_exploration(self):
        frames = iter([self.shop, [text("首页")]])
        game = SimpleNamespace(ocr=lambda **_: next(frames), has=Device.has,
                               on_main_page=lambda texts: Device.has(texts, "首页"))
        with patch("muv.recover.leave_shop", return_value=True) as complete:
            self.assertTrue(leave_maze(game))
            complete.assert_called_once_with(game)

    def test_shop_routes_exchange_and_upgrades_through_separate_service(self):
        # 兑换完剩余龙宫矿 > 0 → 紧接着去升基建（遇到强化素材不足即停）
        frames = iter([
            [text("120", 1180, 30)],
            [text("强化素材不足", 400, 400)],
        ])
        game = SimpleNamespace(ocr=lambda **_: next(frames), has=Device.has)
        maze = Maze(game)
        with patch("muv.maze_shop.leave_shop", return_value=True) as leave, \
             patch("muv.maze_shop.MazeShop.tap_section", return_value=True) as section, \
             patch("muv.maze_shop.MazeShop.tap_subtab", return_value=True), \
             patch("muv.maze_shop.MazeShop.exchange_daily") as exchange:
            self.assertTrue(maze.shop({"技能报告I": "勇猛"}))
            self.assertEqual([c.args[0] for c in section.call_args_list], ["每日", "类型装备"])
            exchange.assert_called_once_with("技能报告I", "勇猛")
            leave.assert_called_once_with(game)

        # 兑换完龙宫矿为 0 → 跳过基建升级，直接退出商店
        game_zero = SimpleNamespace(ocr=lambda **_: [text("0", 1180, 30)], has=Device.has)
        maze_zero = Maze(game_zero)
        with patch("muv.maze_shop.leave_shop", return_value=True) as leave, \
             patch("muv.maze_shop.MazeShop.tap_section", return_value=True) as section, \
             patch("muv.maze_shop.MazeShop.tap_subtab", return_value=True), \
             patch("muv.maze_shop.MazeShop.exchange_daily") as exchange:
            self.assertTrue(maze_zero.shop({"技能报告I": "勇猛"}))
            section.assert_called_once_with("每日")
            exchange.assert_called_once_with("技能报告I", "勇猛")
            leave.assert_called_once_with(game_zero)

        # 未选兑换 → 直接升基建
        game_plain = SimpleNamespace(ocr=lambda **_: [text("强化素材不足", 400, 400)], has=Device.has)
        maze_plain = Maze(game_plain)
        with patch("muv.maze_shop.leave_shop", return_value=True) as leave, \
             patch("muv.maze_shop.MazeShop.tap_section", return_value=True) as section, \
             patch("muv.maze_shop.MazeShop.tap_subtab", return_value=True), \
             patch("muv.maze_shop.MazeShop.exchange_daily") as exchange:
            self.assertTrue(maze_plain.shop({}))
            section.assert_called_once_with("类型装备")
            exchange.assert_not_called()
            leave.assert_called_once_with(game_plain)

    @staticmethod
    def exchange_frames(page, material, quota, coin, price=20, wrong_tab=False, buy_label="购买"):
        from muv.maze_shop import DAILY_BUY_POINTS, SHOP_SUBTABS

        section = text("每日", 62, 220, 40, 24)
        page_x, page_y = next(pos for name, pos, _ in SHOP_SUBTABS["每日"] if name == page)
        tab = text(page, page_x - 24, page_y - 12, 48, 24)
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        for x, y in (section[1].center(), tab[1].center()):
            if not wrong_tab or x < 150:
                image[y-14:y+14, x-55:x+55] = (255, 175, 20)
        x, y = DAILY_BUY_POINTS[material]
        words = [section, tab, text(f"今日购买次数:{quota}/14", 200, 600), text(str(coin), 1180, 30),
                 text(material, x - 145, y - 24), text(f"价格:{price}", x - 90, y + 14),
                 text(buy_label, x - 20, y - 10, 40, 20)]
        return image, words

    @staticmethod
    def exchange_shop(frames):
        from muv.maze_shop import MazeShop
        clicks = []
        current = []

        def shot():
            image, words = next(frames)
            current[:] = words
            return image

        game = SimpleNamespace(settings=SimpleNamespace(dry_run=False), has=Device.has,
                               shot=shot, ocr=lambda frame, **_: current,
                               tap=lambda x, y, *_: clicks.append((x, y)))
        shop = MazeShop(game, {}, SimpleNamespace(inf=lambda *a: None, wrn=lambda *a: None))
        return shop, clicks

    def test_daily_exchange_checks_each_product_and_continues_after_confirmed_purchase(self):
        from muv.maze_shop import DAILY_BUY_POINTS
        for material, point in DAILY_BUY_POINTS.items():
            with self.subTest(material=material):
                frames = iter(self.exchange_frames("技能报告I", material, q, c)
                              for q, c in ((2, 320), (1, 300), (1, 300), (0, 280), (0, 280)))
                shop, clicks = self.exchange_shop(frames)
                self.assertEqual(shop.exchange_daily("技能报告I", material), 2)
                self.assertEqual(clicks, [point, point])

    def test_shop_missing_ocr_wrong_tab_wrong_item_and_no_resources_do_not_buy(self):
        for name, want, frame in (
            ("empty", "勇猛", (np.zeros((720, 1280, 3), dtype=np.uint8), [])),
            ("wrong tab", "勇猛", self.exchange_frames("技能报告I", "勇猛", 3, 500, wrong_tab=True)),
            ("wrong item", "勇猛", self.exchange_frames("技能报告I", "聪慧", 3, 500)),
            ("short on currency", "聪慧", self.exchange_frames("技能报告I", "聪慧", 3, 10)),
            ("zero limit", "聪慧", self.exchange_frames("技能报告I", "聪慧", 0, 500)),
        ):
            with self.subTest(name=name):
                shop, clicks = self.exchange_shop(iter([frame]))
                self.assertEqual(shop.exchange_daily("技能报告I", want), 0)
                self.assertEqual(clicks, [])

    def test_shop_unknown_result_does_not_retry_or_upgrade(self):
        frame = self.exchange_frames("磁盘", "机敏", 3, 500)
        shop, clicks = self.exchange_shop(iter([frame, *[(frame[0], [])] * 4]))
        with patch("muv.maze_shop.sleep"), patch.object(shop, "upgrade_infrastructure") as upgrade:
            self.assertEqual(shop.exchange_daily("磁盘", "机敏"), 0)
            self.assertFalse(shop.shop({"磁盘": "机敏"}))
            upgrade.assert_not_called()
        self.assertEqual(len(clicks), 1)

    def test_shop_confirmation_must_match_product_and_price(self):
        valid = self.exchange_frames("技能报告I", "勇猛", 1, 500)
        dialog = [text("是否购买", 450, 250), text("技能报告I·聪慧", 480, 350),
                  text("价格:20", 500, 400), text("确认", 700, 520)]
        shop, clicks = self.exchange_shop(iter([valid, (valid[0], dialog)]))
        self.assertEqual(shop.exchange_daily("技能报告I", "勇猛"), 0)
        self.assertEqual(len(clicks), 1)

    def test_shop_real_ocr_subtab_variants_and_plain_price_below_buy(self):
        # Real game OCR reads 技能报告Ⅰ as '技能报告！', 技能报告Ⅱ as '技能报告', and plain '20' below '购买'.
        def real_frame(active_tab, quota, coin):
            image = np.zeros((720, 1280, 3), dtype=np.uint8)
            image[232-14:232+14, 82-55:82+55] = (255, 175, 20)
            ax, ay = (245, 123) if active_tab == 1 else (400, 124)
            image[ay-14:ay+14, ax-55:ax+55] = (255, 175, 20)
            words = [
                text("每日", 60, 219, 44, 25),
                text("技能报告！", 201, 112, 88, 24),
                text("技能报告", 350, 111, 98, 25),
                text(f"今日购买次数：{quota}/14", 182, 587, 195, 23),
                text(str(coin), 1205, 46, 44, 22),
                text("勇猛技能报告", 317, 172, 129, 22),
                text("持有数28", 316, 201, 98, 24),
                text("购买", 569, 205, 49, 26),
                text("20", 594, 239, 31, 21),
            ]
            return image, words

        # Active tab 1 matches 技能报告I and buys until coins < 20
        shop, clicks = self.exchange_shop(iter([
            real_frame(1, 14, 35),
            real_frame(1, 13, 15),
            real_frame(1, 13, 15),
        ]))
        self.assertEqual(shop.exchange_daily("技能报告I", "勇猛"), 1)
        self.assertEqual(clicks, [(593, 218)])

        # Active tab 2 must NOT allow buying when targeting 技能报告I
        shop_wrong, clicks_wrong = self.exchange_shop(iter([real_frame(2, 14, 100)]))
        self.assertEqual(shop_wrong.exchange_daily("技能报告I", "勇猛"), 0)
        self.assertEqual(clicks_wrong, [])

    def test_daily_exchange_switches_multiplier_to_max_before_buying_cycle_mode(self):
        from muv.maze_shop import DAILY_BUY_POINTS

        def mult_frame(mult_val, quota, coin, price, buy_label="购买", extra=()):
            img, words = self.exchange_frames(
                "技能报告I", "勇猛", quota, coin, price=price, buy_label=buy_label
            )
            words = words + [
                text("购买倍率", 1010, 115, 84, 23),
                text(mult_val, 1166, 116, 32, 20),
                *extra,
            ]
            return img, words

        frames = iter([
            mult_frame("×1", 14, 500, 20, buy_label="购买"),
            mult_frame("×10", 14, 500, 20, buy_label="购买×10"),
            mult_frame("MAX", 14, 500, 20, buy_label="最大购买"),
            mult_frame("MAX", 14, 500, 20, buy_label="最大购买"),
            mult_frame("MAX", 0, 220, 20, buy_label="最大购买"),
            mult_frame("MAX", 0, 220, 20, buy_label="最大购买"),
        ])
        shop, clicks = self.exchange_shop(frames)
        self.assertEqual(shop.exchange_daily("技能报告I", "勇猛"), 14)
        self.assertEqual(
            clicks,
            [(1182, 126), (1182, 126), DAILY_BUY_POINTS["勇猛"]],
        )
        self.assertIsNone(shop.spending.pending)

    def test_daily_exchange_switches_multiplier_to_max_dropdown_and_unit_price_mode(self):
        from muv.maze_shop import DAILY_BUY_POINTS

        def mult_frame(mult_val, quota, coin, price=20, buy_label="购买", extra=()):
            img, words = self.exchange_frames(
                "技能报告I", "勇猛", quota, coin, price=price, buy_label=buy_label
            )
            words = words + [
                text("购买倍率", 1010, 115, 84, 23),
                text(mult_val, 1166, 116, 32, 20),
                *extra,
            ]
            return img, words

        dropdown_max = text("MAX", 1150, 228, 64, 24)
        frames = iter([
            mult_frame("X1", 5, 300, buy_label="购买"),
            mult_frame("X1", 5, 300, buy_label="购买", extra=(dropdown_max,)),
            mult_frame("MAX", 5, 300, buy_label="最大购买"),
            mult_frame("MAX", 5, 300, buy_label="最大购买"),
            mult_frame("MAX", 0, 200, buy_label="最大购买"),
            mult_frame("MAX", 0, 200, buy_label="最大购买"),
        ])
        shop, clicks = self.exchange_shop(frames)
        self.assertEqual(shop.exchange_daily("技能报告I", "勇猛"), 5)
        self.assertEqual(clicks, [(1182, 126), (1182, 240), DAILY_BUY_POINTS["勇猛"]])
        self.assertIsNone(shop.spending.pending)

    def test_daily_exchange_skips_multiplier_taps_when_already_max_or_dry_run(self):
        from muv.maze_shop import DAILY_BUY_POINTS

        def mult_frame(mult_val, quota, coin, price=20, buy_label="最大购买"):
            img, words = self.exchange_frames(
                "技能报告I", "勇猛", quota, coin, price=price, buy_label=buy_label
            )
            return img, words + [text("购买倍率", 1010, 115, 84, 23), text(mult_val, 1166, 116, 32, 20)]

        # 已是 MAX（按钮为「最大购买」）→ 不再点倍率按钮
        shop_max, clicks_max = self.exchange_shop(iter([
            mult_frame("MAX", 3, 200, 60, buy_label="最大购买"),
            mult_frame("MAX", 0, 140, 60, buy_label="最大购买"),
            mult_frame("MAX", 0, 140, 60, buy_label="最大购买"),
        ]))
        self.assertEqual(shop_max.exchange_daily("技能报告I", "勇猛"), 3)
        self.assertEqual(clicks_max, [DAILY_BUY_POINTS["勇猛"]])

        # dry_run（即便初始倍率是 MAX / ×10）→ 既不点倍率也不点购买
        for mult_val, buy_label in (("×1", "购买"), ("×10", "购买×10"), ("MAX", "最大购买")):
            with self.subTest(mult=mult_val):
                shop_dry, clicks_dry = self.exchange_shop(iter([
                    mult_frame(mult_val, 5, 200, 20, buy_label=buy_label)
                ]))
                shop_dry.g.settings.dry_run = True
                self.assertEqual(shop_dry.exchange_daily("技能报告I", "勇猛"), 0)
                self.assertEqual(clicks_dry, [])

    def test_optional_tabs_use_current_task_selection(self):
        # 3. 四个子页签都尝试切换：技能报告I/磁盘开放、单元未开放
        shop_game = SimpleNamespace(ocr=lambda **_: [text("0", 1180, 30)], has=Device.has)
        maze = Maze(shop_game)
        with patch("muv.maze_shop.leave_shop", return_value=True), \
             patch("muv.maze_shop.MazeShop.tap_section", return_value=True), \
             patch("muv.maze_shop.MazeShop.tap_subtab", side_effect=lambda sec, name, **kw: name != "单元") as sub, \
             patch("muv.maze_shop.MazeShop.exchange_daily") as ex:
            self.assertTrue(maze.shop({"技能报告I": "聪慧", "磁盘": "机敏", "单元": "可爱"}))
            self.assertEqual([c.args[1] for c in sub.call_args_list], ["技能报告I", "磁盘", "单元"])
            self.assertEqual([c.args for c in ex.call_args_list], [("技能报告I", "聪慧"), ("磁盘", "机敏")])

    def test_select_area_reverses_direction_on_overshoot(self):
        from muv.maze_navigation import MazeNavigation, BTN_AREA_CONFIRM

        popup = text("请选择想要开始探索的区域", 400, 80)
        # 上大下小（区域80→70→60），目标区域50；第一页滑过到了 40~20，自动反向回拉找到区域50
        pages = [
            [text("区域选择", 950, 220)],  # 主页
            [popup, text("区域80", 500, 200), text("区域70", 500, 320), text("区域60", 500, 440)],
            [popup, text("区域40", 500, 200), text("区域30", 500, 320), text("区域20", 500, 440)],
            [popup, text("区域60", 500, 200), text("区域50", 500, 320), text("区域40", 500, 440)],
            [popup, text("区域60", 500, 200), text("区域50", 500, 320), text("区域40", 500, 440)],  # settled
            [text("探索准备", 1000, 650), text("区域50", 950, 220)],  # confirmed home
        ]
        idx = {"i": 0}
        swipes = []
        taps = []

        class FakeGame:
            has = staticmethod(Device.has)
            find = staticmethod(Device.find)
            texts = staticmethod(Device.texts)

            def ocr(self, **_):
                out = pages[min(idx["i"], len(pages) - 1)]
                idx["i"] += 1
                return out

            def tap(self, x, y, delay=0):
                taps.append((x, y))

            def swipe(self, x1, y1, x2, y2, dur=0):
                swipes.append((y1, y2))

        nav = MazeNavigation(
            FakeGame(),
            SimpleNamespace(inf=lambda *a: None, wrn=lambda *a: None, dbg=lambda *a: None),
            "default",
            None,
            lambda: True,
        )
        with patch("muv.maze_navigation.sleep"):
            self.assertTrue(nav.select_area(50))
        # 第一下向下翻页（y1 > y2），滑过后反向向上翻页（y1 < y2）
        self.assertGreater(len(swipes), 1)
        self.assertGreater(swipes[0][0], swipes[0][1])
        self.assertLess(swipes[-1][0], swipes[-1][1])
        self.assertEqual(taps[-1], BTN_AREA_CONFIRM)

    def test_interface_exchange_options_do_not_clobber_each_other(self):
        from muv.env import read_json
        from muv.params import resolve_maze_params

        root = Path(__file__).resolve().parents[1]
        options = read_json(root / "interface.json")["option"]
        merged = {}
        selections = {
            "每日兑换·技能报告I": "害羞",
            "每日兑换·技能报告II": "机敏",
            "每日兑换·磁盘（未开放）": "不兑换（跳过）",
            "每日兑换·单元（未开放）": "不兑换（跳过）",
        }
        for opt_name, case_name in selections.items():
            case = next(c for c in options[opt_name]["cases"] if c["name"] == case_name)
            merged.update(case["pipeline_override"])
        context = SimpleNamespace(get_node_data=merged.get)
        with patch("muv.params.maze_params_from_instance", return_value=None):
            _loop, _area, _hp, exchange, _src = resolve_maze_params({}, context)
        self.assertEqual(exchange, {"技能报告I": "害羞", "技能报告II": "机敏"})

    def test_tab_active_distinguishes_solid_blue_selected_from_white_unselected(self):
        from muv.maze_shop import MazeShop

        image = np.full((720, 1280, 3), (245, 240, 235), dtype=np.uint8)
        # 选中态：实心亮蓝底
        image[105:142, 185:305] = (255, 180, 70)
        # 未选中态：白底 + 中间一小块蓝字（约 35% 蓝色像素）
        image[116:132, 370:430] = (240, 160, 60)
        game = SimpleNamespace(shot=lambda: image)
        shop = MazeShop(game, {}, SimpleNamespace(inf=lambda *a: None, wrn=lambda *a: None))
        self.assertTrue(shop.tab_active((245, 123)))
        self.assertFalse(shop.tab_active((400, 124)))

    def test_shop_and_wrap_failure_cannot_increment_completed_runs(self):
        runner = MazeRun()
        runner._fail = lambda st, why: "failed"
        game = SimpleNamespace(ocr=lambda **_: self.shop, has=Device.has, on_main_page=lambda texts: False)
        state = {"phase": "shop", "game": game, "maze": SimpleNamespace(shop=lambda exchange: False),
                 "exchange": {}, "done": 0}
        self.assertEqual(runner._tick(state), "failed")
        state["phase"] = "wrap"
        self.assertEqual(runner._tick(state), "failed")
        self.assertEqual(state["done"], 0)

    def test_unknown_hp_returns_route_wait_with_zero_clicks_in_execution_layer(self):
        image, texts = route_frame(410)
        route_texts = texts + [text("中断探索", 938, 641)]

        class FakeGame:
            has = staticmethod(Device.has)
            is_blank = staticmethod(lambda img: False)

            def __init__(self):
                self.clicks = []

            def shot(self):
                return image

            def clear_popups(self, img):
                return img

            def ocr(self, img=None, **_):
                return route_texts

            def tap(self, x, y, delay=0):
                self.clicks.append((x, y))

        game = FakeGame()
        maze = Maze(game, hp_threshold=30)
        maze.read_party_hp = lambda img, t: None
        maze.read_route_choices = vision.route_choices
        self.assertEqual(maze.step(), "route_wait")
        self.assertEqual(game.clicks, [])

    def test_execution_layer_hp_threshold_boundaries_29_30_31(self):
        image, texts = route_frame(410)
        route_texts = texts + [text("中断探索", 938, 641)]

        for hp, expected_y in ((29, 180), (30, 180), (31, 480)):
            with self.subTest(hp=hp):
                clicks = []

                class FakeGame:
                    has = staticmethod(Device.has)
                    is_blank = staticmethod(lambda img: False)

                    def shot(self):
                        return image

                    def clear_popups(self, img):
                        return img

                    def ocr(self, img=None, **_):
                        if clicks:
                            return [text("SELECT", 465, expected_y - 10, 84, 22)]
                        return route_texts

                    def tap(self, x, y, delay=0):
                        clicks.append((x, y))

                maze = Maze(FakeGame(), hp_threshold=30)
                maze.read_party_hp = lambda img, t: hp
                maze.read_route_choices = vision.route_choices
                self.assertEqual(maze.step(), "route")
                self.assertEqual(clicks[0][1], expected_y)
                self.assertEqual(clicks[-1], BTN_ROUTE_CONFIRM)

    def test_area_mismatch_prevents_start_explore_and_area_zero_uses_current(self):
        from muv.maze_navigation import MazeNavigation, BTN_AREA_CONFIRM

        # 1) 弹窗确认关闭后主页仍显示区域40 → select_area(50) 返回 False
        popup = text("请选择想要开始探索的区域", 400, 80)
        pages = [
            [text("探索准备", 1000, 650), text("区域40", 950, 220), text("区域选择", 1112, 163)],
            [popup, text("区域50", 500, 320)],
            [popup, text("区域50", 500, 320)],
            [text("探索准备", 1000, 650), text("区域40", 950, 220)],
        ]
        idx = {"i": 0}

        class AreaGame:
            has = staticmethod(Device.has)
            find = staticmethod(Device.find)
            texts = staticmethod(Device.texts)

            def ocr(self, **_):
                out = pages[min(idx["i"], len(pages) - 1)]
                idx["i"] += 1
                return out

            def tap(self, x, y, delay=0):
                pass

            def swipe(self, *args):
                pass

        nav = MazeNavigation(
            AreaGame(),
            SimpleNamespace(inf=lambda *a: None, wrn=lambda *a: None, dbg=lambda *a: None),
            "default", None, lambda: True,
        )
        with patch("muv.maze_navigation.sleep"):
            self.assertFalse(nav.select_area(50))

        # 2) 分段执行器：区域50但主页仍读到40（即使 select_area 返回 True 或 False），均不调用 start_explore
        for select_ok in (False, True):
            with self.subTest(select_ok=select_ok):
                runner = MazeRun()
                runner._fail = lambda st, why: "failed"
                started = []
                fake_maze = SimpleNamespace(
                    goto_maze_home=lambda: True,
                    select_area=lambda area: select_ok,
                    read_home_area=lambda: 40,
                    start_explore=lambda: started.append(True) or True,
                )
                st = {
                    "phase": "start", "infinite": False, "done": 0, "loop_target": 1,
                    "area": 50, "game": SimpleNamespace(), "maze": fake_maze,
                    "last_state": None, "same": 0,
                }
                self.assertEqual(runner._tick(st), "failed")
                self.assertEqual(started, [])

        # 3) 区域=0 时直接沿用当前区域并调用 start_explore
        runner = MazeRun()
        started = []
        fake_maze = SimpleNamespace(
            goto_maze_home=lambda: True,
            select_area=lambda area: True,
            read_home_area=lambda: 40,
            start_explore=lambda: started.append(True) or True,
        )
        st = {
            "phase": "start", "infinite": False, "done": 0, "loop_target": 1,
            "area": 0, "game": SimpleNamespace(), "maze": fake_maze,
            "last_state": None, "same": 0,
        }
        self.assertEqual(runner._tick(st), "floor")
        self.assertEqual(started, [True])

    def test_maze_run_team_setup_uses_fresh_context_and_controller_on_second_tick(self):
        from muv import state, stop
        from muv.actions.maze_run import MAZE_STATE

        stop.reset_stop()
        saved_state = dict(MAZE_STATE)
        state.reset_maze_state(MAZE_STATE)
        try:
            stale = {"closed": False}

            class FakeController:
                def __init__(self, tag):
                    self.tag = tag
                    self.clicks = []
                    self.info = {"adb_path": "fake-adb", "adb_serial": "FAKE-1"}

                def _guard(self):
                    if self.tag == "round1" and stale["closed"]:
                        raise AssertionError("stale round1 controller accessed in round2")

                def post_click(self, x, y):
                    self._guard()
                    self.clicks.append((x, y))
                    return SimpleNamespace(wait=lambda: SimpleNamespace(succeeded=True))

            class FakeContext:
                def __init__(self, tag, controller, team_type):
                    self.tag = tag
                    self.tasker = SimpleNamespace(controller=controller, stopping=False)
                    self.team_type = team_type
                    self.node_reads = 0

                def get_node_data(self, name):
                    if self.tag == "round1" and stale["closed"]:
                        raise AssertionError("stale round1 context accessed in round2")
                    if name == "Maze_Team":
                        self.node_reads += 1
                        return {"custom_action_param": {"type": self.team_type}}
                    return {}

                def override_next(self, *args):
                    return True

            class FakeDeviceWrapper:
                has = staticmethod(Device.has)
                find = staticmethod(Device.find)
                texts = staticmethod(Device.texts)
                is_blank = staticmethod(lambda img: False)

                def __init__(self, context):
                    self.context = context
                    self.controller = context.tasker.controller
                    self.settings = SimpleNamespace(team_type="default", step_shots=False)
                    self._frames = iter([
                        [text("探索准备", 1000, 650)],
                        [text("关卡准备", 100, 30), text("一键编队", 1150, 595, 60, 24)],
                        [text("关卡准备", 100, 30), text("一键编队", 1150, 595, 60, 24)],
                        [text("请选择一键编队的类型", 450, 250), text("火力", 470, 420, 40, 24)],
                        [text("关卡准备", 100, 30)],
                        [text("中断探索", 930, 640)],
                    ])

                def ensure_device(self):
                    return True

                def shot(self):
                    self.controller._guard()
                    return np.zeros((720, 1280, 3), dtype=np.uint8)

                def ocr(self, image=None, **_):
                    self.controller._guard()
                    return next(self._frames, [text("中断探索", 930, 640)])

                def tap(self, x, y, delay=0):
                    self.controller.post_click(x, y).wait()

                def tap_text(self, texts, *keywords, delay=0):
                    box = self.find(texts, *keywords)
                    if box is None:
                        return False
                    self.tap(*box.center(), delay)
                    return True

            ctrl1, ctrl2 = FakeController("round1"), FakeController("round2")
            ctx1, ctx2 = FakeContext("round1", ctrl1, "defense"), FakeContext("round2", ctrl2, "power")
            argv = SimpleNamespace(task_detail=SimpleNamespace(task_id=4041), custom_action_param={"force_param": True, "loop": 1})
            runner = MazeRun()

            # 第 1 轮初始化（停在 start 阶段，不触发配队）
            with patch("muv.actions.maze_run.Device", side_effect=FakeDeviceWrapper), \
                 patch.object(runner, "_tick", return_value="start"):
                self.assertTrue(runner.run(ctx1, argv))

            # 令第 1 轮控制器与上下文彻底失效
            stale["closed"] = True

            # 第 2 轮进入关卡准备页，调用 team_setup 必须只使用 ctx2 和 ctrl2
            with patch("muv.actions.maze_run.Device", side_effect=FakeDeviceWrapper), \
                 patch("muv.actions.team.sleep"), patch("muv.maze_navigation.sleep"):
                MAZE_STATE["maze"].goto_maze_home = lambda: True
                MAZE_STATE["maze"].select_area = lambda area: True
                self.assertTrue(runner.run(ctx2, argv))

            self.assertGreaterEqual(ctx2.node_reads, 1)
            self.assertEqual(ctx1.node_reads, 0)
            self.assertGreaterEqual(len(ctrl2.clicks), 2)
            self.assertEqual(ctrl1.clicks, [])
        finally:
            MAZE_STATE.clear()
            MAZE_STATE.update(saved_state)

    def test_two_instances_maze_config_isolated_when_alternating(self):
        import json
        from tempfile import TemporaryDirectory
        from muv.params import resolve_maze_params

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            def write_inst(name, loop_label, exchange_label):
                data = {"TaskItems": [{"name": "迷宫探索", "option": [
                    {"name": "探索次数", "selected_case": loop_label},
                    {"name": "迷宫每日兑换·技能报告I", "selected_case": exchange_label},
                ]}]}
                (root / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            with patch("muv.env.INSTANCES_DIR", root):
                for _ in range(2):
                    write_inst("A", "1 次", "不兑换")
                    write_inst("B", "无限循环", "勇猛")
                    self.assertEqual(resolve_maze_params({"instance": "A"})[:4], (1, 0, 30, {}))
                    self.assertEqual(resolve_maze_params({"instance": "B"})[:4], (-1, 0, 30, {"技能报告I": "勇猛"}))

    def test_start_phase_pending_shop_spend_fails_without_recovery(self):
        from muv.spending import SpendRecord
        runner = MazeRun()
        fail_called = []
        runner._fail = lambda st, why: fail_called.append(why) or "start"
        rec = SpendRecord()
        rec.pending = ("技能报告I/勇猛", 20, 3)
        fake_maze = SimpleNamespace(
            goto_maze_home=lambda: True,
            select_area=lambda area: True,
            start_explore=lambda: False,
            shop_spending=rec,
        )
        st = {
            "phase": "start", "infinite": False, "done": 0, "loop_target": 1,
            "area": 0, "game": SimpleNamespace(), "maze": fake_maze,
            "last_state": None, "same": 0,
        }
        self.assertEqual(runner._tick(st), "failed")
        self.assertEqual(fail_called, [])

    def test_shop_confirmation_dialog_variants_currency_and_cancel(self):
        # 1) 技能报告Ⅰ + 纯数字价格 20（带龙宫矿提示）→ 确认并成交
        valid = self.exchange_frames("技能报告I", "勇猛", 2, 500)
        after = self.exchange_frames("技能报告I", "勇猛", 1, 480)
        roman_dialog = [
            text("是否购买", 450, 250), text("技能报告Ⅰ·勇猛", 480, 330),
            text("消耗龙宫矿", 480, 380), text("20", 620, 380),
            text("取消", 450, 520), text("确定", 700, 520),
        ]
        shop, clicks = self.exchange_shop(iter([valid, (valid[0], roman_dialog), after, after]))
        with patch("muv.maze_shop.sleep"):
            self.assertEqual(shop.exchange_daily("技能报告I", "勇猛", max_buys=1), 1)
        self.assertEqual(len(clicks), 2)

        # 2) 弹窗出现「钻石」或错商品时绝不点确认，且点「取消」关闭弹窗
        diamond_dialog = [
            text("是否消耗钻石购买", 450, 250), text("技能报告I·勇猛", 480, 330),
            text("20", 620, 380), text("取消", 450, 520, 60, 24), text("确定", 700, 520, 60, 24),
        ]
        shop2, clicks2 = self.exchange_shop(iter([valid, (valid[0], diamond_dialog)]))
        self.assertEqual(shop2.exchange_daily("技能报告I", "勇猛", max_buys=1), 0)
        self.assertEqual(len(clicks2), 2)
        self.assertLess(clicks2[-1][0], 550)  # clicked cancel, not confirm

        # 3) upgrade_page 非商店页面时绝不点击强化按钮
        from muv.maze_shop import MazeShop
        taps = []
        non_shop_game = SimpleNamespace(
            settings=SimpleNamespace(dry_run=False),
            has=Device.has,
            ocr=lambda *a, **kw: [text("500", 1180, 30), text("强化", 600, 400)],
            tap=lambda *a: taps.append(a),
        )
        shop3 = MazeShop(non_shop_game, {}, SimpleNamespace(inf=lambda *a: None, wrn=lambda *a: None))
        self.assertEqual(shop3.upgrade_page("类型装备/物理型"), 0)
        self.assertEqual(taps, [])

    def test_select_area_never_blind_taps_outside_home_and_start_enters_floor_when_already_inside(self):
        from muv.maze_navigation import MazeNavigation

        # 1) 非迷宫主页（例如已在路线选择页）调用 select_area 时 0 点击返回 False
        taps = []
        floor_game = SimpleNamespace(
            has=Device.has,
            find=Device.find,
            ocr=lambda **_: [text("中断探索", 938, 641), text("路线选择", 1100, 650)],
            tap=lambda *a: taps.append(a),
        )
        nav = MazeNavigation(
            floor_game,
            SimpleNamespace(inf=lambda *a: None, wrn=lambda *a: None, dbg=lambda *a: None),
            "default", None, lambda: True,
        )
        self.assertFalse(nav.select_area(50))
        self.assertEqual(taps, [])

        # 2) MazeRun._tick("start") 发现已在道中时直接切到 floor，不调 select_area 也不调 start_explore
        called = []
        fake_maze = SimpleNamespace(
            goto_maze_home=lambda: True,
            select_area=lambda area: called.append(("area", area)) or False,
            start_explore=lambda: called.append(("start",)) or False,
        )
        st = {
            "phase": "start", "infinite": False, "done": 0, "loop_target": 1,
            "area": 50, "game": floor_game, "maze": fake_maze,
            "last_state": None, "same": 0,
        }
        self.assertEqual(MazeRun()._tick(st), "floor")
        self.assertEqual(called, [])

    def test_maze_team_setup_priority_explicit_over_node_over_settings(self):
        seen = []
        game = SimpleNamespace(settings=SimpleNamespace(team_type="power"))
        ctx_def = SimpleNamespace(get_node_data=lambda _: {"custom_action_param": {"type": "defense"}})
        ctx_none = SimpleNamespace(get_node_data=lambda _: {"custom_action_param": {"type": "default"}})
        with patch("muv.actions.team.apply_team", side_effect=lambda g, k: seen.append(k)):
            MazeRun._team_setup(ctx_def, game, "")          # GUI 节点 defense 优先于全局 settings.team_type=power
            MazeRun._team_setup(ctx_def, game, "balance")   # 显式参数 balance 优先于 GUI 节点 defense
            MazeRun._team_setup(ctx_none, game, "")         # 两者皆未设时回退全局 settings.team_type=power
        self.assertEqual(seen, ["defense", "balance", "power"])

    def test_home_area_recognizes_big_standalone_digits_on_maze_home(self):
        from muv.maze_navigation import home_area

        live_home = [
            text("探索开始区域", 752, 164, 158, 27),
            text("050", 889, 223, 273, 76),
            text("区域选择", 1078, 157, 84, 23),
            text("探索准备", 1090, 578, 106, 28),
            text("56", 1013, 108, 43, 27),
            text("60", 965, 485, 31, 23),
        ]
        self.assertEqual(home_area(live_home), 50)
        self.assertIsNone(home_area([*live_home, text("请选择想要开始探索的区域", 500, 100, 300, 30)]))
        self.assertIsNone(home_area([text("050", 889, 223, 273, 76), text("56", 1013, 108, 43, 27)]))

    def test_maze_run_failed_phase_never_falls_through_to_done(self):
        from unittest.mock import Mock
        from muv.actions.maze_run import MAZE_STATE

        runner = MazeRun()
        self.assertEqual(runner._tick({"phase": "failed", "game": None, "maze": None}), "failed")
        self.assertEqual(runner._tick({"phase": "unknown", "game": None, "maze": None}), "failed")

        saved_state = dict(MAZE_STATE)
        try:
            MAZE_STATE.update({
                "task_id": 777,
                "phase": "failed",
                "done": 0,
                "maze": SimpleNamespace(shop_spending=SimpleNamespace(pending=None)),
            })
            ctx = SimpleNamespace(
                tasker=SimpleNamespace(stopping=False),
                get_node_data=lambda _: {},
                override_next=Mock(),
            )
            args = SimpleNamespace(task_detail=SimpleNamespace(task_id=777), custom_action_param={})
            with patch("muv.actions.maze_run.Device"):
                self.assertFalse(runner.run(ctx, args))
            ctx.override_next.assert_not_called()
        finally:
            MAZE_STATE.clear()
            MAZE_STATE.update(saved_state)


if __name__ == "__main__":
    unittest.main()
