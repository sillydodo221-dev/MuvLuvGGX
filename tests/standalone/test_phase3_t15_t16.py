"""Phase 3 tests covering T15 (group/maze/event branches) and T16 (shared rules + frontend split)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import numpy as np

from standalone.adapters.ledger import LedgerStore
from standalone.adapters.vision.types import Box, TextMatch
from standalone.contracts import QueueItem, TaskStatus
from standalone.engine.dispatch import DELIVERY_SENT_OK
from standalone.engine.steps import CancelToken
from standalone.games.ggx import live_executor as le
from standalone.games.ggx.pages.home import FrameObservation, classify_frame
from standalone.games.ggx.shared.rules import (
    EnhanceObservation,
    RankObservation,
    decide_enhance_post_upgrade,
    decide_enhance_pre_upgrade,
    decide_rank_entry,
    decide_rank_home_cleanup,
    decide_rank_post_claim,
    decide_rank_pre_claim,
)
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.tasks.enhance import run_enhance
from standalone.games.ggx.tasks.rank import run_rank
from standalone.studio.app import load_bundled_html


def _tm(text: str, x: int = 320, y: int = 300, w: int = 120, h: int = 36) -> TextMatch:
    return TextMatch(text, Box(max(0, x - w // 2), max(0, y - h // 2), w, h), 0.99)


def _frame(fid: int, texts: tuple[TextMatch, ...], *, img: np.ndarray | None = None, read_error: str = "") -> le.LiveFrame:
    arr = np.zeros((720, 1280, 3), dtype=np.uint8) if img is None else img
    obs = FrameObservation(
        frame_id=fid,
        device_serial="fake",
        foreground_package="" if read_error else "com.erolabs.kms.muvluvgg",
        texts=texts,
        nav_home_template_available=False,
        read_error=read_error,
        source="phase3_test",
    )
    cls = classify_frame(obs)
    return le.LiveFrame(
        frame_id=fid,
        image_bgr=arr,
        serial="fake",
        foreground_package="" if read_error else "com.erolabs.kms.muvluvgg",
        texts=texts,
        nav_home_match=None,
        nav_home_template_available=False,
        classification=cls,
        obs=obs,
        read_error=read_error,
    )


def _pink_img(active: bool = True, box: tuple[int, int, int, int] = (1000, 560, 260, 120)) -> np.ndarray:
    img = np.zeros((720, 1280, 3), dtype=np.uint8)
    x, y, w, h = box
    # Active luminous pink (high sat/val) vs dim grey
    img[y : y + h, x : x + w] = (130, 45, 255) if active else (90, 90, 90)
    return img


class _ScriptedLive:
    def __init__(self, ledger: LedgerStore, frames: list[le.LiveFrame], *, run_id: str = "r_p3") -> None:
        self.ledger = ledger
        self.frames = list(frames)
        self.idx = 0
        self.seq = 0
        self.total_writes = 0
        self.driver_calls = 0
        self.sent_ok_writes = 0
        self.sent_unknown_writes = 0
        self.last_tap_status = DELIVERY_SENT_OK
        self.cancel_token = CancelToken()
        self.run_id = run_id
        self.period_key = "2026-12-27"
        self.anon_account_id = "acct_p3"
        self.region = "jp"
        self.serial = "fake"
        self.mode = "live"
        self.allowed_tasks = frozenset({"group", "maze", "event", "rank", "enhance"})
        self.allowed_capabilities = frozenset()
        self.level_rank_tpl = None
        self.victory_tpl = None
        self.taps: list[str] = []

    def _next(self) -> le.LiveFrame:
        self.seq += 1
        if self.idx < len(self.frames):
            base = self.frames[self.idx]
            self.idx += 1
        else:
            base = self.frames[-1]
        return le.LiveFrame(
            frame_id=self.seq,
            image_bgr=base.image_bgr,
            serial=base.serial,
            foreground_package=base.foreground_package,
            texts=base.texts,
            nav_home_match=base.nav_home_match,
            nav_home_template_available=base.nav_home_template_available,
            classification=base.classification,
            obs=base.obs,
            is_blank=base.is_blank,
            read_error=base.read_error,
        )

    def scoped_op_id(self, task: str, target: str, suffix: str = "") -> str:
        s = f":{suffix}" if suffix else ""
        return f"{self.anon_account_id}:{self.region}:{task}:{target}:{self.period_key}{s}"

    def begin_op(self, op_id: str, task_kind: str, target: str, *, item_id: str, expected_cost: int = 0, pre_evidence: str = "") -> str:
        res = self.ledger.begin_pending(
            operation_id=op_id,
            run_id=self.run_id,
            item_id=item_id,
            anon_account_id=self.anon_account_id,
            region=self.region,
            serial=self.serial,
            task_kind=task_kind,
            target=target,
            period_key=self.period_key,
            expected_cost=expected_cost,
            pre_evidence=pre_evidence,
        )
        return res[0] if isinstance(res, tuple) else str(res)

    def confirm_op(self, op_id: str, *, actual_cost: int = 0, post_evidence: str = "", reason: str = "") -> None:
        self.ledger.confirm(op_id, actual_cost=actual_cost, post_evidence=post_evidence, reason=reason)

    def reject_op(self, op_id: str, *, reason: str = "") -> None:
        self.ledger.reject(op_id, reason=reason)

    def unknown_op(self, op_id: str, *, reason: str = "") -> None:
        self.ledger.mark_unknown(op_id, reason=reason)

    def emit(self, *_a, **_kw) -> None:
        return None

    def match_tpl(self, *_a, **_kw):
        return None

    def dismiss_safe_popups(self, lf: le.LiveFrame, **_kw) -> le.LiveFrame:
        return lf

    def sleep_cancellable(self, _s: float) -> bool:
        return not self.cancel_token.is_cancelled

    def capture_and_read(self, **_kw) -> le.LiveFrame:
        return self._next()

    def ensure_home(self, **_kw):
        return True, _frame(self.seq + 1000, (_tm("首页", 1088, 35), _tm("任务", 1226, 246), _tm("关卡", 774, 671))), 0

    def go_to_levels(self, **_kw):
        return True, self._next()

    def tap(self, _lf: le.LiveFrame, _x: int, _y: int, *, detail: str = "", **_kw):
        self.taps.append(detail)
        self.total_writes += 1
        self.driver_calls += 1
        return True, "ok"

    def tap_delivery(self, lf: le.LiveFrame, x: int, y: int, *, detail: str = "", **kw):
        ok, rsn = self.tap(lf, x, y, detail=detail, **kw)
        return (DELIVERY_SENT_OK if ok else self.last_tap_status), rsn


class TestT15GroupBranch(unittest.TestCase):
    def test_empty_inactive_readonly_and_unsupported_branches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with LedgerStore(Path(td) / "l.sqlite3", mode="live") as db:
                # Empty branches -> 0 writes SKIPPED
                s0 = _ScriptedLive(db, [_frame(1, ())])
                r0 = le._run_live_group(s0, QueueItem("g0", "group", {"branches": []}))
                self.assertEqual((r0.status, r0.reason, s0.total_writes), (TaskStatus.SKIPPED, "group_empty_branches", 0))

                # Unsupported branch -> BLOCKED
                s1 = _ScriptedLive(db, [_frame(1, ())])
                r1 = le._run_live_group(s1, QueueItem("g1", "group", {"branches": ["challenge"]}))
                self.assertEqual((r1.status, r1.reason, s1.total_writes), (TaskStatus.BLOCKED, "group_unsupported_branch:challenge", 0))

                # Non-event period (Traditional Chinese)
                s2 = _ScriptedLive(db, [_frame(1, (_tm("非活動期間"),))])
                r2 = le._run_live_group(s2, QueueItem("g2", "group", {"branches": ["first"]}))
                self.assertEqual((r2.status, r2.reason), (TaskStatus.SKIPPED, "group_inactive_non_event_period"))
                self.assertEqual(r2.details["window_status"], "inactive")

                # Rollback switch readonly_detect_only -> no sortie
                s3 = _ScriptedLive(db, [
                    _frame(1, (_tm("压制战", 400, 300),)),
                    _frame(2, (_tm("前半战", 300, 200), _tm("NORMAL", 600, 200), _tm("剩余2次", 400, 400), _tm("出击", 1100, 620))),
                ])
                r3 = le._run_live_group(s3, QueueItem("g3", "group", {"branches": ["first"], "readonly_detect_only": True}))
                self.assertEqual((r3.status, r3.reason), (TaskStatus.SKIPPED, "group_readonly_detect_only"))
                self.assertFalse(any("sortie" in t for t in s3.taps))

                # Exhausted remaining=0 -> SKIPPED
                s4 = _ScriptedLive(db, [
                    _frame(1, (_tm("压制战", 400, 300),)),
                    _frame(2, (_tm("前半战", 300, 200), _tm("NORMAL", 600, 200), _tm("剩余0次", 400, 400), _tm("出击", 1100, 620))),
                ])
                r4 = le._run_live_group(s4, QueueItem("g4", "group", {"branches": ["first"]}))
                self.assertEqual((r4.status, r4.reason), (TaskStatus.SKIPPED, "group_first_exhausted"))

    def test_first_branch_win_confirmed_and_unchanged_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with LedgerStore(Path(td) / "l.sqlite3", mode="live") as db:
                # Positive: remaining 2 -> win -> remaining 1 -> CONFIRMED
                s_ok = _ScriptedLive(db, [
                    _frame(1, (_tm("压制战", 400, 300),)),
                    _frame(2, (_tm("前半战", 300, 200), _tm("NORMAL", 600, 200), _tm("剩余2次", 400, 400), _tm("出击", 1100, 620))),
                    _frame(3, (_tm("前半战", 300, 200), _tm("NORMAL", 600, 200), _tm("剩余2次", 400, 400), _tm("出击", 1100, 620))),
                    _frame(4, (_tm("前半战", 300, 200), _tm("NORMAL", 600, 200), _tm("剩余1次", 400, 400))),
                ])
                with patch.object(le, "_play_battle_and_settle", return_value=("win", _frame(9, (_tm("VICTORY"),)))):
                    r_ok = le._run_live_group(s_ok, QueueItem("g_ok", "group", {"branches": ["first"], "difficulty": "NORMAL"}))
                self.assertEqual((r_ok.status, r_ok.reason), (TaskStatus.SUCCESS, "group_first_verified"))
                self.assertEqual(r_ok.details["remaining_before"], 2)
                self.assertEqual(r_ok.details["remaining_after"], 1)

                # Negative: remaining stays 2 after win -> UNKNOWN + pending op + halt_queue
                s_bad = _ScriptedLive(db, [
                    _frame(1, (_tm("压制战", 400, 300),)),
                    _frame(2, (_tm("前半战", 300, 200), _tm("NORMAL", 600, 200), _tm("剩余1次", 400, 400), _tm("出击", 1100, 620))),
                    _frame(3, (_tm("前半战", 300, 200), _tm("NORMAL", 600, 200), _tm("剩余1次", 400, 400), _tm("出击", 1100, 620))),
                    _frame(4, (_tm("前半战", 300, 200), _tm("NORMAL", 600, 200), _tm("剩余1次", 400, 400))),
                ])
                with patch.object(le, "_play_battle_and_settle", return_value=("win", _frame(9, (_tm("VICTORY"),)))):
                    r_bad = le._run_live_group(s_bad, QueueItem("g_bad", "group", {"branches": ["first"], "difficulty": "NORMAL"}))
                self.assertEqual((r_bad.status, r_bad.reason), (TaskStatus.UNKNOWN, "group_remaining_unverified"))
                self.assertTrue(r_bad.details.get("halt_queue"))
                self.assertTrue(r_bad.pending_operation_id)
                self.assertEqual(len(db.list_pending()), 1)


class TestT15MazeBranch(unittest.TestCase):
    def test_readonly_area_mismatch_and_route_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with LedgerStore(Path(td) / "l.sqlite3", mode="live") as db:
                # Readonly rollback switch
                s_ro = _ScriptedLive(db, [
                    _frame(1, (_tm("迷宫", 400, 300),)),
                    _frame(2, (_tm("迷宫探索", 400, 120), _tm("AREA 50", 640, 200))),
                ])
                r_ro = le._run_live_maze(s_ro, QueueItem("m0", "maze", {"readonly_detect_only": True}))
                self.assertEqual((r_ro.status, r_ro.reason), (TaskStatus.SKIPPED, "maze_readonly_detect_only"))
                self.assertEqual(r_ro.details["current_area"], 50)
                self.assertEqual((r_ro.details["ore_spent"], r_ro.details["diamonds_spent"]), (0, 0))

                # Multi-route floor with HP unknown -> stops without blind click
                s_hp = _ScriptedLive(db, [
                    _frame(1, (_tm("迷宫", 400, 300),)),
                    _frame(2, (_tm("迷宫探索", 400, 120), _tm("开始探索", 1120, 620))),
                    _frame(3, (_tm("路线选择", 640, 120), _tm("战斗", 420, 360), _tm("休息", 820, 360))),
                ])
                r_hp = le._run_live_maze(s_hp, QueueItem("m1", "maze", {"area": 0, "loop": 1}))
                self.assertEqual((r_hp.status, r_hp.reason), (TaskStatus.RECOGNITION, "hp_unknown_multiple_routes_blocked"))
                self.assertEqual(r_hp.details["outcome_kind"], "blocked_route")
                self.assertFalse(any("maze_route" in t for t in s_hp.taps))

                # Multi-route floor with low HP=20 <= threshold=30 -> chooses rest route and clears (clean DB)
                with LedgerStore(Path(td) / "l_rest.sqlite3", mode="live") as db_rest:
                    s_rest = _ScriptedLive(db_rest, [
                        _frame(1, (_tm("迷宫", 400, 300),)),
                        _frame(2, (_tm("迷宫探索", 400, 120), _tm("开始探索", 1120, 620))),
                        _frame(3, (_tm("路线选择", 640, 120), _tm("HP 20%", 200, 100), _tm("战斗", 420, 360), _tm("休息", 820, 360))),
                        _frame(4, (_tm("AREA CLEAR", 640, 300), _tm("下一步", 1000, 620))),
                    ], run_id="r_rest")
                    r_rest = le._run_live_maze(s_rest, QueueItem("m2", "maze", {"area": 0, "loop": 1, "hp_threshold": 30}))
                    self.assertEqual((r_rest.status, r_rest.reason), (TaskStatus.SUCCESS, "maze_floor_cleared"))
                    self.assertIn("maze_route_rest", s_rest.taps)
                    self.assertEqual(r_rest.details["outcome_kind"], "cleared")

    def test_finite_two_round_loop_and_defeat_outcome(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with LedgerStore(Path(td) / "l.sqlite3", mode="live") as db:
                # Finite 2-round loop on area 50 creates two distinct ledger ops
                s_loop = _ScriptedLive(db, [
                    _frame(1, (_tm("迷宫", 400, 300),)),
                    _frame(2, (_tm("迷宫探索", 400, 120), _tm("AREA 50", 640, 200), _tm("开始探索", 1120, 620))),
                    _frame(3, (_tm("AREA CLEAR", 640, 300), _tm("下一步", 1000, 620))),
                    _frame(4, (_tm("迷宫探索", 400, 120), _tm("AREA 50", 640, 200), _tm("开始探索", 1120, 620))),
                    _frame(5, (_tm("AREA CLEAR", 640, 300), _tm("下一步", 1000, 620))),
                ], run_id="r_loop")
                r_loop = le._run_live_maze(s_loop, QueueItem("m_loop", "maze", {"area": 50, "loop": 2}))
                self.assertEqual((r_loop.status, r_loop.details["rounds_completed"]), (TaskStatus.SUCCESS, 2))
                ops = [row.operation_id for row in db.list_all()]
                self.assertTrue(any("area_50_r1" in o for o in ops))
                self.assertTrue(any("area_50_r2" in o for o in ops))

                # Area mismatch halts BLOCKED
                s_mis = _ScriptedLive(db, [
                    _frame(1, (_tm("迷宫", 400, 300),)),
                    _frame(2, (_tm("迷宫探索", 400, 120), _tm("AREA 40", 640, 200), _tm(">", 900, 200))),
                    _frame(3, (_tm("迷宫探索", 400, 120), _tm("AREA 39", 640, 200))),
                ], run_id="r_mis")
                r_mis = le._run_live_maze(s_mis, QueueItem("m_mis", "maze", {"area": 50, "loop": 1}))
                self.assertEqual((r_mis.status, r_mis.reason), (TaskStatus.BLOCKED, "maze_unexpected_area"))

                # Defeat separated as outcome_kind="defeat"
                s_def = _ScriptedLive(db, [
                    _frame(1, (_tm("迷宫", 400, 300),)),
                    _frame(2, (_tm("迷宫探索", 400, 120), _tm("开始探索", 1120, 620))),
                    _frame(3, (_tm("探索失败", 640, 300),)),
                ], run_id="r_def")
                r_def = le._run_live_maze(s_def, QueueItem("m_def", "maze", {"area": 0, "loop": 1}))
                self.assertEqual((r_def.status, r_def.reason), (TaskStatus.SKIPPED, "maze_defeat_stopped"))
                self.assertEqual(r_def.details["outcome_kind"], "defeat")


class TestT15EventBranch(unittest.TestCase):
    def test_awaiting_window_blank_hub_and_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with LedgerStore(Path(td) / "l.sqlite3", mode="live") as db:
                # No active event -> awaiting_window
                s_none = _ScriptedLive(db, [_frame(1, (_tm("关卡", 774, 671),))])
                r_none = le._run_live_event(s_none, QueueItem("e0", "event", {}))
                self.assertEqual((r_none.status, r_none.reason), (TaskStatus.SKIPPED, "event_no_active_event"))
                self.assertEqual(r_none.details["window_status"], "awaiting_window")

                # Blank flat-grey hub -> unloaded, zero body taps
                grey = np.full((720, 1280, 3), 120, dtype=np.uint8)
                s_blank = _ScriptedLive(db, [
                    _frame(1, (_tm("EVENT", 200, 500),)),
                    _frame(2, (_tm("活动", 120, 40), _tm("兑换", 760, 40)), img=grey),
                    _frame(3, (_tm("活动", 120, 40), _tm("兑换", 760, 40)), img=grey),
                ])
                r_blank = le._run_live_event(s_blank, QueueItem("e1", "event", {}))
                self.assertEqual((r_blank.status, r_blank.reason), (TaskStatus.RECOGNITION, "event_hub_blank_or_unloaded"))
                self.assertEqual(r_blank.details["window_status"], "unloaded")
                self.assertEqual(s_blank.taps, ["event_enter_hub"])

                # Readonly detect only
                s_ro = _ScriptedLive(db, [
                    _frame(1, (_tm("EVENT", 200, 500),)),
                    _frame(2, (_tm("活动", 120, 40), _tm("ACCESS", 640, 300), _tm("STORY", 640, 400))),
                ])
                r_ro = le._run_live_event(s_ro, QueueItem("e2", "event", {"readonly_detect_only": True}))
                self.assertEqual((r_ro.status, r_ro.reason), (TaskStatus.SKIPPED, "event_readonly_detect_only"))
                self.assertEqual(r_ro.details["missions_result"], "skipped_readonly")

    def test_missions_claim_confirmed_and_already_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with LedgerStore(Path(td) / "l.sqlite3", mode="live") as db:
                pink = _pink_img(True, (1000, 610, 270, 95))
                s_ev = _ScriptedLive(db, [
                    _frame(1, (_tm("EVENT", 200, 500),)),
                    _frame(2, (_tm("活动", 120, 40), _tm("ACCESS", 640, 300), _tm("STORY", 640, 400), _tm("任务", 468, 571))),
                    _frame(3, (_tm("批量领取", 1140, 650),), img=pink),
                    _frame(4, (_tm("获得了以下奖励", 640, 300),)),
                ])
                r_ev = le._run_live_event(s_ev, QueueItem("e3", "event", {"do_story": False, "do_challenge": False, "claim_missions": True}))
                self.assertEqual((r_ev.status, r_ev.details["missions_result"]), (TaskStatus.SUCCESS, "claimed"))
                self.assertEqual(r_ev.details["story_result"], "disabled")
                self.assertEqual(r_ev.details["challenge_result"], "disabled")

                # Re-running same claim must see ALREADY_CONFIRMED and NOT click batch claim
                s_ev2 = _ScriptedLive(db, [
                    _frame(1, (_tm("EVENT", 200, 500),)),
                    _frame(2, (_tm("活动", 120, 40), _tm("ACCESS", 640, 300), _tm("STORY", 640, 400), _tm("任务", 468, 571))),
                    _frame(3, (_tm("批量领取", 1140, 650),), img=pink),
                ])
                r_ev2 = le._run_live_event(s_ev2, QueueItem("e4", "event", {"do_story": False, "do_challenge": False, "claim_missions": True}))
                self.assertEqual(r_ev2.details["missions_result"], "already_confirmed")
                self.assertNotIn("event_missions_batch_claim", s_ev2.taps)


class TestT16SharedRulesAndFrontendSplit(unittest.TestCase):
    def test_pure_rank_and_enhance_rules(self) -> None:
        self.assertEqual(decide_rank_entry(RankObservation(has_rank_entry_tpl=True, has_rank_entry_ocr=True)).action, "enter_tpl")
        self.assertEqual(decide_rank_entry(RankObservation(has_rank_entry_tpl=True, has_rank_entry_ocr=True, allow_template=False)).action, "enter_ocr")
        self.assertEqual(decide_rank_pre_claim(RankObservation(batch_btn_visible=True, batch_btn_active=False)).action, "skip_already_claimed")
        self.assertTrue(decide_rank_pre_claim(RankObservation(batch_btn_visible=True, batch_btn_active=True)).needs_ledger_begin)
        self.assertTrue(decide_rank_post_claim(RankObservation(reward_visible=True), pre_reward_visible=False).should_confirm_op)
        self.assertEqual(decide_rank_post_claim(RankObservation(reward_visible=True), pre_reward_visible=True).action, "wait")
        self.assertEqual(decide_rank_home_cleanup(RankObservation(is_home=True, home_confirm_count=1)).action, "wait")
        self.assertEqual(decide_rank_home_cleanup(RankObservation(is_home=True, home_confirm_count=2)).action, "confirm_home")

        self.assertEqual(decide_enhance_pre_upgrade(EnhanceObservation(on_level_link=True, level=75, button_enabled=True)).expected_level_after, 76)
        self.assertEqual(decide_enhance_pre_upgrade(EnhanceObservation(on_level_link=True, level=75, button_enabled=False)).action, "skip_unavailable")
        self.assertEqual(decide_enhance_pre_upgrade(EnhanceObservation(on_level_link=True, level=75, button_enabled=True, diamond_cost=50)).action, "block_unsafe")
        self.assertTrue(decide_enhance_post_upgrade(EnhanceObservation(on_level_link=True, level=76), level_before=75).should_confirm_op)
        self.assertEqual(decide_enhance_post_upgrade(EnhanceObservation(on_level_link=True, level=78), level_before=75).action, "unverified")

    def test_replay_live_parity_rank_and_enhance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with LedgerStore(Path(td) / "l1.sqlite3", mode="live") as db1, LedgerStore(Path(td) / "l2.sqlite3", mode="replay") as db2:
                # Rank already claimed -> both SKIPPED
                rep_rk = run_rank(
                    TaskContext(run_id="rk_rep", period_key="2026-12-27", ledger=db2),
                    [
                        TaskFrame(frame_id=1, page_tag="level_list", texts=("排行榜",)),
                        TaskFrame(frame_id=2, page_tag="rank_page", texts=("批量领取",), extra={"already_claimed": True}),
                    ],
                )
                live_rk = le._run_live_rank(
                    _ScriptedLive(db1, [
                        _frame(1, (_tm("排行榜", 200, 180),)),
                        _frame(2, (_tm("批量领取", 1140, 595),), img=_pink_img(False)),
                    ]),
                    QueueItem("rk", "rank", {}),
                )
                self.assertEqual(rep_rk.status, live_rk.status)
                self.assertEqual(rep_rk.status, TaskStatus.SKIPPED)

                # Enhance +1 verified -> both SUCCESS
                rep_en = run_enhance(
                    TaskContext(run_id="en_rep", period_key="2026-12-27", ledger=db2),
                    [
                        TaskFrame(frame_id=1, page_tag="level_link", extra={"level": 75, "button_enabled": True}),
                        TaskFrame(frame_id=2, page_tag="level_link", extra={"level": 76}),
                    ],
                )
                live_en = le._run_live_enhance(
                    _ScriptedLive(db1, [
                        _frame(1, (_tm("等级链接", 800, 520),)),
                        _frame(2, (_tm("等级链接", 800, 520), _tm("75/200", 500, 300), _tm("一键强化", 1120, 660)), img=_pink_img(True, (1000, 620, 260, 80))),
                        _frame(3, (_tm("等级链接", 800, 520), _tm("76/200", 500, 300))),
                    ]),
                    QueueItem("en", "enhance", {}),
                )
                self.assertEqual(rep_en.status, live_en.status)
                self.assertEqual(rep_en.status, TaskStatus.SUCCESS)

    def test_frontend_modules_inlined_and_webview_smoke(self) -> None:
        html = load_bundled_html()
        self.assertIn("window.MuvLogPoller", html)
        self.assertIn("window.MuvDraftAuth", html)
        self.assertNotIn('<script src="log_poller.js"></script>', html)
        self.assertNotIn('<script src="draft_auth.js"></script>', html)
        self.assertNotIn("https://", html.replace("https://www.w3.org", ""))

        # Verify build_public.py hook line still exists exactly once in app.js
        app_js = (ROOT / "src" / "standalone" / "studio" / "web" / "app.js").read_text(encoding="utf-8")
        hook = '    loadPresetByKey(boot.default_preset || "launch_replay");'
        self.assertEqual(app_js.count(hook), 1)

        # Clean subprocess WebView2 probe testing real JS execution of MuvLogPoller + MuvDraftAuth
        probe = "\n".join([
            "import json, time, webview",
            "from pathlib import Path",
            "lp = Path('src/standalone/studio/web/log_poller.js').read_text(encoding='utf-8')",
            "da = Path('src/standalone/studio/web/draft_auth.js').read_text(encoding='utf-8')",
            "html = f'<!doctype html><html><body><script>{lp}</script><script>{da}</script></body></html>'",
            "res = {}",
            "w = webview.create_window('p3', html=html, hidden=True)",
            "def run():",
            "    time.sleep(0.2)",
            "    js = '''window.__p3Done = false; (async () => {",
            "      const st={mode:'live',caseName:'',deviceSerial:'s1',settings:{recovery_mode:'wait',recovery_max_retries:0,recovery_timeout_s:60,max_events:1000},queue:[{item_id:'1',task:'daily',params:{allow_children:['sim_main']}}],events:[],lastSeq:0,runStatus:'running',results:{},logPaused:false,logUnread:0};",
            "      const p=window.MuvLogPoller.createLogPoller({state:st,t:k=>k});",
            "      const d=window.MuvDraftAuth.createDraftAuth({state:st,isLocked:()=>false});",
            "      const plan=d.buildRawPlan(true);",
            "      const stripped=d.stripAuthorization(plan);",
            "      d.setPendingConfirmation(plan,'dig1');",
            "      d.invalidatePendingConfirmation();",
            "      const api={async poll_state(after){const start=after+1; const end=Math.min(start+299,601); const evs=[]; for(let i=start;i<=end;i++) evs.push({seq:i,type:'step'}); return {run_id:'r1',status:'done',elapsed_ms:10,total_events:601,events:evs,next_seq:end,has_more:end<601,gap_detected:after===0,gap_range:[1,2]};}};",
            "      const dr=await p.pollUntilDrained(api,'r1');",
            "      window.__p3Out = {hasAuth:Boolean(plan.authorization),strippedHasAuth:Boolean(stripped.authorization),digestAfterInv:d.getPendingConfirmation().digest,pages:dr.pages,count:p.getState().eventCount,lastSeq:p.getState().lastSeq,gap:Boolean(p.getState().logGapWarning)};",
            "      window.__p3Done = true;",
            "    })(); 'ok' '''",
            "    w.evaluate_js(js)",
            "    for _ in range(50):",
            "        if w.evaluate_js('Boolean(window.__p3Done)'):",
            "            break",
            "        time.sleep(0.05)",
            "    res['out'] = w.evaluate_js('window.__p3Out')",
            "    w.destroy()",
            "webview.start(run, gui='edgechromium')",
            "print(json.dumps(res['out']))",
        ])
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(out["hasAuth"])
        self.assertFalse(out["strippedHasAuth"])
        self.assertEqual(out["digestAfterInv"], "")
        self.assertEqual(out["pages"], 3)
        self.assertEqual(out["count"], 601)
        self.assertEqual(out["lastSeq"], 601)
        self.assertTrue(out["gap"])


if __name__ == "__main__":
    unittest.main()
