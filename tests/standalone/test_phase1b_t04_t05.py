"""Phase 1B regression tests covering T04 (account/region/op isolation) and T05 (mutex/CAS/history)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.device_lock import UserWriterLock
from standalone.adapters.ledger import (
    LedgerConflictError,
    LedgerError,
    LedgerStore,
    PendingOperationError,
)
from standalone.adapters.vision.types import Box, TextMatch
from standalone.contracts import PlanValidationError, QueueItem, TaskStatus
from standalone.engine.cancel import CancelCoordinator
from standalone.engine.dispatch import DELIVERY_SENT_OK, WriteGate
from standalone.engine.reconcile import ReconciliationService
from standalone.games.ggx import live_executor as ggx
from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE, FrameObservation, classify_frame
from standalone.games.ggx.shared.task_base import default_period_key
from standalone.plan import validate_and_freeze
from standalone.studio.bridge import StudioBridge


class _FakeLock:
    is_held = True


def _pink_img(w: int = 1280, h: int = 720) -> np.ndarray:
    return np.full((h, w, 3), (125, 40, 230), dtype=np.uint8)


def _make_frame(fid: int, *labels: tuple[str, int, int], serial: str = "DEV-A") -> ggx.LiveFrame:
    texts = tuple(TextMatch(t, Box(x - 20, y - 10, 40, 20), 0.99) for t, x, y in labels)
    obs = FrameObservation(
        frame_id=fid,
        device_serial=serial,
        foreground_package=DEFAULT_GAME_PACKAGE,
        texts=texts,
        nav_home_match=None,
        nav_home_template_available=True,
        source="synthetic",
    )
    cls = classify_frame(obs, expected_package=DEFAULT_GAME_PACKAGE)
    return ggx.LiveFrame(
        frame_id=fid,
        image_bgr=_pink_img(),
        serial=serial,
        foreground_package=DEFAULT_GAME_PACKAGE,
        texts=texts,
        nav_home_match=None,
        nav_home_template_available=True,
        classification=cls,
        obs=obs,
        backend="fake",
    )


def _make_home_frame(fid: int, serial: str = "DEV-A") -> ggx.LiveFrame:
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
        ("进行中", 1160, 505),
        serial=serial,
    )


def _make_session(
    *,
    serial: str = "DEV-A",
    anon_account_id: str = "acct_alpha",
    region: str = "server_1",
    region_verified: bool = True,
    period_key: str = "2026-12-26",
    run_id: str = "run_1",
    allowed_tasks: list[str] | None = None,
    ledger: LedgerStore | None = None,
    write_cb=None,
) -> ggx.LiveRuntimeSession:
    tasks = ["rank", "maze", "event", "sim"] if allowed_tasks is None else allowed_tasks
    coord = CancelCoordinator()
    cb = (lambda _it: DELIVERY_SENT_OK) if write_cb is None else write_cb
    with patch.object(ggx.LiveRuntimeSession, "_resolve_adb", return_value=Path("FAKE")):
        sess = ggx.LiveRuntimeSession(
            mode="live",
            serial=serial,
            anon_account_id=anon_account_id,
            region=region,
            region_verified=region_verified,
            period_key=period_key,
            run_id=run_id,
            allowed_tasks=tasks,
            cancel_token=coord.token,
            cancel_coord=coord,
        )
    perms = {ggx.PILOT_RETURN_HOME_PERMISSION, ggx.NAV_PERM, ggx.LAUNCH_APP_PERMISSION}
    perms.update(f"live.{t}" for t in tasks)
    sess.gate = WriteGate(
        lock=_FakeLock(),  # type: ignore[arg-type]
        bound_serial=serial,
        expected_package=DEFAULT_GAME_PACKAGE,
        generation=sess.generation,
        cancel_token=coord.token,
        granted_permissions=frozenset(perms),
        write_cb=cb,
        clock_ms=sess._clock_ms,
    )
    sess.ledger = ledger
    sess.sleep_cancellable = lambda _s: not sess.cancel_token.is_cancelled  # type: ignore[method-assign]
    return sess


class T04AccountRegionAndOpIsolationTests(unittest.TestCase):
    def test_same_account_switch_device_dedups_and_switch_account_or_region_isolates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "audit.sqlite3"
            with LedgerStore(db_path, mode="live") as db:
                s1 = _make_session(serial="DEV-A", anon_account_id="acct_alpha", region="server_1", ledger=db)
                op_a1 = s1.scoped_op_id("rank", "batch_claim")
                self.assertEqual(s1.begin_op(op_a1, "rank", "batch_claim", item_id="i1"), "CREATED")
                s1.confirm_op(op_a1, actual_cost=0, post_evidence="reward_ok")

                # Same account + same region on a DIFFERENT device -> ALREADY_CONFIRMED
                s_dev2 = _make_session(serial="DEV-B", anon_account_id="acct_alpha", region="server_1", ledger=db)
                self.assertEqual(s_dev2.begin_op(s_dev2.scoped_op_id("rank", "batch_claim"), "rank", "batch_claim", item_id="i1"), "ALREADY_CONFIRMED")

                # Same device + DIFFERENT account -> isolated op_id, CREATED
                s_acct2 = _make_session(serial="DEV-A", anon_account_id="acct_beta", region="server_1", ledger=db)
                op_b = s_acct2.scoped_op_id("rank", "batch_claim")
                self.assertNotEqual(op_a1, op_b)
                self.assertEqual(s_acct2.begin_op(op_b, "rank", "batch_claim", item_id="i1"), "CREATED")

                # Same account + DIFFERENT region -> isolated op_id, CREATED
                s_reg2 = _make_session(serial="DEV-A", anon_account_id="acct_alpha", region="server_2", ledger=db)
                op_r2 = s_reg2.scoped_op_id("rank", "batch_claim")
                self.assertNotEqual(op_a1, op_r2)
                self.assertEqual(s_reg2.begin_op(op_r2, "rank", "batch_claim", item_id="i1"), "CREATED")

            # Restart (reopen DB) keeps confirmed op intact
            with LedgerStore(db_path, mode="live") as reopened:
                s_re = _make_session(serial="DEV-A", anon_account_id="acct_alpha", region="server_1", ledger=reopened)
                self.assertEqual(s_re.begin_op(op_a1, "rank", "batch_claim", item_id="i1"), "ALREADY_CONFIRMED")

    def test_identity_invalidation_blocks_business_writes_with_zero_driver_calls(self) -> None:
        calls: list[str] = []
        sess = _make_session(write_cb=lambda it: (calls.append(it.detail) or DELIVERY_SENT_OK))
        # Valid initially -> business allowed
        ok1, _ = sess.tap(_make_frame(1), 500, 500, detail="biz_ok", permission_key="live.rank")
        self.assertTrue(ok1)
        self.assertEqual(len(calls), 1)

        # Relogin invalidates business permission
        sess.on_relogin()
        ok2, r2 = sess.tap(_make_frame(2), 500, 500, detail="biz_after_relogin", permission_key="live.rank")
        sw2 = sess.swipe(300, 500, 300, 200, lf=_make_frame(3), detail="biz_swipe_after_relogin", permission_key="live.rank")
        self.assertFalse(ok2)
        self.assertIn("identity_denied", r2)
        self.assertFalse(sw2)
        self.assertEqual(len(calls), 1)

        # Reconfirm restores access, then region_change & unverified region block again
        self.assertTrue(sess.reconfirm_identity())
        sess.on_region_change("server_2")
        ok3, r3 = sess.tap(_make_frame(4), 500, 500, detail="biz_after_region", permission_key="live.rank")
        self.assertFalse(ok3)
        self.assertIn("identity_denied", r3)
        self.assertEqual(len(calls), 1)

        # Unknown anonymous account blocks business writes
        s_unk = _make_session(anon_account_id="unknown", write_cb=lambda it: (calls.append(it.detail) or DELIVERY_SENT_OK))
        ok4, r4 = s_unk.tap(_make_frame(5), 500, 500, detail="biz_unknown_acct", permission_key="live.rank")
        self.assertFalse(ok4)
        self.assertEqual(r4, "identity_denied:unknown_anon_account")
        self.assertEqual(len(calls), 1)

    def test_period_key_rollover_utc8(self) -> None:
        tz8 = timezone(timedelta(hours=8))
        before = datetime(2026, 12, 26, 23, 59, 59, tzinfo=tz8)
        after = datetime(2026, 12, 27, 0, 0, 0, tzinfo=tz8)
        self.assertEqual(default_period_key(before), "2026-12-26")
        self.assertEqual(default_period_key(after), "2026-12-27")
        # Explicit reset_hour_utc8=4 shifts rollover to 04:00 UTC+8
        at_03 = datetime(2026, 12, 27, 3, 30, 0, tzinfo=tz8)
        at_04 = datetime(2026, 12, 27, 4, 0, 0, tzinfo=tz8)
        self.assertEqual(default_period_key(at_03, reset_hour_utc8=4), "2026-12-26")
        self.assertEqual(default_period_key(at_04, reset_hour_utc8=4), "2026-12-27")

    def test_maze_ignores_frame_id_and_event_claim_ignores_run_id(self) -> None:
        with tempfile.TemporaryDirectory() as td, LedgerStore(Path(td) / "audit.sqlite3", mode="live") as db:
            calls: list[str] = []
            send = lambda it: (calls.append(it.detail) or DELIVERY_SENT_OK)

            # Pre-confirm maze:area_default_r1
            s_seed = _make_session(ledger=db, write_cb=send)
            maze_op = s_seed.scoped_op_id("maze", "area_default_r1")
            self.assertEqual(s_seed.begin_op(maze_op, "maze", "area_default_r1", item_id="mz0"), "CREATED")
            s_seed.confirm_op(maze_op, actual_cost=0, post_evidence="cleared")

            # Entering with frame 9 OR frame 10 -> 0 maze_start_explore calls
            for fid in (9, 10):
                s = _make_session(ledger=db, write_cb=send)
                s.go_to_levels = lambda **_kw: (True, _make_frame(1, ("主线关卡", 800, 280), ("迷宫", 1000, 463)))  # type: ignore[method-assign]
                s.ensure_home = lambda **_kw: (True, _make_home_frame(99), 2)  # type: ignore[method-assign]
                s.capture_and_read = lambda _fid=fid, **_kw: _make_frame(_fid, ("迷宫探索", 120, 60), ("开始探索", 1100, 600))  # type: ignore[method-assign]
                out = ggx.LIVE_TASK_HANDLERS["maze"](s, QueueItem("mz1", "maze", {}))
                self.assertEqual(out.status, TaskStatus.SKIPPED)
                self.assertEqual(out.reason, "maze_already_confirmed")
            self.assertNotIn("maze_start_explore", calls)

            # New explicit round_index=2 -> distinct op_id, proceeds!
            s_r2 = _make_session(ledger=db, write_cb=send)
            st2, op2 = s_r2.begin_business_op("maze", "area_default_r2", item_id="mz2", pre_evidence="new_round")
            self.assertEqual(st2, "CREATED")
            self.assertNotEqual(op2, maze_op)
            s_r2.reject_op(op2, reason="team_not_loaded")

            # Confirmed-not-sent rejection allows linked retry (:retry1)
            st_retry, op_retry = s_r2.begin_business_op("maze", "area_default_r2", item_id="mz2", pre_evidence="retry_after_fix")
            self.assertEqual(st_retry, "CREATED")
            self.assertTrue(op_retry.endswith(":retry1"))
            self.assertIn(f"linked_retry_of={op2}", db.get(op_retry).pre_evidence)  # type: ignore[union-attr]

            # Event missions_batch_claim deduplicates across DIFFERENT run_ids
            ev_op = s_seed.scoped_op_id("event", "missions_batch_claim")
            self.assertEqual(s_seed.begin_op(ev_op, "event", "missions_claim", item_id="ev0"), "CREATED")
            s_seed.confirm_op(ev_op, actual_cost=0, post_evidence="claimed")

            calls.clear()
            s_ev2 = _make_session(run_id="run_999_new", ledger=db, write_cb=send)
            s_ev2.ensure_home = lambda **_kw: (True, _make_home_frame(1), 2)  # type: ignore[method-assign]
            seq = iter([
                _make_frame(2, ("活动", 106, 20), ("兑换", 769, 19), ("任务", 468, 571)),
                _make_frame(3, ("任务", 100, 40), ("批量领取", 1130, 650)),
            ])
            s_ev2.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
            ggx.LIVE_TASK_HANDLERS["event"](
                s_ev2,
                QueueItem("ev1", "event", {"do_story": False, "do_challenge": False, "claim_missions": True}),
            )
            self.assertNotIn("event_missions_batch_claim", calls)

    def test_plan_accepts_anon_account_and_region_and_bridge_returns_summary(self) -> None:
        raw = {
            "schema": 1,
            "mode": "live",
            "device": {"serial": "DEV-A"},
            "authorization": {
                "confirmed": True,
                "account_confirmed": True,
                "allowed_tasks": ["rank"],
                "allowed_capabilities": [],
                "anon_account_id": "acct_01",
                "region": "server_jp",
            },
            "queue": [{"item_id": "r1", "task": "rank", "params": {}}],
        }
        frozen = validate_and_freeze(raw)
        assert frozen.authorization is not None
        self.assertEqual(frozen.authorization.anon_account_id, "acct_01")
        self.assertEqual(frozen.authorization.region, "server_jp")

        bad = {**raw, "authorization": {**raw["authorization"], "anon_account_id": "alice@example.com"}}
        with self.assertRaises(PlanValidationError):
            validate_and_freeze(bad)

        with tempfile.TemporaryDirectory() as td:
            br = StudioBridge(data_dir=Path(td), ledger_path=Path(td) / "l.sqlite3", lock_path=Path(td) / "w.lock")
            try:
                val = br.validate_plan(raw)
                self.assertTrue(val["ok"])
                self.assertEqual(val["confirmation_summary"]["anon_account_id"], "acct_01")
                self.assertEqual(val["confirmation_summary"]["region"], "server_jp")
                self.assertEqual(val["confirmation_summary"]["device_serial"], "DEV-A")
            finally:
                br.shutdown()


class T05CrossProcessMutexAndHistoryTests(unittest.TestCase):
    def test_cross_process_lock_blocks_resolve_allows_readonly_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            isolated_local = Path(td) / "localappdata"
            db_dir = isolated_local / "muv-standalone"
            db_dir.mkdir(parents=True, exist_ok=True)
            db_path = db_dir / "ledger-live.sqlite3"
            lock_path = db_dir / "writer.lock"

            with LedgerStore(db_path, mode="live") as db:
                db.begin_pending(
                    operation_id="op-t05-lock",
                    run_id="r1",
                    item_id="i1",
                    anon_account_id="acct_1",
                    region="s1",
                    serial="DEV-A",
                    task_kind="rank",
                    target="batch_claim",
                    period_key="2026-12-26",
                )
                db.mark_unknown("op-t05-lock", reason="timeout_unknown", post_evidence="no_popup")

            env = dict(os.environ)
            env["LOCALAPPDATA"] = str(isolated_local)
            env["PYTHONPATH"] = str(SRC)

            # Process A holds the default cross-process writer lock
            proc_lock = UserWriterLock(lock_path)
            proc_lock.acquire(session_id="proc_a", generation=1, serial="DEV-A", adb_path="adb.exe")
            try:
                # Process B: read-only pending list MUST succeed
                p_list = subprocess.run(
                    [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(SRC)!r}); from standalone.cli import main; raise SystemExit(main(['pending', 'list', '--db', {str(db_path)!r}, '--json']))"],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(p_list.returncode, 0, p_list.stderr)
                list_data = json.loads(p_list.stdout)
                self.assertEqual(list_data["count"], 1)

                # Process B: pending resolve MUST be refused while lock held
                p_res = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            f"import sys; sys.path.insert(0, {str(SRC)!r}); "
                            "from standalone.cli import main; "
                            f"raise SystemExit(main(['pending', 'resolve', '--id', 'op-t05-lock', '--status', 'CONFIRMED', '--reason', 'checked_in_game_mail', '--evidence', 'mail_log_20261226', '--db', {str(db_path)!r}, '--json']))"
                        ),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertNotEqual(p_res.returncode, 0)
                res_data = json.loads(p_res.stdout)
                self.assertFalse(res_data["ok"])

                with LedgerStore(db_path, mode="live", read_only=True) as ro:
                    rec = ro.get("op-t05-lock")
                    assert rec is not None
                    self.assertEqual(rec.status, "UNKNOWN")
                    self.assertEqual(rec.version, 2)
                    self.assertEqual(rec.reason, "timeout_unknown")
                    self.assertEqual(rec.post_evidence, "no_popup")
            finally:
                proc_lock.release()

    def test_stale_version_cas_machine_evidence_preserved_and_history_append_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "audit.sqlite3"
            lock_path = Path(td) / "writer.lock"
            with LedgerStore(db_path, mode="live") as db:
                db.begin_pending(
                    operation_id="op-t05-cas",
                    run_id="r1",
                    item_id="i1",
                    anon_account_id="acct_1",
                    region="s1",
                    serial="DEV-A",
                    task_kind="rank",
                    target="batch_claim",
                    period_key="2026-12-26",
                )
                db.mark_unknown("op-t05-cas", reason="machine_timeout", post_evidence="frame_42_blank")
                svc = ReconciliationService(db, lock_path=lock_path)

                # First operator resolves v2 -> v3 succeeds
                out1 = svc.resolve_manual(
                    "op-t05-cas",
                    disposition="CONFIRMED",
                    reason="verified_in_rewards_history",
                    evidence="reward_hist_row_99",
                    operator="alice",
                    expected_version=2,
                )
                self.assertFalse(out1["auto_resume"])
                rec = db.get("op-t05-cas")
                assert rec is not None
                self.assertEqual(rec.status, "CONFIRMED")
                self.assertEqual(rec.version, 3)
                # Original machine evidence & reason preserved untouched
                self.assertEqual(rec.reason, "machine_timeout")
                self.assertEqual(rec.post_evidence, "frame_42_blank")
                # Manual audit fields stored separately
                self.assertEqual(rec.manual_reason, "verified_in_rewards_history")
                self.assertEqual(rec.manual_evidence_ref, "reward_hist_row_99")
                self.assertEqual(rec.manual_operator, "alice")
                self.assertIsNotNone(rec.manual_resolved_at)

                # Second operator submitting stale v2 MUST be rejected
                with self.assertRaises(LedgerConflictError):
                    svc.resolve_manual(
                        "op-t05-cas",
                        disposition="REJECTED",
                        reason="thought_it_failed",
                        evidence="old_view_ref",
                        operator="bob",
                        expected_version=2,
                    )

                # Late machine callbacks MUST fail without overwriting terminal state
                with self.assertRaises(LedgerError):
                    db.confirm("op-t05-cas", actual_cost=0, post_evidence="late_machine")
                with self.assertRaises(LedgerError):
                    db.reject("op-t05-cas", reason="late_reject")
                with self.assertRaises(LedgerError):
                    db.mark_unknown("op-t05-cas", reason="late_unknown")

                # Append-only history records full chain
                hist = db.list_history("op-t05-cas")
                self.assertEqual(
                    [(h["from_status"], h["to_status"], h["source"]) for h in hist],
                    [
                        ("", "PENDING", "machine"),
                        ("PENDING", "UNKNOWN", "machine"),
                        ("UNKNOWN", "CONFIRMED", "manual"),
                    ],
                )

    def test_legacy_db_migration_preserves_rows_and_upgrades_safely(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.sqlite3"
            lock_path = Path(td) / "writer.lock"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE operations (
                    operation_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    anon_account_id TEXT NOT NULL,
                    region TEXT NOT NULL,
                    serial TEXT NOT NULL,
                    task_kind TEXT NOT NULL,
                    target TEXT NOT NULL,
                    period_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    expected_cost INTEGER NOT NULL DEFAULT 0,
                    actual_cost INTEGER NOT NULL DEFAULT 0,
                    ops_count INTEGER NOT NULL DEFAULT 0,
                    items_count INTEGER NOT NULL DEFAULT 0,
                    pre_evidence TEXT NOT NULL DEFAULT '',
                    post_evidence TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    resolved_by TEXT NOT NULL DEFAULT '',
                    resolved_at REAL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO operations VALUES (
                    'legacy-op-1', 'r_old', 'i1', 'live', 'acct_old', 's1', 'DEV-A',
                    'rank', 'batch_claim', '2026-12-20', 'UNKNOWN', 0, 0, 0, 0,
                    'pre_old', 'post_old', 'reason_old', 1.0, 2.0, '', NULL
                )
                """
            )
            conn.commit()
            conn.close()

            with LedgerStore(db_path, mode="live") as db:
                rows = db.list_all()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].operation_id, "legacy-op-1")
                self.assertEqual(rows[0].version, 1)
                out = ReconciliationService(db, lock_path=lock_path).resolve_manual(
                    "legacy-op-1",
                    disposition="REJECTED",
                    reason="verified_unclaimed_in_old_log",
                    evidence="old_log_line_12",
                    operator="maintainer",
                    expected_version=1,
                )
                self.assertEqual(out["record"]["reason"], "reason_old")
                self.assertEqual(out["record"]["post_evidence"], "post_old")
                self.assertEqual(out["record"]["manual_reason"], "verified_unclaimed_in_old_log")
                self.assertEqual(len(db.list_history("legacy-op-1")), 1)


if __name__ == "__main__":
    unittest.main()
