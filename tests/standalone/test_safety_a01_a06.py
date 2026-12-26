"""Comprehensive safety regression tests for A01-A06 and X01-X12."""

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

from standalone import cli
from standalone.adapters.adb import BoundDevice
from standalone.adapters.device_lock import UserWriterLock
from standalone.adapters.ledger import LedgerError, LedgerStore, validate_manual_disposition
from standalone.adapters.live_driver import make_adb_tap_status_callback, make_fast_tap_status_callback
from standalone.contracts import TaskStatus
from standalone.engine.dispatch import (
    DELIVERY_NOT_SENT,
    DELIVERY_SENT_OK,
    DELIVERY_SENT_UNKNOWN,
    LAUNCH_APP_PERMISSION,
    PILOT_RETURN_HOME_PERMISSION,
    WriteGate,
    WriteIntent,
)
from standalone.engine.reconcile import ReconciliationService
from standalone.engine.runner import QueueRunner, evaluate_run_ok
from standalone.engine.runtime import RuntimeExecutor
from standalone.engine.session import ItemOutcome, RunSession
from standalone.engine.steps import CancelToken
from standalone.games.ggx.live_executor import LiveRuntimeSession, is_safe_close_detail
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.tasks.rank import run_rank
from standalone.plan import validate_and_freeze
from standalone.studio.bridge import StudioBridge


class SafetyA01ToA06Tests(unittest.TestCase):
    def test_a01_cli_rejects_scenario_on_live_plan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "live.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "mode": "live",
                        "device": {"serial": "127.0.0.1:16384"},
                        "authorization": {
                            "confirmed": True,
                            "account_confirmed": True,
                            "allowed_tasks": ["rank"],
                            "allowed_capabilities": [],
                        },
                        "queue": [{"item_id": "i1", "task": "rank", "params": {}}],
                    }
                ),
                encoding="utf-8",
            )
            rc = cli.main(["run", "--plan", str(plan_path), "--scenario", "rank/K1_normal.json", "--json"])
            self.assertEqual(rc, cli.EXIT_USAGE_ERROR)

    def test_a02_write_gate_single_frame_consume_revoke_and_launch_app(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock = UserWriterLock(Path(td) / "writer.lock")
            lock.acquire(session_id="s1", generation=1, serial="DEV-A", adb_path="adb.exe")
            tok = CancelToken()
            calls: list[WriteIntent] = []
            try:
                gate = WriteGate(
                    lock=lock,
                    bound_serial="DEV-A",
                    expected_package="com.erolabs.kms.muvluvgg",
                    generation=1,
                    cancel_token=tok,
                    granted_permissions=frozenset({PILOT_RETURN_HOME_PERMISSION, LAUNCH_APP_PERMISSION}),
                    write_cb=lambda it: (calls.append(it) or DELIVERY_SENT_OK),
                )
                tap_i = WriteIntent("tap", 100, 100, "t1", PILOT_RETURN_HOME_PERMISSION, 10, 1, "DEV-A")
                r1 = gate.submit(tap_i, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=10, frame_valid=True)
                self.assertTrue(r1.executed)
                self.assertEqual(r1.delivery_status, DELIVERY_SENT_OK)
                # Same frame MUST be rejected
                r2 = gate.submit(tap_i, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=10, frame_valid=True)
                self.assertFalse(r2.executed)
                self.assertEqual(r2.reason, "frame_already_consumed")

                # launch_app allowed with launcher permission even when not in foreground
                launch_i = WriteIntent("launch_app", 0, 0, "launch", LAUNCH_APP_PERMISSION, 0, 1, "DEV-A", package_name="com.erolabs.kms.muvluvgg", require_fresh_frame=False)
                rl = gate.submit(launch_i, current_serial="DEV-A", current_foreground="com.android.launcher", current_frame_id=0, frame_valid=True)
                self.assertTrue(rl.executed)

                # Explicit revoke blocks even if CancelToken not yet polled
                gate.revoke()
                tap_i2 = WriteIntent("tap", 100, 100, "t2", PILOT_RETURN_HOME_PERMISSION, 11, 1, "DEV-A")
                rr = gate.submit(tap_i2, current_serial="DEV-A", current_foreground="com.erolabs.kms.muvluvgg", current_frame_id=11, frame_valid=True)
                self.assertFalse(rr.executed)
                self.assertEqual(rr.reason, "write_gate_revoked")
                self.assertEqual(len(calls), 2)
            finally:
                lock.release()

    def test_a02_safe_close_detail_no_substring_bypass(self) -> None:
        self.assertFalse(is_safe_close_detail("buy_close_offer_confirm"))
        self.assertFalse(is_safe_close_detail("dismiss_paid_buy"))
        self.assertTrue(is_safe_close_detail("flash_sale_close_verified"))

    def test_a03_delivery_tristate_adb_timeout_and_no_double_tap_on_unknown(self) -> None:
        bound = BoundDevice(Path("adb.exe"), "DEV-A", "device", "MuMu", "sess1")
        with patch("standalone.adapters.live_driver.subprocess.run", side_effect=subprocess.TimeoutExpired("adb", 5)):
            cb = make_adb_tap_status_callback(bound)
            st = cb(WriteIntent("tap", 10, 20, "d", PILOT_RETURN_HOME_PERMISSION, 1, 1, "DEV-A"))
            self.assertEqual(st, DELIVERY_SENT_UNKNOWN)

        class _UnknownIpc:
            def tap_status(self, _x: int, _y: int) -> str:
                return DELIVERY_SENT_UNKNOWN

        adb_called = {"n": 0}
        with patch("standalone.adapters.live_driver.subprocess.run") as mock_run:
            fast_cb = make_fast_tap_status_callback(bound, mumu_ipc=_UnknownIpc())  # type: ignore[arg-type]
            st2 = fast_cb(WriteIntent("tap", 10, 20, "d", PILOT_RETURN_HOME_PERMISSION, 2, 1, "DEV-A"))
            self.assertEqual(st2, DELIVERY_SENT_UNKNOWN)
            adb_called["n"] = mock_run.call_count
        self.assertEqual(adb_called["n"], 0)

    def test_a04_ledger_cas_terminal_immutable_and_placeholder_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "live.sqlite3"
            with LedgerStore(db, mode="live") as store:
                st, rec = store.begin_pending(
                    operation_id="op-cas-1",
                    run_id="r1",
                    item_id="i1",
                    anon_account_id="acct_1",
                    region="s1",
                    serial="DEV-A",
                    task_kind="rank",
                    target="batch_claim",
                    period_key="2026-12-25",
                )
                self.assertEqual(st, "CREATED")
                self.assertEqual(rec.version, 1)
                done = store.confirm("op-cas-1", actual_cost=0, expected_version=1)
                self.assertEqual(done.status, "CONFIRMED")
                self.assertEqual(done.version, 2)
                # Late reject/unknown MUST fail without overwriting CONFIRMED terminal state
                with self.assertRaises(LedgerError):
                    store.reject("op-cas-1", reason="late_timeout")
                with self.assertRaises(LedgerError):
                    store.mark_unknown("op-cas-1", reason="late_unknown")
                self.assertEqual(store.get("op-cas-1").status, "CONFIRMED")  # type: ignore[union-attr]

                # Placeholders rejected by shared validator and bridge
                for bad_r, bad_e in [
                    ("manual_studio_review", "screenshot_001.png"),
                    ("checked_ok_now", "operator_verified"),
                    ("ok", "frame_123_verified"),
                ]:
                    with self.assertRaises(ValueError):
                        validate_manual_disposition(bad_r, bad_e)

                bridge = StudioBridge(data_dir=Path(td) / "studio", ledger_path=db)
                try:
                    res = bridge.resolve_pending("op-cas-1", "REJECTED", "manual_studio_review", "operator_verified")
                    self.assertFalse(res["ok"])
                finally:
                    bridge.shutdown()

    def test_a05_runner_halts_on_cleanup_false_even_if_skipped_or_success(self) -> None:
        plan = validate_and_freeze(
            {
                "schema": 1,
                "mode": "replay",
                "case": "halt_check",
                "recovery": {"mode": "wait", "max_retries": 0, "timeout_s": 30},
                "queue": [
                    {"item_id": "i1", "task": "event", "params": {}},
                    {"item_id": "i2", "task": "daily", "params": {}},
                ],
            }
        )
        i2_called = {"n": 0}

        def h1(_s, it):
            return ItemOutcome(it.item_id, it.task, TaskStatus.SKIPPED, "event_hub_missing", 1, 10, cleanup_ok=False)

        def h2(_s, it):
            i2_called["n"] += 1
            return ItemOutcome(it.item_id, it.task, TaskStatus.SUCCESS, "ok", 1, 10)

        sess = RunSession("r_x12", plan)
        res = QueueRunner({"event": h1, "daily": h2}).run(sess)
        self.assertEqual(res[0].status, TaskStatus.RECOVERY)
        self.assertEqual(res[1].status, TaskStatus.NOT_RUN)
        self.assertEqual(i2_called["n"], 0)
        self.assertFalse(evaluate_run_ok(res, "replay"))

    def test_a06_ensure_home_cancelled_before_first_frame_no_assert(self) -> None:
        tok = CancelToken()
        tok.cancel("immediate_stop")
        sess = LiveRuntimeSession(mode="observe", serial="127.0.0.1:16384", adb_path=Path(__file__), cancel_token=tok)
        ok, lf, cnt = sess.ensure_home(task="recover", max_steps=3)
        self.assertFalse(ok)
        self.assertEqual(cnt, 0)
        self.assertEqual(lf.read_error, "cancelled")

    def test_x01_empty_task_frame_list_never_falls_back_to_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sc = Path(td) / "sc.json"
            sc.write_text(json.dumps({"tasks": {"rank": [], "__default__": [{"frame_id": 1, "page_tag": "home"}]}}), encoding="utf-8")
            plan = validate_and_freeze(
                {
                    "schema": 1,
                    "mode": "replay",
                    "case": str(sc),
                    "recovery": {"mode": "wait", "max_retries": 0, "timeout_s": 30},
                    "queue": [{"item_id": "i1", "task": "rank", "params": {}}],
                }
            )
            sess = RunSession("r_x01", plan)
            runner, _ = RuntimeExecutor().build_runner(sess)
            res = runner.run(sess)
            self.assertNotEqual(res[0].status, TaskStatus.SUCCESS)

    def test_x11_rank_requires_two_distinct_home_frames(self) -> None:
        single_home = [
            TaskFrame(100, ("排行榜",), page_tag="level_list"),
            TaskFrame(101, ("批量领取",), page_tag="rank_page"),
            TaskFrame(102, ("奖励",), page_tag="reward", extra={"reward_visible": True}),
            TaskFrame(104, ("首页",), page_tag="home"),
        ]
        r1 = run_rank(TaskContext(), single_home)
        self.assertEqual(r1.status, TaskStatus.RECOVERY)
        self.assertTrue(r1.business_confirmed)
        self.assertFalse(r1.cleanup_ok)

        dup_home = single_home + [TaskFrame(104, ("首页",), page_tag="home")]
        r2 = run_rank(TaskContext(), dup_home)
        self.assertEqual(r2.status, TaskStatus.RECOVERY)

        two_home = single_home + [TaskFrame(105, ("首页",), page_tag="home")]
        r3 = run_rank(TaskContext(), two_home)
        self.assertEqual(r3.status, TaskStatus.SUCCESS)
        self.assertTrue(r3.cleanup_ok)
        self.assertEqual(r3.details["home_confirm_frames"], 2)

    def test_worker_observe_subprocess_preloads_on_main_thread_no_deadlock(self) -> None:
        cmd = {
            "v": 1,
            "cmd": "start",
            "run_id": "w_obs_nodeadlock",
            "plan": {
                "schema": 1,
                "mode": "observe",
                "case": "",
                "recovery": {"mode": "wait", "max_retries": 0, "timeout_s": 30},
                "queue": [{"item_id": "i1", "task": "launch", "params": {}}],
            },
        }
        code = (
            f"import sys; sys.path.insert(0, {str(SRC)!r}); "
            "from standalone.worker import WorkerServer; raise SystemExit(WorkerServer().serve())"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        with proc:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(cmd) + "\n")
            proc.stdin.flush()
            events = []
            for line in proc.stdout:
                ev = json.loads(line)
                events.append(ev)
                if ev.get("type") == "run_done" or len(events) >= 10:
                    break
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
        self.assertTrue(any(e.get("type") == "run_done" and e.get("ok") for e in events), events)


if __name__ == "__main__":
    unittest.main(verbosity=2)
