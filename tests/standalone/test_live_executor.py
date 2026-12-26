"""Unit tests for real-device live_executor safety guards, gating, and Studio bridge wiring."""

from __future__ import annotations

from pathlib import Path
import re
import sys
import tempfile
import unittest

import cv2
import numpy as np

SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.ledger import LedgerStore
from standalone.adapters.vision.types import Box, Region, TextMatch
from standalone.contracts import QueueItem, TaskStatus
from standalone.engine.runtime import RuntimeExecutor
from standalone.engine.session import RunSession
from standalone.engine.steps import CancelToken, SystemMonotonicClock
from standalone.games.ggx.catalog import GGX_CATALOG
from standalone.games.ggx.live_executor import (
    LIVE_TASK_HANDLERS,
    NEXT_BTN_XY,
    REWARD_DISMISS_XY,
    LiveFrame,
    LiveRuntimeSession,
    _challenge_remaining,
    _date_target_stems,
    _date_card_button,
    _date_confirm_matches,
    _date_names,
    _date_rooms,
    _detect_quest_difficulty,
    _find_date_avatars_on_map,
    _is_preset_read_button_enabled,
    _parse_remaining_count,
    _play_battle_and_settle,
    _stabilize_date_campus,
    check_diamond_guard,
    is_pink_or_active_button,
    is_safe_close_detail,
)
from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE, FrameObservation, PageClassification
from standalone.plan import validate_and_freeze
from standalone.studio.bridge import StudioBridge


def _make_frame(texts: list[str], *, fid: int = 1, page: str = "unknown") -> LiveFrame:
    tms = tuple(TextMatch(t, Box(100, 100 + i * 30, 120, 24), 0.99) for i, t in enumerate(texts))
    obs = FrameObservation(frame_id=fid, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE, texts=tms)
    cls = PageClassification(fid, page, reason="test")
    return LiveFrame(
        frame_id=fid,
        image_bgr=None,
        serial="DEV-A",
        foreground_package=DEFAULT_GAME_PACKAGE,
        texts=tms,
        nav_home_match=None,
        nav_home_template_available=True,
        classification=cls,
        obs=obs,
    )


class LiveExecutorSafetyTests(unittest.TestCase):
    def test_name_only_date_requires_matching_column_and_confirmation(self) -> None:
        root = SRC.parent / "resource"
        frame = _make_frame([])
        def label(text, x, y):
            return TextMatch(text, Box(x - 30, y - 12, 60, 24), 0.99)

        frame.texts = (label("请选择想要约会的角色", 490, 83), label("西耶娜", 280, 193),
                       label("阿雅·莫诺维", 580, 193), label("珠濑王姬", 860, 193),
                       *(label("约会", x, 650) for x in (353, 641, 926)))
        for name, x in zip(("西耶娜", "阿雅·莫诺维", "珠濑王姬"), (353, 641, 926)):
            target = _date_names(root, [name])
            self.assertEqual(_date_card_button(frame, target).box.center(), (x, 650))
            self.assertFalse(_date_confirm_matches(frame, target))
        self.assertIsNone(_date_card_button(frame, {"阿雅"}))
        frame.texts = (label("是否与所选学员进行约会", 640, 340), label("阿雅・莫诺维", 499, 291))
        self.assertTrue(_date_confirm_matches(frame, _date_names(root, ["阿雅·莫诺维"])))
        self.assertFalse(_date_confirm_matches(frame, {"西耶娜"}))
        self.assertFalse(_date_confirm_matches(frame, {"珠濑王姬"}))

    def test_date_room_requires_both_edges_and_map(self) -> None:
        frame = _make_frame(["区域详情"])
        frame.image_bgr = np.zeros((720, 1280, 3), dtype=np.uint8)
        frame.image_bgr[236:239, 703:856] = (255, 207, 49)
        self.assertEqual(_date_rooms(frame), [])
        frame.image_bgr[302:305, 703:856] = (255, 130, 82)
        self.assertEqual(len(_date_rooms(frame)), 1)
        frame.texts = ()
        self.assertEqual(_date_rooms(frame), [])

    def test_date_target_requires_exact_alias_and_template(self) -> None:
        root = SRC.parent / "resource"
        self.assertEqual(_date_target_stems(root, ["芙露特·梅尔维尔"]), {"fulute_meiwei"})
        self.assertEqual(_date_target_stems(root, ["芙露特·梅尔维尔X"]), set())
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(_date_target_stems(Path(tmp), ["芙露特·梅尔维尔"]), set())

    def test_event_challenge_quota_excludes_deadline(self) -> None:
        self.assertEqual(_challenge_remaining("今日挑战次数： 0 / 3"), 0)
        self.assertEqual(_challenge_remaining("2/3"), 2)
        for unreadable in ("2026/12/22", "4/3", "0/0", "", "挑战次数不足", "1/3 2/3"):
            self.assertIsNone(_challenge_remaining(unreadable))

    def test_all_14_live_handlers_registered(self) -> None:
        expected = {t.key for t in GGX_CATALOG.tasks}
        self.assertEqual(len(expected), 14)
        self.assertEqual(set(LIVE_TASK_HANDLERS.keys()), expected)

    def test_diamond_spend_and_flash_sale_guards(self) -> None:
        paid = _make_frame(["是否消耗50钻石进行快速采掘？", "确认", "取消"])
        ok, reason = check_diamond_guard(paid, "dig_speed_confirm")
        self.assertFalse(ok)
        self.assertEqual(reason, "diamond_spend_guard_blocked")

        ok_close, _ = check_diamond_guard(paid, "paid_offer_cancel_verified")
        self.assertTrue(ok_close)
        self.assertTrue(is_safe_close_detail("flash_sale_close_verified"))
        self.assertFalse(is_safe_close_detail("buy_close_offer_confirm"))

        sale = _make_frame(["限时抢购", "关闭"])
        ok_buy, reason_buy = check_diamond_guard(sale, "quest_battle_next")
        self.assertFalse(ok_buy)
        self.assertEqual(reason_buy, "flash_sale_guard_blocked")

        sale_buy = _make_frame(["限时抢购", "现在购买", "关闭"])
        ok_buy2, reason_buy2 = check_diamond_guard(sale_buy, "quest_battle_next")
        self.assertFalse(ok_buy2)
        self.assertEqual(reason_buy2, "diamond_spend_guard_blocked")

        ok_dismiss, _ = check_diamond_guard(sale, "flash_sale_close_verified")
        self.assertTrue(ok_dismiss)

    def test_bridge_validate_draft_and_live_pending_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "ledger-live.sqlite3"
            br = StudioBridge(data_dir=Path(td), ledger_path=db)
            try:
                raw_unconfirmed = {
                    "schema": 1,
                    "mode": "live",
                    "case": "",
                    "device": {"serial": "127.0.0.1:16384", "adb_path": "", "label": ""},
                    "queue": [{"item_id": "i1", "task": "launch", "params": {}}],
                }
                # Non-draft MUST reject missing authorization
                strict = br.validate_plan(raw_unconfirmed, draft=False)
                self.assertFalse(strict["ok"])

                # Draft allows pre-confirmation preview for valid base tasks
                draft = br.validate_plan(raw_unconfirmed, draft=True)
                self.assertTrue(draft["ok"])
                self.assertTrue(draft["digest"])

                # Draft STILL rejects high-risk disabled capabilities (e.g. rapid dig)
                bad_cap = {
                    "schema": 1,
                    "mode": "live",
                    "case": "",
                    "device": {"serial": "127.0.0.1:16384", "adb_path": "", "label": ""},
                    "queue": [{"item_id": "i1", "task": "dig", "params": {"rapid": True, "max_diamonds": 50}}],
                }
                self.assertFalse(br.validate_plan(bad_cap, draft=True)["ok"])

                # Seed a pending record -> start_run in live mode MUST refuse
                with LedgerStore(db, mode="live") as store:
                    store.begin_pending(
                        operation_id="op_pend",
                        run_id="r0",
                        item_id="i0",
                        anon_account_id="acct",
                        region="",
                        serial="127.0.0.1:16384",
                        task_kind="rank",
                        target="batch_claim",
                        period_key="2026-12-21",
                        expected_cost=0,
                        pre_evidence="pre",
                    )
                signed = {
                    **raw_unconfirmed,
                    "authorization": {
                        "confirmed": True,
                        "account_confirmed": True,
                        "allowed_tasks": ["launch"],
                        "allowed_capabilities": [],
                    },
                }
                val = br.validate_plan(signed, draft=False)
                self.assertTrue(val["ok"])
                res = br.start_run(signed, val["digest"])
                self.assertFalse(res["ok"])
                self.assertIn("待核实", res["error"])
            finally:
                br.shutdown()

    def test_runtime_executor_offline_observe_preserved(self) -> None:
        raw = {
            "schema": 1,
            "mode": "observe",
            "case": "",
            "queue": [{"item_id": "o1", "task": "rank", "params": {}}],
        }
        frozen = validate_and_freeze(raw, catalog=GGX_CATALOG)
        sess = RunSession("r_obs", frozen, SystemMonotonicClock())
        ex = RuntimeExecutor()
        try:
            runner, meta = ex.build_runner(sess)
            self.assertEqual(meta["source"], "observe_readonly")
            out = runner.run(sess)
            self.assertEqual(out[0].status, TaskStatus.SKIPPED)
            self.assertEqual(out[0].writes, 0)
        finally:
            ex.close()

    def test_parse_remaining_count_variants(self) -> None:
        self.assertEqual(_parse_remaining_count("今日还剩0次"), 0)
        self.assertEqual(_parse_remaining_count("今日还剩5次"), 5)
        self.assertEqual(_parse_remaining_count("剩余次数：3次"), 3)
        self.assertEqual(_parse_remaining_count("今日剩余次数 5/5"), 5)
        self.assertEqual(_parse_remaining_count("0/5"), 0)
        self.assertIsNone(_parse_remaining_count("无剩余信息"))

    def test_dismiss_safe_popups_bottom_roi_and_top_bar_guard(self) -> None:
        taps: list[tuple[int, int, str]] = []

        class _FakeLive:
            def tap(self, lf, x, y, *, detail, permission_key, item_id="", task=""):
                taps.append((x, y, detail))
                return True, "ok"

        fake = _FakeLive()
        # Top-bar OCR artifact "确认G" at y=61 must NEVER be tapped for reward dismissal
        reward_lf = LiveFrame(
            frame_id=2,
            image_bgr=None,
            serial="DEV-A",
            foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(
                TextMatch("确认G", Box(640, 49, 40, 24), 0.9),
                TextMatch("获得了以下奖励", Box(520, 200, 240, 30), 0.99),
            ),
            nav_home_match=None,
            nav_home_template_available=True,
            classification=PageClassification(2, "blocker:popup", reason="test"),
            obs=FrameObservation(frame_id=2, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        ok, _ = LiveRuntimeSession.dismiss_safe_popups(fake, reward_lf, item_id="t1", task="dig")
        self.assertTrue(ok)
        self.assertEqual(taps[-1][0:2], REWARD_DISMISS_XY)

        # Generic close popup whose OCR match is at y < 110 falls back to REWARD_DISMISS_XY
        close_top_lf = LiveFrame(
            frame_id=3,
            image_bgr=None,
            serial="DEV-A",
            foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(
                TextMatch("公告", Box(560, 220, 120, 30), 0.99),
                TextMatch("关闭", Box(640, 48, 60, 24), 0.95),
            ),
            nav_home_match=None,
            nav_home_template_available=True,
            classification=PageClassification(3, "blocker:popup", reason="test"),
            obs=FrameObservation(frame_id=3, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        ok2, _ = LiveRuntimeSession.dismiss_safe_popups(fake, close_top_lf, item_id="t1", task="dig")
        if ok2:
            self.assertGreaterEqual(taps[-1][1], 110)

    def test_is_pink_or_active_button_calibrated_threshold(self) -> None:
        img = np.full((120, 240, 3), 240, dtype=np.uint8)
        # Bright pink (active button): BGR(150, 90, 250) -> high S & V (leave margin around box for padding)
        img[0:55, 0:110] = (150, 90, 250)
        # Dimmed dark maroon (disabled rank/enhance button): BGR(80, 60, 140)
        img[60:120, 0:110] = (80, 60, 140)
        # Neutral grey (disabled): BGR(160, 160, 160)
        img[0:55, 120:240] = (160, 160, 160)

        self.assertTrue(is_pink_or_active_button(img, Box(15, 12, 75, 28), min_sat=110.0, min_val=175.0))
        self.assertFalse(is_pink_or_active_button(img, Box(15, 72, 75, 28), min_sat=110.0, min_val=175.0))
        self.assertFalse(is_pink_or_active_button(img, Box(135, 12, 75, 28), min_sat=110.0, min_val=175.0))

    def test_enhance_level_200_regex(self) -> None:
        m = re.search(r"(\d{1,3})\s*/\s*200", "等级链接 85/200 总战力 551,660")
        self.assertIsNotNone(m)
        self.assertEqual(int(m.group(1)), 85)
        m2 = re.search(r"(\d{1,3})\s*/\s*200", "86 / 200")
        self.assertIsNotNone(m2)
        self.assertEqual(int(m2.group(1)), 86)

    def test_play_battle_daily_reset_and_next_bottom_roi(self) -> None:
        item = QueueItem("sim1", "sim", ())

        class _FakeBattleLive:
            def __init__(self, frames: list[LiveFrame]):
                self.frames = list(frames)
                self.idx = 0
                self.taps: list[tuple[int, int, str]] = []
                self.cancel_token = CancelToken()
                self.victory_tpl = None

            def capture_and_read(self, *, task_hint="", item_id="", fast=True):
                lf = self.frames[min(self.idx, len(self.frames) - 1)]
                self.idx += 1
                return lf

            def sleep_cancellable(self, s):
                return None

            def tap(self, lf, x, y, *, detail, permission_key, item_id="", task=""):
                self.taps.append((x, y, detail))
                return True, "ok"

            def match_tpl(self, lf, tpl, threshold=0.72):
                return None

        # Daily reset popup inside battle must return "offline" immediately
        reset_lf = _make_frame(["由于日期变更，需要重新登录。返回标题界面"])
        live_reset = _FakeBattleLive([reset_lf, reset_lf])
        res_reset, _ = _play_battle_and_settle(live_reset, item=item, task="quest", perm="live.quest", max_wait_s=5.0)
        self.assertEqual(res_reset, "offline")
        self.assertEqual(live_reset.taps, [])

        # VICTORY screen with "NEXT Lv.66" at y=246 must NOT tap y=246 — must tap bottom-right 下一步!
        vic_lf = LiveFrame(
            frame_id=10,
            image_bgr=None,
            serial="DEV-A",
            foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(
                TextMatch("VICTORY", Box(400, 30, 480, 90), 0.99),
                TextMatch("NEXT Lv.66", Box(1010, 234, 110, 24), 0.98),
                TextMatch("指挥官等级", Box(390, 350, 140, 28), 0.97),
                TextMatch("下一步", Box(1090, 650, 120, 40), 0.99),
            ),
            nav_home_match=None,
            nav_home_template_available=True,
            classification=PageClassification(10, "unknown", reason="test"),
            obs=FrameObservation(frame_id=10, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        live_vic = _FakeBattleLive([vic_lf, vic_lf])
        res_vic, _ = _play_battle_and_settle(live_vic, item=item, task="sim", perm="live.sim", max_wait_s=5.0)
        self.assertEqual(res_vic, "win")
        self.assertEqual(len(live_vic.taps), 1)
        tx, ty, _ = live_vic.taps[0]
        self.assertGreater(ty, 600)
        self.assertEqual((tx, ty), (1150, 670))

    def test_find_date_avatars_on_map_synthetic(self) -> None:
        tpl = np.zeros((36, 36, 3), dtype=np.uint8)
        cv2.circle(tpl, (18, 18), 14, (220, 140, 240), -1)
        cv2.rectangle(tpl, (10, 12), (26, 20), (40, 200, 250), -1)

        canvas = np.full((720, 1280, 3), 230, dtype=np.uint8)
        canvas[220:256, 700:736] = tpl

        class _FakeAvatarLive:
            def __init__(self, tpls):
                self._date_avatar_tpls = tpls
                self.resource_dir = Path(".")

        lf = LiveFrame(
            frame_id=1,
            image_bgr=canvas,
            serial="DEV-A",
            foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(),
            nav_home_match=None,
            nav_home_template_available=True,
            classification=PageClassification(1, "unknown", reason="test"),
            obs=FrameObservation(frame_id=1, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        hits = _find_date_avatars_on_map(_FakeAvatarLive([("hero_a", tpl)]), lf, roi=Region(120, 170, 1080, 440), threshold=0.8)
        self.assertEqual(len(hits), 1)
        score, name, cx, cy = hits[0]
        self.assertGreater(score, 0.99)
        self.assertEqual(name, "hero_a")
        self.assertEqual((cx, cy), (718, 238))

    def test_stabilize_date_campus_catches_levelup_behind_date_area(self) -> None:
        lvl_lf = _make_frame(["DATE AREA", "今日剩余次数 2/5", "LEVEL UP", "好感度", "HP 4774 > 4815"])
        clean_lf = _make_frame(["DATE AREA", "今日剩余次数 2/5"])
        seq = [lvl_lf, clean_lf, clean_lf]

        class _FakeDateLive:
            def __init__(self):
                self.idx = 0
                self.taps: list[tuple[int, int, str]] = []
                self.events: list[tuple[str, dict]] = []
                self.cancel_token = CancelToken()

            def capture_and_read(self, *, task_hint="", item_id="", fast=False):
                lf = seq[min(self.idx, len(seq) - 1)]
                self.idx += 1
                return lf

            def emit(self, ev, payload):
                self.events.append((ev, payload))

            def tap(self, lf, x, y, *, detail, permission_key, item_id="", task=""):
                self.taps.append((x, y, detail))
                return True, "ok"

            def sleep_cancellable(self, s):
                return None

        live = _FakeDateLive()
        _, caught = _stabilize_date_campus(live, item_id="dt1", max_checks=6)
        self.assertEqual(caught, 1)
        self.assertEqual(live.taps[0], (638, 242, "date_levelup_dismiss"))

    def test_quest_difficulty_detection_normal_vs_hard(self) -> None:
        img_norm = np.zeros((720, 1280, 3), dtype=np.uint8)
        img_norm[515:580, 30:450] = (230, 130, 40)  # blue BGR -> normal
        self.assertEqual(_detect_quest_difficulty(img_norm), "normal")

        img_hard = np.zeros((720, 1280, 3), dtype=np.uint8)
        img_hard[515:580, 30:450] = (40, 60, 230)  # red BGR -> hard
        self.assertEqual(_detect_quest_difficulty(img_hard), "hard")

    def test_preset_read_button_enabled_check(self) -> None:
        img = np.zeros((720, 1280, 3), dtype=np.uint8)
        img[180:220, 385:445] = (240, 230, 220)  # bright enabled 读取 button
        img[180:220, 740:800] = (90, 90, 90)     # dark grey disabled 读取 button
        self.assertTrue(_is_preset_read_button_enabled(img, 415, 198))
        self.assertFalse(_is_preset_read_button_enabled(img, 770, 198))

    def test_new_features_catalog_plan_and_event_offline(self) -> None:
        from standalone.games.ggx.catalog import DATE_CHARACTERS, TEAM_MODES
        from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
        from standalone.games.ggx.shared.team import prepare_team
        from standalone.games.ggx.tasks.event import run_event

        for slot in ("preset_1", "preset_5", "preset_9"):
            self.assertIn(slot, TEAM_MODES)
        for ch in ("芙露特·梅尔维尔", "西耶娜", "阿雅·莫诺维", "珠濑王姬"):
            self.assertIn(ch, DATE_CHARACTERS)

        # Quest difficulty + preset_1 validates cleanly
        q_plan = validate_and_freeze({
            "schema": 1, "mode": "observe", "case": "",
            "queue": [{"item_id": "q1", "task": "quest", "params": {"times": 1, "difficulty": "hard", "team": "preset_1"}}],
        }, catalog=GGX_CATALOG)
        self.assertEqual(q_plan.queue[0].params_dict()["difficulty"], "hard")
        self.assertEqual(q_plan.queue[0].params_dict()["team"], "preset_1")

        # prepare_team emits tap:team_preset_N
        tctx = TaskContext()
        tr = prepare_team(tctx, TaskFrame(1, page_tag="quest_prep", extra={"team_verified": True}), "preset_2", scope="s1")
        self.assertTrue(tr.waiting)
        self.assertEqual(tr.actions, ("tap:team_preset_2",))

        # Event offline state machine
        ectx = TaskContext()
        ev_res = run_event(ectx, [
            TaskFrame(1, page_tag="event_hub", extra={"story_open": True}),
            TaskFrame(2, page_tag="event_stage_prep", extra={"kind": "story", "difficulty": "hard", "stage": "1-1"}),
            TaskFrame(3, page_tag="battle_result", texts=("VICTORY",), extra={"result": "win"}),
            TaskFrame(4, page_tag="event_missions", extra={"claimable": True}),
        ], do_story=True, difficulty="hard", do_challenge=False, claim_missions=True, team="default", max_stages=3)
        self.assertEqual(ev_res.status, TaskStatus.SUCCESS)
        self.assertEqual(ev_res.details["story_wins"], 1)
        self.assertEqual(ev_res.details["missions_claimed"], 1)

    def test_empty_branches_skip_with_zero_writes(self) -> None:
        from standalone.games.ggx.live_executor import _run_live_group, _run_live_sim

        class _ZeroWriteLive:
            total_writes = 0

            def go_to_levels(self, **_k):
                raise AssertionError("should not navigate for empty branches")

        grp_item = QueueItem("g1", "group", {"branches": []})
        sim_item = QueueItem("s1", "sim", {"branches": []})
        g_res = _run_live_group(_ZeroWriteLive(), grp_item)
        s_res = _run_live_sim(_ZeroWriteLive(), sim_item)
        self.assertEqual(g_res.status, TaskStatus.SKIPPED)
        self.assertEqual(g_res.reason, "group_empty_branches")
        self.assertEqual(g_res.writes, 0)
        self.assertEqual(s_res.status, TaskStatus.SKIPPED)
        self.assertEqual(s_res.reason, "sim_empty_branches")
        self.assertEqual(s_res.writes, 0)

    def test_maze_team_load_failure_rejects_pending_op(self) -> None:
        from unittest.mock import patch
        from standalone.games.ggx.live_executor import _run_live_maze

        events: list[tuple[str, str]] = []
        img = np.full((720, 1280, 3), (150, 90, 250), dtype=np.uint8)
        hub_lf = LiveFrame(
            frame_id=1, image_bgr=None, serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(TextMatch("迷宫", Box(100, 100, 80, 30), 0.99),),
            nav_home_match=None, nav_home_template_available=True,
            classification=PageClassification(1, "level_list_ready", reason="test"),
            obs=FrameObservation(frame_id=1, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        start_lf = LiveFrame(
            frame_id=2, image_bgr=img, serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(
                TextMatch("迷宫探索", Box(100, 60, 120, 30), 0.99),
                TextMatch("探索准备", Box(1080, 580, 120, 30), 0.99),
            ),
            nav_home_match=None, nav_home_template_available=True,
            classification=PageClassification(2, "unknown", reason="test"),
            obs=FrameObservation(frame_id=2, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        prep_lf = LiveFrame(
            frame_id=3, image_bgr=img, serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(
                TextMatch("关卡准备", Box(100, 60, 120, 30), 0.99),
                TextMatch("区域", Box(200, 60, 80, 30), 0.99),
                TextMatch("编队列表", Box(1120, 540, 100, 30), 0.99),
            ),
            nav_home_match=None, nav_home_template_available=True,
            classification=PageClassification(3, "unknown", reason="test"),
            obs=FrameObservation(frame_id=3, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        home_lf = _make_frame(["总战力"], fid=4, page="home")

        class _FakeMazeLive:
            total_writes = 0
            cancel_token = CancelToken()

            def go_to_levels(self, **_k):
                return True, hub_lf

            def capture_and_read(self, **_k):
                self._n = getattr(self, "_n", 0) + 1
                return start_lf if self._n == 1 else prep_lf

            def tap(self, *_a, **_k):
                self.total_writes += 1
                return True, "ok"

            def sleep_cancellable(self, _s):
                return True

            def scoped_op_id(self, kind, target):
                return f"{kind}:{target}"

            def begin_op(self, op_id, *_a, **_k):
                events.append(("begin", op_id))
                return "CREATED"

            def reject_op(self, op_id, *, reason=""):
                events.append(("reject", f"{op_id}:{reason}"))

            def ensure_home(self, **_k):
                return True, home_lf, 2

        item = QueueItem("mz1", "maze", {"team": "preset_2"})
        with patch("standalone.games.ggx.live_executor._apply_battle_team", return_value=None):
            res = _run_live_maze(_FakeMazeLive(), item)
        self.assertEqual(res.status, TaskStatus.RECOGNITION)
        self.assertEqual(res.reason, "team_not_loaded")
        self.assertEqual(events, [("begin", "maze:area_default_r1"), ("reject", "maze:area_default_r1:team_not_loaded")])

    def test_ensure_quest_difficulty_retries_until_confirmed(self) -> None:
        from standalone.games.ggx.live_executor import _ensure_quest_difficulty

        img_norm = np.zeros((720, 1280, 3), dtype=np.uint8)
        img_norm[515:580, 30:450] = (230, 130, 40)
        img_hard = np.zeros((720, 1280, 3), dtype=np.uint8)
        img_hard[515:580, 30:450] = (40, 60, 230)

        def mk(fid, img):
            return LiveFrame(
                frame_id=fid, image_bgr=img, serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE,
                texts=(TextMatch("修改难度", Box(1100, 535, 110, 30), 0.99),),
                nav_home_match=None, nav_home_template_available=True,
                classification=PageClassification(fid, "unknown", reason="test"),
                obs=FrameObservation(frame_id=fid, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
            )

        seq = [mk(2, img_norm), mk(3, img_hard)]

        class _FakeDiffLive:
            cancel_token = CancelToken()
            taps = 0

            def emit(self, *_a):
                pass

            def tap(self, *_a, **_k):
                self.taps += 1
                return True, "ok"

            def sleep_cancellable(self, _s):
                return True

            def capture_and_read(self, **_k):
                return seq.pop(0)

        fake = _FakeDiffLive()
        out = _ensure_quest_difficulty(fake, mk(1, img_norm), "hard", item_id="q1", task="quest", perm="live.quest")
        self.assertEqual(fake.taps, 1)
        self.assertEqual(_detect_quest_difficulty(out.image_bgr), "hard")

    def test_maze_step_ignores_route_title_in_top_bar(self) -> None:
        from standalone.games.ggx.live_executor import _run_live_maze

        img = np.full((720, 1280, 3), (150, 90, 250), dtype=np.uint8)
        hub_lf = LiveFrame(
            frame_id=1, image_bgr=None, serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(TextMatch("迷宫", Box(100, 100, 80, 30), 0.99),),
            nav_home_match=None, nav_home_template_available=True,
            classification=PageClassification(1, "level_list_ready", reason="test"),
            obs=FrameObservation(frame_id=1, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        start_lf = LiveFrame(
            frame_id=2, image_bgr=img, serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(
                TextMatch("迷宫探索", Box(100, 60, 120, 30), 0.99),
                TextMatch("探索准备", Box(1080, 580, 120, 30), 0.99),
            ),
            nav_home_match=None, nav_home_template_available=True,
            classification=PageClassification(2, "unknown", reason="test"),
            obs=FrameObservation(frame_id=2, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        route_lf = LiveFrame(
            frame_id=3, image_bgr=img, serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE,
            texts=(
                TextMatch("路线选择", Box(590, 16, 102, 30), 0.99),
                TextMatch("进度", Box(520, 70, 60, 24), 0.99),
                TextMatch("1/10", Box(590, 70, 60, 24), 0.99),
            ),
            nav_home_match=None, nav_home_template_available=True,
            classification=PageClassification(3, "unknown", reason="test"),
            obs=FrameObservation(frame_id=3, device_serial="DEV-A", foreground_package=DEFAULT_GAME_PACKAGE),
        )
        home_lf = _make_frame(["总战力"], fid=4, page="home")
        taps: list[tuple[int, int, str]] = []

        class _FakeRouteLive:
            total_writes = 0
            cancel_token = CancelToken()

            def go_to_levels(self, **_k):
                return True, hub_lf

            def capture_and_read(self, **_k):
                self._n = getattr(self, "_n", 0) + 1
                return start_lf if self._n == 1 else route_lf

            def tap(self, _lf, x, y, *, detail, **_k):
                taps.append((x, y, detail))
                self.total_writes += 1
                return True, "ok"

            def sleep_cancellable(self, _s):
                return True

            def scoped_op_id(self, kind, target):
                return f"{kind}:{target}"

            def begin_op(self, *_a, **_k):
                return "CREATED"

            def confirm_op(self, *_a, **_k):
                pass

            def unknown_op(self, *_a, **_k):
                pass

            def ensure_home(self, **_k):
                return True, home_lf, 2

        _run_live_maze(_FakeRouteLive(), QueueItem("mz2", "maze", {}))
        self.assertFalse(any(detail == "maze_step" for _, _, detail in taps), taps)


if __name__ == "__main__":
    unittest.main()
