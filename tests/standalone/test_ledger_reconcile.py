"""Tests for K05 SQLite ledger and K06 crash reconciliation."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.ledger import CorruptLedgerError, LedgerError, LedgerStore, PendingOperationError
from standalone.engine.reconcile import ReconciliationService


class LedgerReconcileTests(unittest.TestCase):
    def test_pending_confirm_counts_replay_isolation_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_live = Path(td) / "ledger-live.sqlite3"
            with self.assertRaises(LedgerError):
                LedgerStore(db_live, mode="replay")

            with LedgerStore(db_live, mode="live") as store:
                st, rec = store.begin_pending(
                    operation_id="op-shop-1",
                    run_id="r1",
                    item_id="m1",
                    anon_account_id="acct_hash_1",
                    region="server:Asia",
                    serial="DEV-A",
                    task_kind="maze_shop",
                    target="report1:勇猛",
                    period_key="2026-12-19",
                    expected_cost=300,
                    pre_evidence="balance=1000",
                )
                self.assertEqual(st, "CREATED")
                self.assertEqual(rec.status, "PENDING")

                # Duplicate submission while PENDING -> blocked
                with self.assertRaises(PendingOperationError):
                    store.begin_pending(
                        operation_id="op-shop-1",
                        run_id="r2",
                        item_id="m1",
                        anon_account_id="acct_hash_1",
                        region="server:Asia",
                        serial="DEV-A",
                        task_kind="maze_shop",
                        target="report1:勇猛",
                        period_key="2026-12-19",
                    )

                # Confirm multi-item purchase: separate ops_count, items_count, actual_cost
                done = store.confirm("op-shop-1", actual_cost=300, ops_count=1, items_count=3, post_evidence="balance=700")
                self.assertEqual(done.status, "CONFIRMED")
                self.assertEqual(done.ops_count, 1)
                self.assertEqual(done.items_count, 3)
                self.assertEqual(done.actual_cost, 300)

                # Resubmitting confirmed op returns ALREADY_CONFIRMED
                st2, rec2 = store.begin_pending(
                    operation_id="op-shop-1",
                    run_id="r3",
                    item_id="m1",
                    anon_account_id="acct_hash_1",
                    region="server:Asia",
                    serial="DEV-A",
                    task_kind="maze_shop",
                    target="report1:勇猛",
                    period_key="2026-12-19",
                )
                self.assertEqual(st2, "ALREADY_CONFIRMED")
                self.assertEqual(rec2.status, "CONFIRMED")

    def test_crash_across_restart_blocks_until_manual_disposition_and_readonly_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "live.sqlite3"
            with LedgerStore(db, mode="live") as s1:
                s1.begin_pending(
                    operation_id="op-dig-1",
                    run_id="r1",
                    item_id="i1",
                    anon_account_id="acct_1",
                    region="server:Asia",
                    serial="DEV-A",
                    task_kind="dig",
                    target="rapid:1",
                    period_key="2026-12-19",
                    expected_cost=50,
                )
                s1.save_checkpoint("dig:2026-12-19", "r1", "opened_panel", "verify_speed_claim")

            # Simulate restart + new run_id + next day: STILL blocked
            with LedgerStore(db, mode="live") as s2:
                svc = ReconciliationService(s2)
                gate = svc.check_can_start_business()
                self.assertFalse(gate.allowed)
                self.assertEqual(len(gate.blocking), 1)
                self.assertEqual(s2.get_checkpoint("dig:2026-12-19")["next_safe_state"], "verify_speed_claim")

                with self.assertRaises(PendingOperationError):
                    s2.begin_pending(
                        operation_id="op-dig-2",
                        run_id="r2",
                        item_id="i1",
                        anon_account_id="acct_1",
                        region="server:Asia",
                        serial="DEV-A",
                        task_kind="dig",
                        target="rapid:1",
                        period_key="2026-12-19",
                    )

                out = svc.resolve_manual(
                    "op-dig-1",
                    disposition="REJECTED",
                    reason="checked_balance_unchanged",
                    evidence="manual_screenshot_ref",
                )
                self.assertFalse(out["auto_resume"])
                self.assertTrue(svc.check_can_start_business().allowed)

            # Read-only ledger rejects writes
            with LedgerStore(db, mode="live", read_only=True) as ro:
                with self.assertRaises(LedgerError):
                    ro.begin_pending(
                        operation_id="op-ro",
                        run_id="r3",
                        item_id="i1",
                        anon_account_id="acct_1",
                        region="server:Asia",
                        serial="DEV-A",
                        task_kind="dig",
                        target="rapid:1",
                        period_key="2026-12-20",
                    )

            # Corrupt ledger rejected on open
            bad_db = Path(td) / "corrupt.sqlite3"
            bad_db.write_bytes(b"this is definitely not a sqlite database" * 10)
            with self.assertRaises(CorruptLedgerError):
                LedgerStore(bad_db, mode="live")


if __name__ == "__main__":
    unittest.main(verbosity=2)
