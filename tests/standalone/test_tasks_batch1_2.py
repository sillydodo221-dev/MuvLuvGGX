"""Multi-frame replay tests for T01-T07 (launch, recover, rank, dig, activity, enhance)."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.ledger import LedgerStore
from standalone.contracts import TaskStatus
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.tasks.activity import run_activity
from standalone.games.ggx.tasks.dig import run_dig
from standalone.games.ggx.tasks.enhance import run_enhance
from standalone.games.ggx.tasks.launch import run_launch
from standalone.games.ggx.tasks.rank import run_rank
from standalone.games.ggx.tasks.recover import run_recover


class TasksBatch1And2Tests(unittest.TestCase):
    def test_t01_launch_scenarios(self) -> None:
        # Cold start -> notice -> title (matched region) -> reward -> 2 home frames
        res = run_launch(
            TaskContext(),
            [
                TaskFrame(1, page_tag="stopped"),
                TaskFrame(2, page_tag="notice"),
                TaskFrame(3, page_tag="title", extra={"region_kind": "server", "region_name": "Asia"}),
                TaskFrame(4, page_tag="reward"),
                TaskFrame(5, page_tag="home"),
                TaskFrame(6, page_tag="home"),
            ],
            region="server:Asia",
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)
        self.assertNotIn("tap:switch_region:server:Asia", res.actions)

        # Login form blocks immediately
        r_login = run_launch(TaskContext(), [TaskFrame(1, texts=("邮箱", "密码"), page_tag="login_form")])
        self.assertEqual(r_login.status, TaskStatus.BLOCKED)
        self.assertEqual(r_login.writes, 0)

        # Region still mismatched after switch -> blocked
        r_bad = run_launch(
            TaskContext(),
            [
                TaskFrame(1, page_tag="title", extra={"region_kind": "server", "region_name": "US"}),
                TaskFrame(2, page_tag="title", extra={"region_kind": "server", "region_name": "US"}),
            ],
            region="server:Asia",
        )
        self.assertEqual(r_bad.status, TaskStatus.BLOCKED)

        # Cancel mid-launch
        ctx_c = TaskContext()
        ctx_c.cancel_token.cancel("stop")
        self.assertEqual(run_launch(ctx_c, [TaskFrame(1, page_tag="stopped")]).status, TaskStatus.STOPPED)

    def test_t02_recover_wait_and_restart(self) -> None:
        # wait mode: zero restarts
        r_wait = run_recover(TaskContext(), [TaskFrame(1, page_tag="offline"), TaskFrame(2, page_tag="home"), TaskFrame(3, page_tag="home")], mode="wait")
        self.assertEqual(r_wait.status, TaskStatus.SUCCESS)
        self.assertEqual(r_wait.details["restarts"], 0)
        # restart mode: 1 restart, no recursion
        r_rst = run_recover(TaskContext(), [TaskFrame(1, page_tag="stuck"), TaskFrame(2, page_tag="home"), TaskFrame(3, page_tag="home")], mode="restart")
        self.assertEqual(r_rst.status, TaskStatus.SUCCESS)
        self.assertEqual(r_rst.details["restarts"], 1)
        # login blocks recover
        self.assertEqual(run_recover(TaskContext(), [TaskFrame(1, page_tag="login_form")]).status, TaskStatus.BLOCKED)
        # maze checkpoint recovery
        r_mz = run_recover(TaskContext(), [TaskFrame(1, page_tag="maze_floor")], allowed_maze_checkpoint="maze_floor")
        self.assertEqual(r_mz.status, TaskStatus.SUCCESS)

    def test_t03_rank_ocr_detail_reject_and_offline_unknown(self) -> None:
        # Detail title ignored; OCR entry works without template
        res = run_rank(
            TaskContext(),
            [
                TaskFrame(1, page_tag="quest_detail", texts=("主线关卡",), extra={"title_in_top_left": True}),
                TaskFrame(2, page_tag="level_list", texts=("主线关卡", "排行榜")),
                TaskFrame(3, page_tag="rank_page", texts=("批量领取",)),
                TaskFrame(4, page_tag="reward"),
                TaskFrame(5, page_tag="home"),
                TaskFrame(6, page_tag="home"),
            ],
            allow_template=False,
        )
        self.assertEqual(res.status, TaskStatus.SUCCESS)
        self.assertIn("tap:rank_entry_ocr", res.actions)

        # Already claimed -> SKIPPED
        r_skip = run_rank(TaskContext(), [TaskFrame(1, page_tag="rank_page", extra={"already_claimed": True})])
        self.assertEqual(r_skip.status, TaskStatus.SKIPPED)

        # Offline after submit -> UNKNOWN (never masked by cleanup)
        r_unk = run_rank(TaskContext(), [TaskFrame(1, page_tag="rank_page", texts=("批量领取",)), TaskFrame(2, page_tag="offline")])
        self.assertEqual(r_unk.status, TaskStatus.UNKNOWN)

    def test_t04_t05_dig_normal_and_rapid_budget_ledger(self) -> None:
        # Default rapid=False never touches speed claim
        r_norm = run_dig(
            TaskContext(),
            [
                TaskFrame(1, page_tag="home", templates=("home_dig_cart.png",)),
                TaskFrame(2, page_tag="dig_panel", extra={"normal_claimable": True}),
                TaskFrame(3, page_tag="dig_panel", extra={"normal_claimable": False, "close_ok": False}),
            ],
            rapid=False,
        )
        self.assertEqual(r_norm.status, TaskStatus.SUCCESS)
        self.assertTrue(r_norm.business_confirmed)
        self.assertFalse(r_norm.cleanup_ok)
        self.assertFalse(any("speed" in a for a in r_norm.actions))

        # Budget 0 blocks 50-diamond claim
        r_bud = run_dig(
            TaskContext(),
            [TaskFrame(1, page_tag="dig_panel", extra={"normal_claimable": False, "remaining": 3, "diamond_cost": 50})],
            rapid=True,
            times=1,
            max_diamonds=0,
        )
        self.assertEqual(r_bud.status, TaskStatus.BUDGET)
        self.assertFalse(any("confirm" in a for a in r_bud.actions))

        # Disconnect after submitting the confirmed quote persists UNKNOWN in ledger
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "live.sqlite3"
            with LedgerStore(db, mode="live") as store:
                ctx = TaskContext(ledger=store)
                r_off = run_dig(
                    ctx,
                    [
                        TaskFrame(1, page_tag="dig_panel", extra={"normal_claimable": False, "remaining": 2, "diamond_cost": 50}),
                        TaskFrame(2, page_tag="dig_rapid_confirm", extra={"diamond_cost": 50}),
                        TaskFrame(3, page_tag="offline"),
                    ],
                    rapid=True,
                    times=1,
                    max_diamonds=50,
                )
                self.assertEqual(r_off.status, TaskStatus.UNKNOWN)
                self.assertEqual(len(store.list_pending()), 1)

    def test_t06_activity_claim_then_dispatch_and_guards(self) -> None:
        r_ok = run_activity(
            TaskContext(),
            [
                TaskFrame(1, page_tag="activity_panel", extra={"claimable": True, "dispatch_remaining": 1, "dispatch_enabled": True}),
                TaskFrame(2, page_tag="activity_panel", extra={"claimable": False, "dispatch_remaining": 1, "dispatch_enabled": True}),
                TaskFrame(3, page_tag="activity_confirm", extra={"is_activity_confirm": True}),
            ],
        )
        self.assertEqual(r_ok.status, TaskStatus.SUCCESS)
        self.assertEqual(r_ok.actions, ("tap:activity_batch_claim", "tap:activity_batch_run", "tap:activity_confirm_run"))

        r_skip = run_activity(TaskContext(), [TaskFrame(1, page_tag="activity_panel", extra={"claimable": False, "dispatch_remaining": 0})])
        self.assertEqual(r_skip.status, TaskStatus.SKIPPED)

        r_blk = run_activity(
            TaskContext(),
            [
                TaskFrame(1, page_tag="activity_panel", extra={"dispatch_remaining": 1, "dispatch_enabled": True}),
                TaskFrame(2, page_tag="activity_confirm", extra={"is_activity_confirm": False}),
            ],
        )
        self.assertEqual(r_blk.status, TaskStatus.BLOCKED)

    def test_t07_enhance_level_up_skip_and_dropped_frame_unknown(self) -> None:
        r_ok = run_enhance(
            TaskContext(),
            [
                TaskFrame(1, page_tag="level_link", extra={"level": 75, "button_enabled": True}),
                TaskFrame(2, page_tag="level_link", extra={"level": 76, "button_enabled": True}),
            ],
        )
        self.assertEqual(r_ok.status, TaskStatus.SUCCESS)
        self.assertEqual(r_ok.details["level_after"], 76)

        r_skip = run_enhance(TaskContext(), [TaskFrame(1, page_tag="level_link", extra={"button_enabled": False, "missing_materials": True})])
        self.assertEqual(r_skip.status, TaskStatus.SKIPPED)

        r_unk = run_enhance(TaskContext(), [TaskFrame(1, page_tag="level_link", extra={"level": 75, "button_enabled": True})])
        self.assertEqual(r_unk.status, TaskStatus.UNKNOWN)


if __name__ == "__main__":
    unittest.main(verbosity=2)
