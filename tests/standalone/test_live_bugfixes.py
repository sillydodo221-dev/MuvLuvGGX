"""Regression tests for real-device issues discovered on live MuMuPlayer runs."""

from __future__ import annotations

import time
import unittest
from unittest.mock import patch

from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import CapturedFrame
from standalone.adapters.vision.types import Box, TemplateMatch, TextMatch, VisionResult, VisionStatus
from standalone.contracts import TaskStatus
from standalone.games.ggx.pages.home import FrameObservation, classify_frame, find_dig_cart_target
from standalone.games.ggx.shared.battle import classify_battle_result
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.tasks.activity import ACTIVITY_CONFIRM_BUTTONS, run_activity
from standalone.games.ggx.tasks.group import run_group
from standalone.studio.monitor import PREVIEW_HEIGHT, PREVIEW_WIDTH, DeviceMonitorService


class LiveBugfixTests(unittest.TestCase):
    def test_home_achievement_toast_with_login_word_is_not_blocked(self) -> None:
        obs = FrameObservation(
            frame_id=1,
            device_serial="127.0.0.1:16384",
            foreground_package="com.erolabs.kms.muvluvgg",
            texts=(
                TextMatch("RANK 62", Box(100, 40, 90, 24), 0.99),
                TextMatch("总战力 526,619", Box(220, 40, 140, 24), 0.99),
                TextMatch("已达成活动任务！活动期间累计登录游戏2天", Box(350, 40, 320, 32), 0.97),
                TextMatch("首页", Box(440, 668, 40, 24), 0.99),
                TextMatch("社团", Box(550, 668, 40, 24), 0.99),
                TextMatch("剧情", Box(660, 668, 40, 24), 0.99),
                TextMatch("关卡", Box(770, 668, 40, 24), 0.99),
                TextMatch("礼物", Box(1210, 180, 40, 24), 0.99),
                TextMatch("任务", Box(1210, 260, 40, 24), 0.99),
                TextMatch("好友", Box(1210, 340, 40, 24), 0.99),
            ),
        )
        cls = classify_frame(obs)
        self.assertEqual(cls.page, "home", cls)

        # Real rollover / re-login prompt MUST still block!
        obs_relogin = FrameObservation(
            frame_id=2,
            device_serial="127.0.0.1:16384",
            foreground_package="com.erolabs.kms.muvluvgg",
            texts=(TextMatch("由于日期变更，需要重新登录。", Box(500, 350, 260, 30), 0.99),),
        )
        self.assertEqual(classify_frame(obs_relogin).page, "blocker:login_or_title")

    def test_group_traditional_chinese_inactive_skips_with_zero_writes(self) -> None:
        ctx = TaskContext()
        res = run_group(
            ctx,
            [TaskFrame(1, page_tag="group_stage", texts=("社团", "非活動期間"), extra={"branch": "first", "remaining": 3})],
        )
        self.assertEqual(res.status, TaskStatus.SKIPPED)
        self.assertEqual(res.reason, "group_inactive_non_event_period")
        self.assertEqual(res.writes, 0)

    def test_activity_accepts_english_ok_confirm_button_and_rejects_unknown_label(self) -> None:
        self.assertIn("OK", ACTIVITY_CONFIRM_BUTTONS)
        r_ok = run_activity(
            TaskContext(),
            [TaskFrame(1, page_tag="activity_confirm", extra={"is_activity_confirm": True, "confirm_label": "OK"})],
        )
        self.assertEqual(r_ok.status, TaskStatus.SUCCESS)
        r_bad = run_activity(
            TaskContext(),
            [TaskFrame(1, page_tag="activity_confirm", extra={"is_activity_confirm": True, "confirm_label": "100 刷新"})],
        )
        self.assertEqual(r_bad.status, TaskStatus.BLOCKED)

    def test_level_list_with_maze_upgrade_description_not_popup(self) -> None:
        obs = FrameObservation(
            frame_id=3,
            device_serial="127.0.0.1:16384",
            foreground_package="com.erolabs.kms.muvluvgg",
            texts=(
                TextMatch("关卡", Box(100, 30, 80, 28), 0.99),
                TextMatch("主线关卡", Box(800, 280, 120, 36), 0.99),
                TextMatch("可在此获取角色的技能升级材料", Box(120, 460, 360, 28), 0.98),
            ),
            nav_home_match=TemplateMatch(Box(1070, 12, 45, 44), 0.98),
            nav_home_template_available=True,
        )
        self.assertEqual(classify_frame(obs).page, "level_list_ready")

        obs_rank_up = FrameObservation(
            frame_id=4,
            device_serial="127.0.0.1:16384",
            foreground_package="com.erolabs.kms.muvluvgg",
            texts=(TextMatch("RANK升级", Box(540, 200, 180, 40), 0.99),),
        )
        self.assertEqual(classify_frame(obs_rank_up).page, "blocker:popup")

    def test_dig_cart_roi_ignores_event_banner_hours(self) -> None:
        obs = FrameObservation(
            frame_id=5,
            device_serial="127.0.0.1:16384",
            foreground_package="com.erolabs.kms.muvluvgg",
            texts=(
                TextMatch("还剩8天12小时", Box(1100, 560, 140, 24), 0.98),
                TextMatch("1小时29分钟", Box(910, 560, 110, 24), 0.98),
            ),
        )
        pt = find_dig_cart_target(obs)
        self.assertIsNotNone(pt)
        assert pt is not None
        self.assertLess(pt[0], 1070)
        self.assertEqual(pt[0], 965)

        obs_banner_only = FrameObservation(
            frame_id=6,
            device_serial="127.0.0.1:16384",
            foreground_package="com.erolabs.kms.muvluvgg",
            texts=(TextMatch("还剩8天12小时", Box(1100, 560, 140, 24), 0.98),),
        )
        self.assertIsNone(find_dig_cart_target(obs_banner_only))

    def test_battle_result_exercise_finish_screen(self) -> None:
        out_win = classify_battle_result(
            TaskFrame(1, texts=("FINISH", "伤害统计", "RANKING", "Score 181,390", "达成进度 66%", "战斗报告", "下一步"))
        )
        self.assertEqual(out_win.result, "win")
        self.assertEqual(out_win.reason, "exercise_finish_settled")

        out_bare = classify_battle_result(TaskFrame(2, texts=("战斗报告",)))
        self.assertEqual(out_bare.result, "unknown")
        self.assertEqual(out_bare.reason, "report_title_alone_not_victory")

        out_defeat = classify_battle_result(TaskFrame(3, texts=("FINISH", "败北", "下一步")))
        self.assertEqual(out_defeat.result, "lose")

    def test_monitor_1080p30_caches_ocr_and_reuses_cached_foreground(self) -> None:
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")
        from pathlib import Path

        class _NonHeartbeatProbe:
            def __init__(self) -> None:
                self.fid = 0
                self.last_backend = "fake_ipc"

            def capture_frame(self, *, timeout_s: float = 5.0, read_foreground: bool = False) -> CapturedFrame:
                self.fid += 1
                arr = np.full((720, 1280, 3), 128, dtype=np.uint8)
                arr[:360, :, :] = 200
                return CapturedFrame(
                    frame_id=self.fid,
                    monotonic_ms=int(time.monotonic() * 1000),
                    width=1280,
                    height=720,
                    image_bgr=arr,
                    foreground_package="com.erolabs.kms.muvluvgg" if read_foreground else "",
                    serial="DEV-A",
                    raw_size_bytes=1280 * 720 * 4,
                )

            def close(self) -> None:
                pass

        mon = DeviceMonitorService(probe_factory=lambda _b: _NonHeartbeatProbe(), max_fps=30, resource_dir=Path("."))
        try:
            mon.start(BoundDevice(adb_path=Path("adb.exe"), serial="DEV-A", state="device", model="", session_id="s1"))
            time.sleep(0.25)
            snap = mon.snapshot(include_image=True, last_seq=0)
            self.assertEqual(snap["width"], PREVIEW_WIDTH)
            self.assertEqual(snap["height"], PREVIEW_HEIGHT)
            self.assertEqual(snap["max_fps"], 30)
            self.assertTrue(snap["image"].startswith("data:image/jpeg;base64,"))
            # Non-heartbeat parse must inherit cached foreground and construct OCR only once
            fake_home = VisionResult(
                frame_id=1,
                status=VisionStatus.HIT,
                matches=(
                    TextMatch("RANK 64", Box(100, 40, 90, 24), 0.99),
                    TextMatch("总战力 526,619", Box(220, 40, 140, 24), 0.99),
                    TextMatch("首页", Box(440, 668, 40, 24), 0.99),
                    TextMatch("社团", Box(550, 668, 40, 24), 0.99),
                    TextMatch("剧情", Box(660, 668, 40, 24), 0.99),
                    TextMatch("关卡", Box(770, 668, 40, 24), 0.99),
                    TextMatch("任务", Box(1210, 260, 40, 24), 0.99),
                ),
            )
            with patch("standalone.adapters.vision.ocr.OcrEngine") as mock_ocr:
                mock_ocr.return_value.recognize.return_value = fake_home
                r1 = mon.parse_current_frame()
                r2 = mon.parse_current_frame()
                self.assertEqual(mock_ocr.call_count, 1)
            self.assertTrue(r1["ok"], r1)
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r1["page"], "home")
            self.assertEqual(r2["page"], "home")
            self.assertEqual(r1["device_writes"], 0)
        finally:
            mon.close()

    def test_event_hub_blank_placeholder_detected_without_blind_taps(self) -> None:
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")
        from standalone.games.ggx.live_executor import LiveFrame, _is_event_hub, _is_event_hub_blank
        from standalone.games.ggx.pages.home import PageClassification

        def _lf(fid, img, texts):
            cls = PageClassification("unknown", "candidate", (), (), ())
            obs = FrameObservation(fid, "127.0.0.1:16384", "com.erolabs.kms.muvluvgg", texts)
            return LiveFrame(fid, img, "127.0.0.1:16384", "com.erolabs.kms.muvluvgg", texts, None, False, cls, obs, False, "", "fake", 0, 0, 0.0)

        blank = np.zeros((720, 1280, 3), dtype=np.uint8)
        blank[:, :, 0] = 173
        blank[:, :, 1] = 178
        blank[:, :, 2] = 181
        texts = (
            TextMatch("活动", Box(106, 20, 55, 29), 0.99),
            TextMatch("兑换", Box(769, 19, 48, 29), 0.99),
            TextMatch("首页", Box(432, 675, 39, 18), 0.99),
        )
        lf_blank = _lf(1, blank, texts)
        self.assertTrue(_is_event_hub(lf_blank))
        self.assertTrue(_is_event_hub_blank(lf_blank))

        # Transparent hub leaking home wallpaper with ZERO body controls must ALSO be detected as blank.
        rich = blank.copy()
        rich[200:350, 300:600] = (20, 220, 240)
        lf_transparent = _lf(2, rich, texts)
        self.assertTrue(_is_event_hub_blank(lf_transparent))

        # A populated event hub with body controls must NOT be treated as blank.
        lf_populated = _lf(3, rich, texts + (TextMatch("任务", Box(440, 560, 56, 28), 0.99),))
        self.assertFalse(_is_event_hub_blank(lf_populated))

    def test_date_name_does_not_fold_distinct_kanji(self) -> None:
        from standalone.games.ggx.live_executor import _date_name

        self.assertNotEqual(_date_name("壬"), _date_name("王"))
        self.assertEqual(_date_name("菲 · 德雷泽"), _date_name("菲德雷泽"))
        self.assertEqual(_date_name("月之瀬千佑留"), _date_name("月之濑千佑留"))

    def test_exercise_selector_taps_left_regular_card_not_locked_general(self) -> None:
        from unittest.mock import MagicMock
        from standalone.contracts import QueueItem
        from standalone.games.ggx.live_executor import LiveFrame, _run_live_exercise
        from standalone.games.ggx.pages.home import PageClassification

        def _lf(fid, page, texts):
            cls = PageClassification(page, "confirmed" if page != "unknown" else "candidate", (), (), ())
            obs = FrameObservation(fid, "127.0.0.1:16384", "com.erolabs.kms.muvluvgg", texts)
            return LiveFrame(fid, None, "127.0.0.1:16384", "com.erolabs.kms.muvluvgg", texts, None, False, cls, obs, False, "", "fake", 0, 0, 0.0)

        taps: list[tuple[str, int, int]] = []
        lf_overlay = _lf(2, "unknown", (
            TextMatch("综合战术演习", Box(671, 526, 282, 46), 0.99),
            TextMatch("不断优化队伍编队", Box(78, 406, 223, 28), 0.98),
        ))
        lf_inside = _lf(3, "unknown", (TextMatch("今日还剩0次", Box(1080, 535, 160, 26), 0.99),))
        live = MagicMock()
        live.total_writes = 0
        live.cancel_token.is_cancelled = False
        live.go_to_levels.return_value = (True, _lf(1, "level_list_ready", (TextMatch("战术演习", Box(970, 440, 100, 48), 0.99),)))
        frames = iter([lf_overlay, lf_inside])
        live.capture_and_read.side_effect = lambda **_kw: next(frames, lf_inside)
        live.ensure_home.return_value = (True, lf_inside, 0)

        def fake_tap(_f, x, y, detail="", **_kw):
            taps.append((detail, x, y))
            return True, "ok"

        live.tap.side_effect = fake_tap
        out = _run_live_exercise(live, QueueItem("ex1", "exercise", {}))
        self.assertEqual(out.status, TaskStatus.SKIPPED)
        self.assertEqual(out.reason, "exercise_remaining_zero")
        pick_taps = [t for t in taps if t[0] == "exercise_pick_regular"]
        self.assertEqual(pick_taps, [("exercise_pick_regular", 330, 420)])

    def test_date_strict_absent_returns_skipped_and_resets_scroll_on_back(self) -> None:
        from pathlib import Path
        from unittest.mock import MagicMock
        from standalone.contracts import QueueItem
        from standalone.games.ggx.live_executor import LiveFrame, _run_live_date
        from standalone.games.ggx.pages.home import PageClassification

        def _lf(fid, page, texts):
            cls = PageClassification(page, "confirmed" if page != "unknown" else "candidate", (), (), ())
            obs = FrameObservation(fid, "127.0.0.1:16384", "com.erolabs.kms.muvluvgg", texts)
            return LiveFrame(fid, None, "127.0.0.1:16384", "com.erolabs.kms.muvluvgg", texts, None, False, cls, obs, False, "", "fake", 0, 0, 0.0)

        lf_home = _lf(1, "home", (TextMatch("学员", Box(850, 660, 60, 30), 0.99),))
        lf_list = _lf(2, "unknown", (
            TextMatch("DATE AREA", Box(60, 100, 140, 30), 0.99),
            TextMatch("今日剩余次数5/5", Box(540, 105, 220, 30), 0.99),
        ))
        lf_map = _lf(3, "unknown", (
            TextMatch("区域详情", Box(620, 160, 110, 30), 0.99),
            TextMatch("今日剩余次数5/5", Box(540, 105, 220, 30), 0.99),
        ))
        swipes: list[tuple[int, int, int, int]] = []
        state = {"on_map": False}
        live = MagicMock()
        live.total_writes = 0
        live.resource_dir = Path(".")
        live.cancel_token.is_cancelled = False
        live.ensure_home.return_value = (True, lf_home, 0)
        live.swipe.side_effect = lambda x1, y1, x2, y2, **_kw: swipes.append((x1, y1, x2, y2))

        def fake_tap(_f, _x, _y, detail="", **_kw):
            if detail.startswith("date_pick_campus_"):
                state["on_map"] = True
            elif detail in ("date_back_to_campus_list", "date_campus_exhausted"):
                state["on_map"] = False
            return True, "ok"

        live.tap.side_effect = fake_tap
        live.capture_and_read.side_effect = lambda **_kw: lf_map if state["on_map"] else lf_list
        with patch("standalone.games.ggx.live_executor._stabilize_date_campus",
                   side_effect=lambda *_a, **_kw: (lf_map if state["on_map"] else lf_list, 0)), \
             patch("standalone.games.ggx.live_executor._date_rooms", return_value=[]):
            out = _run_live_date(live, QueueItem("dt1", "date", {"times": 1, "characters": ["不存在角色X"], "allow_fallback": False}))
        self.assertEqual(out.status, TaskStatus.SKIPPED)
        self.assertEqual(out.reason, "date_target_not_present")
        self.assertEqual(out.details["campuses_scanned"], 8)
        # Campuses 4, 5, 6, 7 must EACH swipe down after back resets the list scroll!
        self.assertEqual(len(swipes), 4)

    def test_date_polls_after_avatar_tap_and_cancels_delayed_modal(self) -> None:
        from pathlib import Path
        from unittest.mock import MagicMock
        from standalone.contracts import QueueItem
        from standalone.games.ggx.live_executor import LiveFrame, _run_live_date
        from standalone.games.ggx.pages.home import PageClassification

        def _lf(fid, page, texts):
            cls = PageClassification(page, "confirmed" if page != "unknown" else "candidate", (), (), ())
            obs = FrameObservation(fid, "127.0.0.1:16384", "com.erolabs.kms.muvluvgg", texts)
            return LiveFrame(fid, None, "127.0.0.1:16384", "com.erolabs.kms.muvluvgg", texts, None, False, cls, obs, False, "", "fake", 0, 0, 0.0)

        lf_home = _lf(1, "home", (TextMatch("学员", Box(850, 660, 60, 30), 0.99),))
        lf_list = _lf(2, "unknown", (
            TextMatch("DATE AREA", Box(60, 100, 140, 30), 0.99),
            TextMatch("今日剩余次数5/5", Box(540, 105, 220, 30), 0.99),
        ))
        lf_map = _lf(3, "unknown", (
            TextMatch("区域详情", Box(620, 160, 110, 30), 0.99),
            TextMatch("今日剩余次数5/5", Box(540, 105, 220, 30), 0.99),
        ))
        lf_confirm = _lf(4, "unknown", (
            TextMatch("塔奇雅娜·德罗兹多娃", Box(440, 278, 220, 28), 0.99),
            TextMatch("是否与所选学员进行约会？", Box(520, 340, 240, 28), 0.99),
            TextMatch("取消", Box(490, 530, 62, 32), 0.99),
        ))
        taps: list[str] = []
        seq = {"step": 0}
        live = MagicMock()
        live.total_writes = 0
        live.resource_dir = Path(".")
        live.cancel_token.is_cancelled = False
        live.ensure_home.return_value = (True, lf_home, 0)

        def fake_tap(_f, _x, _y, detail="", **_kw):
            taps.append(detail)
            if detail.startswith("date_pick_campus_"):
                seq["step"] = 0.5
            elif detail == "date_avatar_name_check":
                seq["step"] = 1
            elif detail == "date_cancel_unmatched":
                seq["step"] = 2
            elif detail in ("date_back_to_campus_list", "date_campus_exhausted"):
                seq["step"] = 0
            return True, "ok"

        live.tap.side_effect = fake_tap
        poll_frames = iter([lf_map, lf_confirm])
        live.capture_and_read.side_effect = lambda **_kw: (
            next(poll_frames, lf_map) if seq["step"] == 1 else (lf_map if seq["step"] == 0.5 else lf_list)
        )
        with patch("standalone.games.ggx.live_executor._stabilize_date_campus",
                   side_effect=lambda *_a, **_kw: (lf_map if seq["step"] == 2 else lf_list, 0)), \
             patch("standalone.games.ggx.live_executor._date_rooms",
                   side_effect=lambda _f: [(396, 486)] if "date_cancel_unmatched" not in taps else []):
            out = _run_live_date(live, QueueItem("dt1", "date", {"times": 1, "characters": ["不存在角色X"], "allow_fallback": False}))
        self.assertIn("date_cancel_unmatched", taps)
        self.assertEqual(out.status, TaskStatus.SKIPPED)
        self.assertEqual(out.reason, "date_target_not_present")

    def test_date_success_banner_classified_as_popup_even_on_home(self) -> None:
        obs = FrameObservation(
            frame_id=9,
            device_serial="127.0.0.1:16384",
            foreground_package="com.erolabs.kms.muvluvgg",
            texts=(
                TextMatch("RANK 71", Box(100, 40, 90, 24), 0.99),
                TextMatch("总战力 570,361", Box(220, 40, 140, 24), 0.99),
                TextMatch("首页", Box(440, 668, 40, 24), 0.99),
                TextMatch("社团", Box(550, 668, 40, 24), 0.99),
                TextMatch("剧情", Box(660, 668, 40, 24), 0.99),
                TextMatch("关卡", Box(770, 668, 40, 24), 0.99),
                TextMatch("任务", Box(1210, 260, 40, 24), 0.99),
                TextMatch("约会圆满成功", Box(800, 240, 180, 32), 0.99),
                TextMatch("DATE SUCCESSFUL", Box(800, 290, 200, 28), 0.99),
            ),
        )
        self.assertEqual(classify_frame(obs).page, "blocker:popup")


if __name__ == "__main__":
    unittest.main()
