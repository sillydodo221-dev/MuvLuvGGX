"""Phase 1A regression tests covering T01, T02, T03, and T06 safety/privacy guarantees."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import standalone
from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import CapturedFrame
from standalone.adapters.ledger import LedgerError, LedgerStore
from standalone.adapters.vision.types import Box, TextMatch, VisionResult, VisionStatus
from standalone.business_log import BusinessLogStore
from standalone.contracts import QueueItem, TaskStatus
from standalone.engine.cancel import CancelCoordinator
from standalone.engine.dispatch import (
    DELIVERY_NOT_SENT,
    DELIVERY_SENT_OK,
    DELIVERY_SENT_UNKNOWN,
    WriteGate,
)
from standalone.engine.runner import QueueRunner, evaluate_run_ok
from standalone.engine.session import ItemOutcome, RunSession
from standalone.games.ggx import live_executor as ggx
from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE, FrameObservation, classify_frame
from standalone.plan import validate_and_freeze
from standalone.studio.monitor import DeviceMonitorService


class _FakeClock:
    def __init__(self, start_ms: int = 1000) -> None:
        self.now = start_ms

    def __call__(self) -> int:
        return self.now

    def advance(self, delta_ms: int) -> None:
        self.now += delta_ms


class _FakeLock:
    is_held = True


def _pink_img(w: int = 1280, h: int = 720) -> np.ndarray:
    return np.full((h, w, 3), (125, 40, 230), dtype=np.uint8)


def _grey_img(w: int = 1280, h: int = 720) -> np.ndarray:
    return np.full((h, w, 3), (150, 150, 150), dtype=np.uint8)


def _make_frame(
    fid: int,
    *labels: tuple[str, int, int],
    img: np.ndarray | None = None,
    fg: str = DEFAULT_GAME_PACKAGE,
    serial: str = "FAKE",
    nav_home_tpl_avail: bool = True,
    read_error: str = "",
    is_blank: bool = False,
    generation: int | None = None,
    captured_mono_ms: int | None = None,
) -> ggx.LiveFrame:
    if img is None and not read_error and not is_blank:
        img = _pink_img()
    texts = tuple(TextMatch(t, Box(x - 20, y - 10, 40, 20), 0.99) for t, x, y in labels)
    obs = FrameObservation(
        frame_id=fid,
        device_serial=serial,
        foreground_package=fg,
        texts=texts,
        nav_home_match=None,
        nav_home_template_available=nav_home_tpl_avail,
        is_blank=is_blank,
        read_error=read_error,
        source="synthetic",
    )
    cls = classify_frame(obs, expected_package=DEFAULT_GAME_PACKAGE)
    return ggx.LiveFrame(
        frame_id=fid,
        image_bgr=img,
        serial=serial,
        foreground_package=fg,
        texts=texts,
        nav_home_match=None,
        nav_home_template_available=nav_home_tpl_avail,
        classification=cls,
        obs=obs,
        is_blank=is_blank,
        read_error=read_error,
        backend="fake",
        generation=generation,
        captured_mono_ms=captured_mono_ms,
    )


def _make_home_frame(fid: int) -> ggx.LiveFrame:
    return _make_frame(
        fid,
        ("RANK 64", 120, 40),
        ("总战力 500000", 260, 40),
        ("首页", 440, 670),
        ("社团", 550, 670),
        ("剧情", 660, 670),
        ("关卡", 770, 670),
        ("礼物", 1210, 180),
        ("任务", 1210, 260),
        ("好友", 1210, 340),
    )


def _make_session(
    *,
    allowed_tasks: list[str],
    write_cb,
    ledger: LedgerStore | None = None,
    coord: CancelCoordinator | None = None,
    clock: _FakeClock | None = None,
    frame_ttl_ms: int = 8000,
    generation: int = 1,
    events: list[tuple[str, dict]] | None = None,
) -> ggx.LiveRuntimeSession:
    if coord is None:
        coord = CancelCoordinator()
    with patch.object(ggx.LiveRuntimeSession, "_resolve_adb", return_value=Path("FAKE")):
        sess = ggx.LiveRuntimeSession(
            mode="live",
            serial="FAKE",
            allowed_tasks=allowed_tasks,
            cancel_token=coord.token,
            cancel_coord=coord,
            generation=generation,
            clock_ms=clock,
            frame_ttl_ms=frame_ttl_ms,
            event_sink=(lambda t, p: events.append((t, p))) if events is not None else None,
        )
    perms = {ggx.PILOT_RETURN_HOME_PERMISSION, ggx.NAV_PERM, ggx.LAUNCH_APP_PERMISSION}
    perms.update(f"live.{t}" for t in allowed_tasks)
    sess.gate = WriteGate(
        lock=_FakeLock(),  # type: ignore[arg-type]
        bound_serial="FAKE",
        expected_package=DEFAULT_GAME_PACKAGE,
        generation=generation,
        cancel_token=coord.token,
        granted_permissions=frozenset(perms),
        write_cb=write_cb,
        clock_ms=sess._clock_ms,
    )
    sess.ledger = ledger
    coord.register_write_revoker(sess.gate.revoke)
    if ledger is not None:
        coord.register_pending_ops_provider(lambda: [r.operation_id for r in ledger.list_pending()])
    sess.sleep_cancellable = lambda _s: not sess.cancel_token.is_cancelled  # type: ignore[method-assign]
    return sess


class Phase1AModuleSourceTests(unittest.TestCase):
    def test_imports_from_repo_src(self) -> None:
        mod_path = Path(standalone.__file__).resolve()
        self.assertTrue(str(mod_path).startswith(str(SRC.resolve())), f"Unexpected standalone source: {mod_path}")


class T01SingleUseFrameTests(unittest.TestCase):
    def test_same_frame_double_tap_and_tap_then_swipe_only_once(self) -> None:
        calls: list[tuple[str, int]] = []
        sess = _make_session(
            allowed_tasks=["sim"],
            write_cb=lambda it: (calls.append((it.detail, it.expected_frame_id)) or DELIVERY_SENT_OK),
        )
        f12 = _make_frame(12)
        ok1, r1 = sess.tap(f12, 300, 300, detail="sim_enter", permission_key="live.sim")
        ok2, r2 = sess.tap(f12, 300, 300, detail="sim_enter_dup", permission_key="live.sim")
        sw_dup = sess.swipe(320, 440, 320, 220, lf=f12, detail="same_frame_swipe")
        self.assertTrue(ok1, r1)
        self.assertFalse(ok2)
        self.assertEqual(r2, "frame_already_consumed")
        self.assertFalse(sw_dup)
        self.assertEqual(calls, [("sim_enter", 12)])

    def test_swipe_requires_valid_fresh_frame_and_matching_generation_and_foreground(self) -> None:
        calls: list[tuple[str, int]] = []
        clock = _FakeClock(1000)
        sess = _make_session(
            allowed_tasks=["date"],
            clock=clock,
            frame_ttl_ms=3000,
            generation=2,
            write_cb=lambda it: (calls.append((it.detail, it.expected_frame_id)) or DELIVERY_SENT_OK),
        )
        # Missing frame, zero frame_id, wrong generation, wrong foreground
        self.assertFalse(sess.swipe(320, 440, 320, 220))
        self.assertFalse(sess.swipe(320, 440, 320, 220, lf=_make_frame(0)))
        self.assertFalse(sess.swipe(320, 440, 320, 220, lf=_make_frame(5, generation=1)))
        self.assertFalse(sess.swipe(320, 440, 320, 220, lf=_make_frame(6, fg="com.other.app")))
        # Expired frame (including OCR耗时)
        f_exp = _make_frame(7, generation=2, captured_mono_ms=1000)
        clock.advance(3001)
        self.assertFalse(sess.swipe(320, 440, 320, 220, lf=f_exp))
        self.assertEqual(calls, [])

    def test_ensure_home_stops_on_missing_template_and_taps_explicit_back_once(self) -> None:
        calls: list[str] = []
        events: list[tuple[str, dict]] = []
        sess = _make_session(
            allowed_tasks=["rank"],
            events=events,
            write_cb=lambda it: (calls.append(it.detail) or DELIVERY_SENT_OK),
        )
        missing_tpl = _make_frame(1, ("主线关卡", 800, 280), nav_home_tpl_avail=False)
        sess.capture_and_read = lambda **_kw: missing_tpl  # type: ignore[method-assign]
        ok, lf_out, consec = sess.ensure_home(task="rank", max_steps=4)
        self.assertFalse(ok)
        self.assertEqual(consec, 0)
        self.assertEqual(lf_out.classification.page, "level_list_missing_template")
        self.assertEqual(calls, [])
        self.assertTrue(any(e[0] == "decision" and e[1].get("reason") == "nav_home_template_missing_write_denied" for e in events))

        # Explicit 返回 button taps ONCE, waits during transition, requires 2 increasing home frames
        seq = iter([
            _make_frame(2, ("返回", 60, 40)),
            _make_frame(3, ("返回", 60, 40)),  # still transitioning -> must NOT tap twice
            _make_home_frame(4),
            _make_home_frame(4),  # duplicate frame_id -> must NOT count as 2nd
            _make_home_frame(5),
        ])
        sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
        ok2, lf2, consec2 = sess.ensure_home(task="rank", max_steps=6)
        self.assertTrue(ok2)
        self.assertEqual(consec2, 2)
        self.assertEqual(lf2.frame_id, 5)
        self.assertEqual(calls, ["nav_back_text"])


class T02TriStateAndPendingOpsTests(unittest.TestCase):
    def _run_sim_with_delivery(self, status_to_inject: str) -> tuple[ItemOutcome, str, int, list[str]]:
        calls: list[str] = []

        def send(it):
            calls.append(it.detail)
            return status_to_inject if it.detail == "sim_start_main" else DELIVERY_SENT_OK

        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "audit.sqlite3", mode="live") as db:
            sess = _make_session(allowed_tasks=["sim"], ledger=db, write_cb=send)
            sess.go_to_levels = lambda **_kw: (True, _make_frame(1, ("模拟战", 820, 456)))  # type: ignore[method-assign]
            sess.ensure_home = lambda **_kw: (True, _make_home_frame(99), 2)  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("模拟战斗", 20, 10), ("排名", 20, 50), ("SIMULATE", 20, 80)),
                _make_frame(3, ("1", 920, 690), ("出击准备", 1120, 680)),
                _make_frame(4, ("关卡准备", 500, 60), ("出击", 1120, 670)),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            item = QueueItem("sim1", "sim", {"branches": ["main"], "main_limit": 1})
            out = ggx.LIVE_TASK_HANDLERS["sim"](sess, item)
            row = db.get(sess.scoped_op_id("sim", "main_stage_1"))
            assert row is not None
            return out, row.status, len(db.list_pending()), calls

    def test_sim_tri_state_unknown_and_not_sent(self) -> None:
        out_u, row_u, pend_u, calls_u = self._run_sim_with_delivery(DELIVERY_SENT_UNKNOWN)
        self.assertEqual(out_u.status, TaskStatus.UNKNOWN)
        self.assertEqual(row_u, "UNKNOWN")
        self.assertEqual(pend_u, 1)
        self.assertEqual(calls_u.count("sim_start_main"), 1)
        self.assertEqual(calls_u[-1], "sim_start_main")  # 0 subsequent calls
        self.assertFalse(evaluate_run_ok([out_u], "live"))

        out_n, row_n, pend_n, _calls_n = self._run_sim_with_delivery(DELIVERY_NOT_SENT)
        self.assertNotEqual(out_n.status, TaskStatus.UNKNOWN)
        self.assertEqual(row_n, "REJECTED")
        self.assertEqual(pend_n, 0)

    def test_date_confirm_sent_unknown_halts_queue(self) -> None:
        calls: list[str] = []

        def send(it):
            calls.append(it.detail)
            return DELIVERY_SENT_UNKNOWN if it.detail == "date_confirm" else DELIVERY_SENT_OK

        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "audit.sqlite3", mode="live") as db:
            sess = _make_session(allowed_tasks=["date"], ledger=db, write_cb=send)
            sess.ensure_home = lambda **_kw: (True, _make_home_frame(1), 2)  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("学园场景", 909, 412)),
                _make_frame(3, ("DATE AREA", 80, 100), ("今日剩余次数5/5", 540, 105), ("是否与所选学员进行约会", 600, 340), ("确定", 757, 545)),
                _make_frame(4, ("DATE AREA", 80, 100), ("今日剩余次数5/5", 540, 105), ("是否与所选学员进行约会", 600, 340), ("确定", 757, 545)),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            confirm_lf = _make_frame(5, ("DATE AREA", 80, 100), ("今日剩余次数5/5", 540, 105), ("是否与所选学员进行约会", 600, 340), ("确定", 757, 545))
            plan = validate_and_freeze(
                {
                    "schema": 1,
                    "mode": "live",
                    "device": {"serial": "FAKE"},
                    "authorization": {"confirmed": True, "account_confirmed": True, "allowed_tasks": ["date", "rank"], "allowed_capabilities": []},
                    "queue": [
                        {"item_id": "d1", "task": "date", "params": {"times": 1}},
                        {"item_id": "r2", "task": "rank", "params": {}},
                    ],
                }
            )
            run_sess = RunSession("r_t02_date", plan, cancel_token=sess.cancel_token)
            runner = QueueRunner({
                "date": lambda _s, it: ggx.LIVE_TASK_HANDLERS["date"](sess, it),
                "rank": lambda _s, it: ItemOutcome(it.item_id, it.task, TaskStatus.SUCCESS, "should_not_run", 1, 1),
            })
            with patch("standalone.games.ggx.live_executor._stabilize_date_campus", return_value=(confirm_lf, 0)):
                results = runner.run(run_sess)
            self.assertEqual(results[0].status, TaskStatus.UNKNOWN, results[0].reason)
            self.assertEqual(results[1].status, TaskStatus.NOT_RUN)
            self.assertFalse(evaluate_run_ok(results, "live"))
            self.assertEqual(calls.count("date_confirm"), 1)
            self.assertEqual(calls[-1], "date_confirm")
            self.assertEqual(len(db.list_pending()), 1)

    def test_event_story_challenge_and_claim_sent_unknown(self) -> None:
        home_with_event = _make_frame(
            1,
            ("RANK 64", 120, 40), ("总战力 500000", 260, 40),
            ("首页", 440, 670), ("社团", 550, 670), ("剧情", 660, 670), ("关卡", 770, 670),
            ("礼物", 1210, 180), ("任务", 1210, 260), ("好友", 1210, 340),
            ("进行中", 1160, 505),
        )
        # Story start SENT_UNKNOWN
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "audit.sqlite3", mode="live") as db:
            calls: list[str] = []
            sess = _make_session(
                allowed_tasks=["event"],
                ledger=db,
                write_cb=lambda it: (calls.append(it.detail) or (DELIVERY_SENT_UNKNOWN if it.detail == "event_story_start_normal" else DELIVERY_SENT_OK)),
            )
            hub_img = _pink_img()
            norm_img = np.zeros((720, 1280, 3), dtype=np.uint8)
            norm_img[515:580, 30:450] = (230, 130, 40)
            sess.ensure_home = lambda **_kw: (True, home_with_event, 2)  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("活动", 106, 20), ("兑换", 769, 19), ("任务", 468, 571), img=hub_img),
                _make_frame(3, ("剧情活动", 100, 40), ("修改难度", 1150, 550), ("开始关卡 1-1", 1120, 640), img=norm_img),
                _make_frame(4, ("关卡准备", 500, 60), ("出击", 1120, 670), img=norm_img),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            out = ggx.LIVE_TASK_HANDLERS["event"](sess, QueueItem("ev1", "event", {"do_story": True, "do_challenge": False, "claim_missions": False, "difficulty": "normal"}))
            self.assertEqual(out.status, TaskStatus.UNKNOWN, out.reason)
            self.assertEqual(len(db.list_pending()), 1)
            self.assertEqual(calls[-1], "event_story_start_normal")

        # Challenge start SENT_UNKNOWN
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "audit.sqlite3", mode="live") as db:
            calls = []
            sess = _make_session(
                allowed_tasks=["event"],
                ledger=db,
                write_cb=lambda it: (calls.append(it.detail) or (DELIVERY_SENT_UNKNOWN if it.detail == "event_ch_start_01" else DELIVERY_SENT_OK)),
            )
            sess.ensure_home = lambda **_kw: (True, home_with_event, 2)  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("活动", 106, 20), ("兑换", 769, 19), ("任务", 468, 571)),
                _make_frame(3, ("挑战任务", 100, 40), ("今日挑战次数 3/3", 200, 165), ("01", 553, 270)),
                _make_frame(4, ("关卡准备", 500, 60), ("出击", 1120, 670)),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            out = ggx.LIVE_TASK_HANDLERS["event"](sess, QueueItem("ev2", "event", {"do_story": False, "do_challenge": True, "claim_missions": False}))
            self.assertEqual(out.status, TaskStatus.UNKNOWN, out.reason)
            self.assertEqual(len(db.list_pending()), 1)
            self.assertEqual(calls[-1], "event_ch_start_01")

        # Missions claim SENT_UNKNOWN
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "audit.sqlite3", mode="live") as db:
            calls = []
            sess = _make_session(
                allowed_tasks=["event"],
                ledger=db,
                write_cb=lambda it: (calls.append(it.detail) or (DELIVERY_SENT_UNKNOWN if it.detail == "event_missions_batch_claim" else DELIVERY_SENT_OK)),
            )
            sess.ensure_home = lambda **_kw: (True, home_with_event, 2)  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("活动", 106, 20), ("兑换", 769, 19), ("任务", 468, 571)),
                _make_frame(3, ("任务", 100, 40), ("批量领取", 1130, 650)),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            out = ggx.LIVE_TASK_HANDLERS["event"](sess, QueueItem("ev3", "event", {"do_story": False, "do_challenge": False, "claim_missions": True}))
            self.assertEqual(out.status, TaskStatus.UNKNOWN, out.reason)
            self.assertEqual(len(db.list_pending()), 1)
            self.assertEqual(calls[-1], "event_missions_batch_claim")

    def test_cancel_ack_includes_db_pending_ops_and_ledger_errors_propagate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "audit.sqlite3"
            with LedgerStore(db_path, mode="live") as db:
                coord = CancelCoordinator()
                sess = _make_session(allowed_tasks=["rank"], ledger=db, coord=coord, write_cb=lambda _it: DELIVERY_SENT_OK)
                op_id = sess.scoped_op_id("rank", "batch_claim")
                self.assertEqual(sess.begin_op(op_id, "rank", "batch_claim", item_id="i1"), "CREATED")
                ack = coord.request_stop("mid_run_cancel")
                self.assertIn(op_id, ack.inflight_pending_ops)
                # Confirm ledger failure is NOT silently swallowed
                db.close()
                with self.assertRaises(LedgerError):
                    sess.reject_op(op_id, reason="closed_db")
                with self.assertRaises(LedgerError):
                    sess.unknown_op(op_id, reason="closed_db")
            with LedgerStore(db_path, mode="live") as reopened:
                self.assertEqual([r.operation_id for r in reopened.list_pending()], [op_id])


class T03BusinessReceiptTests(unittest.TestCase):
    def test_activity_claim_rejects_read_error_and_missing_button_anticases(self) -> None:
        for label, bad_post in (
            ("read_error", _make_frame(5, read_error="adb_timeout")),
            ("loading", _make_frame(5, ("LOADING", 640, 360))),
            ("missing_btn_only", _make_frame(5, ("课外活动", 120, 40))),
            ("bare_ok", _make_frame(5, ("OK", 640, 500))),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "a.sqlite3", mode="live") as db:
                sess = _make_session(allowed_tasks=["activity"], ledger=db, write_cb=lambda _it: DELIVERY_SENT_OK)
                sess.go_to_levels = lambda **_kw: (True, _make_frame(1, ("主线关卡", 800, 280), ("课外活动", 1089, 589)))  # type: ignore[method-assign]
                sess.ensure_home = lambda **_kw: (True, _make_home_frame(99), 2)  # type: ignore[method-assign]
                seq = iter([
                    _make_frame(2, ("课外活动", 100, 40), ("批量领取", 1100, 620)),
                    bad_post, bad_post, bad_post, bad_post,
                ])
                sess.capture_and_read = lambda **_kw: next(seq, bad_post)  # type: ignore[method-assign]
                out = ggx.LIVE_TASK_HANDLERS["activity"](sess, QueueItem("ac1", "activity", {}))
                self.assertEqual(out.status, TaskStatus.UNKNOWN)
                self.assertFalse(out.business_confirmed)
                self.assertFalse(out.details["queue_can_continue"])
                self.assertEqual(len(db.list_pending()), 1)

    def test_dig_normal_rejects_bare_ok_and_accepts_delayed_explicit_reward(self) -> None:
        # Bare OK must NOT confirm
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "d1.sqlite3", mode="live") as db:
            sess = _make_session(allowed_tasks=["dig"], ledger=db, write_cb=lambda _it: DELIVERY_SENT_OK)
            sess.ensure_home = lambda **_kw: (True, _make_home_frame(1), 2)  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("采掘", 200, 100), ("领取", 960, 520)),
                _make_frame(3, ("OK", 640, 520)),
                _make_frame(4, ("OK", 640, 520)),
                _make_frame(5, ("OK", 640, 520)),
                _make_frame(6, ("OK", 640, 520)),
                _make_frame(7, ("OK", 640, 520)),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            out = ggx.LIVE_TASK_HANDLERS["dig"](sess, QueueItem("dg1", "dig", {}))
            self.assertEqual(out.status, TaskStatus.UNKNOWN)
            self.assertEqual(len(db.list_pending()), 1)

        # Delayed explicit reward confirms exactly once with tri-field details
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "d2.sqlite3", mode="live") as db:
            sess = _make_session(allowed_tasks=["dig"], ledger=db, write_cb=lambda _it: DELIVERY_SENT_OK)
            sess.ensure_home = lambda **_kw: (True, _make_home_frame(1), 2)  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("采掘", 200, 100), ("领取", 960, 520)),
                _make_frame(3, ("LOADING", 640, 360)),
                _make_frame(4, ("获得了以下奖励", 640, 220), ("OK", 640, 620)),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            out = ggx.LIVE_TASK_HANDLERS["dig"](sess, QueueItem("dg2", "dig", {}))
            self.assertEqual(out.status, TaskStatus.SUCCESS)
            self.assertTrue(out.details["business_completed"])
            self.assertTrue(out.details["returned_home"])
            self.assertTrue(out.details["queue_can_continue"])
            self.assertEqual(len(db.list_pending()), 0)

    def test_exercise_and_sim_limited_require_quota_decrement(self) -> None:
        # Exercise win without quota decrement -> UNKNOWN
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "ex.sqlite3", mode="live") as db:
            sess = _make_session(allowed_tasks=["exercise"], ledger=db, write_cb=lambda _it: DELIVERY_SENT_OK)
            sess.go_to_levels = lambda **_kw: (True, _make_frame(1, ("主线关卡", 800, 280), ("战术演习", 1000, 463)))  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("今日还剩3次", 1120, 540), ("出击准备", 1120, 595)),
                _make_frame(3, ("关卡准备", 500, 60), ("出击", 1120, 670)),
                _make_frame(5, ("今日还剩3次", 1120, 540)),
                _make_frame(6, ("今日还剩3次", 1120, 540)),
                _make_frame(7, ("今日还剩3次", 1120, 540)),
                _make_frame(8, ("今日还剩3次", 1120, 540)),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            with patch("standalone.games.ggx.live_executor._play_battle_and_settle", return_value=("win", _make_frame(4, ("FINISH", 640, 200)))):
                out = ggx.LIVE_TASK_HANDLERS["exercise"](sess, QueueItem("ex1", "exercise", {}))
            self.assertEqual(out.status, TaskStatus.UNKNOWN)
            self.assertEqual(out.reason, "exercise_quota_unverified")
            self.assertEqual(len(db.list_pending()), 1)

        # Limited sim branch win without quota decrement -> UNKNOWN
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "sim.sqlite3", mode="live") as db:
            sess = _make_session(allowed_tasks=["sim"], ledger=db, write_cb=lambda _it: DELIVERY_SENT_OK)
            sess.go_to_levels = lambda **_kw: (True, _make_frame(1, ("模拟战", 820, 456)))  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("模拟战斗", 20, 10), ("排名", 20, 50), ("ATTRIBUTES", 20, 80)),
                _make_frame(3, ("1", 920, 690), ("2/2", 1120, 630), ("出击准备", 1120, 680)),
                _make_frame(4, ("关卡准备", 500, 60), ("出击", 1120, 670)),
                _make_frame(6, ("2/2", 1120, 630)),
                _make_frame(7, ("2/2", 1120, 630)),
                _make_frame(8, ("2/2", 1120, 630)),
                _make_frame(9, ("2/2", 1120, 630)),
            ])
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            with patch("standalone.games.ggx.live_executor._play_battle_and_settle", return_value=("win", _make_frame(5, ("VICTORY", 640, 200)))):
                out = ggx.LIVE_TASK_HANDLERS["sim"](sess, QueueItem("s1", "sim", {"branches": ["aggressive"]}))
            self.assertEqual(out.status, TaskStatus.UNKNOWN, out.reason)
            self.assertEqual(out.reason, "sim_quota_unverified")
            self.assertEqual(len(db.list_pending()), 1)

    def test_maze_temp_leave_requires_saved_post_frame(self) -> None:
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "mz.sqlite3", mode="live") as db:
            sess = _make_session(allowed_tasks=["maze"], ledger=db, write_cb=lambda _it: DELIVERY_SENT_OK)
            sess.go_to_levels = lambda **_kw: (True, _make_frame(1, ("主线关卡", 800, 280), ("迷宫", 1000, 463)))  # type: ignore[method-assign]
            sess.ensure_home = lambda **_kw: (True, _make_home_frame(99), 2)  # type: ignore[method-assign]
            pause_lf = _make_frame(5, ("中断探索", 640, 300))
            leave_cf = _make_frame(6, ("暂时离开", 640, 540))
            frames = [_make_frame(2, ("迷宫探索", 120, 60), ("开始探索", 1100, 600))] + [pause_lf] * 18 + [leave_cf] + [_make_frame(7 + i, ("未知页", 640, 300)) for i in range(4)]
            seq = iter(frames)
            sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            out = ggx.LIVE_TASK_HANDLERS["maze"](sess, QueueItem("mz1", "maze", {}))
            self.assertEqual(out.status, TaskStatus.UNKNOWN)
            self.assertEqual(len(db.list_pending()), 1)


class T06NonGameIsolationAndStalePreviewTests(unittest.TestCase):
    def test_non_game_and_unknown_foreground_zero_ocr_and_no_canary_leak(self) -> None:
        canary = "CANARY_SECRET_XYZ_9981"
        ocr_calls = {"n": 0}

        class _SpyOcr:
            intra_op_threads = 2

            def recognize(self, _img, *, frame_id=0, **_kw):
                ocr_calls["n"] += 1
                return VisionResult(
                    frame_id=frame_id,
                    status=VisionStatus.HIT,
                    matches=(TextMatch(f"密码 {canary}", Box(100, 100, 200, 30), 0.99),),
                )

        class _FgProbe:
            last_backend = "fake_ipc"

            def __init__(self, fg: str) -> None:
                self._fg = fg
                self._fid = 0

            def capture_frame(self, **_kw) -> CapturedFrame:
                self._fid += 1
                return CapturedFrame(
                    frame_id=self._fid,
                    monotonic_ms=1000,
                    width=1280,
                    height=720,
                    image_bgr=_pink_img(),
                    foreground_package=self._fg,
                    serial="FAKE",
                    raw_size_bytes=1280 * 720 * 4,
                )

        with tempfile.TemporaryDirectory() as td:
            log_store = BusinessLogStore(Path(td) / "logs")
            events: list[tuple[str, dict]] = []

            def sink(t: str, p: dict) -> None:
                events.append((t, p))
                log_store.append({"v": 1, "run_id": "t06", "type": t, **p})

            sess = _make_session(allowed_tasks=["rank"], write_cb=lambda _it: DELIVERY_SENT_OK)
            sess.event_sink = sink
            sess.ocr = _SpyOcr()  # type: ignore[assignment]

            # 1) Non-game & unknown foreground -> 0 OCR, no file saved, no image returned
            for fg in ("com.other.secretapp", ""):
                sess.probe = _FgProbe(fg)  # type: ignore[assignment]
                save_p = Path(td) / f"should_not_exist_{len(fg)}.png"
                lf = sess.capture_and_read(task_hint="rank", item_id="i1", save_path=save_p)
                self.assertEqual(lf.classification.page, "blocker:wrong_foreground")
                self.assertIsNone(lf.image_bgr)
                self.assertFalse(save_p.exists())
            self.assertEqual(ocr_calls["n"], 0)

            # 2) In-game login form -> OCR runs, canary masked from events & JSONL
            sess.probe = _FgProbe(DEFAULT_GAME_PACKAGE)  # type: ignore[assignment]
            sess._last_page_emitted = ""
            lf_login = sess.capture_and_read(task_hint="rank", item_id="i1")
            self.assertEqual(lf_login.classification.page, "blocker:login_or_title")
            self.assertNotIn(canary, str(events))
            log_files = list((Path(td) / "logs").rglob("*.jsonl"))
            for lf_path in log_files:
                self.assertNotIn(canary, lf_path.read_text(encoding="utf-8"))

    def test_monitor_stale_boundaries_stop_and_late_ocr_discard(self) -> None:
        clock = _FakeClock(10_000)
        ocr_calls = {"n": 0}
        ocr_started = threading.Event()
        release_ocr = threading.Event()

        class _SingleFrameProbe:
            last_backend = "fake_ipc"

            def __init__(self) -> None:
                self.fid = 0
                self.sent = False

            def capture_frame(self, *, read_foreground: bool = False, **_kw) -> CapturedFrame:
                if not self.sent:
                    self.sent = True
                    self.fid = 1
                    return CapturedFrame(1, clock(), 1280, 720, _pink_img(), DEFAULT_GAME_PACKAGE if read_foreground else "", "DEV-A", 1280 * 720 * 4)
                raise TimeoutError("simulated_freeze")

            def close(self) -> None:
                pass

        mon = DeviceMonitorService(probe_factory=lambda _b: _SingleFrameProbe(), max_fps=30, resource_dir=Path("."), clock_ms=clock)
        try:
            # Force clean game state at t=10_000ms (no racing background loop needed for deterministic clock boundary tests)
            with mon._lock:
                mon._active = True
                mon._paused = False
                mon._generation = 1
                mon._foreground_pkg = DEFAULT_GAME_PACKAGE
                mon._foreground_state = "game"
                mon._last_frame_mono_ms = 10_000
                mon._last_heartbeat_mono_ms = 10_000
                mon._last_frame_id = 1
                mon._last_snapshot_frame = CapturedFrame(1, 10_000, 1280, 720, _pink_img(), DEFAULT_GAME_PACKAGE, "DEV-A", 1280 * 720 * 4)
                mon._last_boxes = [{"label": "ok", "box": [1, 2, 3, 4], "score": 0.9}]
                mon._last_boxes_frame_id = 1
                mon._last_parse = {"ok": True, "frame_id": 1, "page": "home"}

            # 2,999 ms -> none
            clock.now = 12_999
            s_2999 = mon.snapshot(include_image=False)
            self.assertEqual(s_2999["stale_level"], "none")
            self.assertIsNotNone(s_2999["last_parse"])

            # 3,000 ms -> cover, parse refused with 0 OCR calls
            clock.now = 13_000
            s_3000 = mon.snapshot(include_image=False)
            self.assertEqual(s_3000["stale_level"], "cover")
            self.assertEqual(s_3000["boxes"], [])
            self.assertIsNone(s_3000["last_parse"])
            with patch("standalone.adapters.vision.ocr.OcrEngine") as mock_ocr:
                p_res = mon.parse_current_frame()
                self.assertFalse(p_res["ok"])
                self.assertEqual(mock_ocr.call_count, 0)

            # 9,999 ms -> still cover
            clock.now = 19_999
            self.assertEqual(mon.snapshot(include_image=False)["stale_level"], "cover")

            # 10,000 ms -> clear wipes all caches
            clock.now = 20_000
            s_10000 = mon.snapshot(include_image=False)
            self.assertEqual(s_10000["stale_level"], "clear")
            self.assertEqual(s_10000["boxes"], [])
            self.assertIsNone(s_10000["last_parse"])
            self.assertIsNone(mon._last_snapshot_frame)
            self.assertEqual(mon._last_boxes, [])
            self.assertEqual(mon._last_parse, {})

            # Late OCR result after stop must NOT restore old boxes or last_parse
            with mon._lock:
                mon._active = True
                mon._paused = False
                mon._foreground_pkg = DEFAULT_GAME_PACKAGE
                mon._foreground_state = "game"
                mon._last_frame_mono_ms = 20_000
                mon._last_heartbeat_mono_ms = 20_000
                mon._last_frame_id = 2
                mon._last_snapshot_frame = CapturedFrame(2, 20_000, 1280, 720, _pink_img(), DEFAULT_GAME_PACKAGE, "DEV-A", 1280 * 720 * 4)
                mon._probe = object()  # type: ignore[assignment]

            def slow_ocr(*_a, **_kw):
                ocr_calls["n"] += 1
                ocr_started.set()
                release_ocr.wait(timeout=2.0)
                return VisionResult(frame_id=2, status=VisionStatus.HIT, matches=(TextMatch("总战力", Box(10, 10, 50, 20), 0.99),))

            with patch("standalone.adapters.vision.ocr.OcrEngine") as mock_ocr:
                mock_ocr.return_value.intra_op_threads = 2
                mock_ocr.return_value.recognize.side_effect = slow_ocr
                out_holder: list[dict] = []
                t = threading.Thread(target=lambda: out_holder.append(mon.parse_current_frame()))
                t.start()
                self.assertTrue(ocr_started.wait(timeout=2.0))
                mon.stop()
                release_ocr.set()
                t.join(timeout=2.0)
            self.assertFalse(out_holder[0]["ok"], out_holder)
            self.assertEqual(mon._last_boxes, [])
            self.assertEqual(mon._last_parse, {})
        finally:
            mon.close()


if __name__ == "__main__":
    unittest.main()
