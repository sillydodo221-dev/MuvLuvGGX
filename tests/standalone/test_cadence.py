"""Virtual-clock cadence scheduler verification tests (Q02/Q03)."""

from __future__ import annotations

import threading
import time
import unittest

from standalone.engine.cadence import (
    CadenceScheduler,
    effective_preview_fps,
    run_cadence_simulation,
)
from standalone.engine.steps import CancelToken, FakeMonotonicClock, SystemMonotonicClock


class CadenceTests(unittest.TestCase):
    def test_10s_virtual_clock_table_90ms_work(self) -> None:
        expected = {
            1000: (10, 2000, 2090),
            500: (20, 1500, 1590),
            250: (40, 1250, 1340),
            150: (67, 1200, 1290),
        }
        for interval_ms, (exp_count, exp_seen, exp_done) in expected.items():
            sim = run_cadence_simulation(
                duration_ms=10_000,
                work_ms=90,
                interval_ms=interval_ms,
                target_appear_ms=1070,
            )
            self.assertEqual(sim["cycle_count"], exp_count, f"interval={interval_ms}")
            self.assertEqual(sim["first_seen_start_ms"], exp_seen, f"interval={interval_ms}")
            self.assertEqual(sim["first_seen_done_ms"], exp_done, f"interval={interval_ms}")

    def test_bottleneck_650ms_no_backlog_catchup(self) -> None:
        for interval_ms in (150, 250):
            sim = run_cadence_simulation(duration_ms=10_000, work_ms=650, interval_ms=interval_ms)
            self.assertEqual(sim["cycle_count"], 16)
            self.assertEqual(sim["starts"][:3], [0, 650, 1300])

    def test_dynamic_speedup_safety_wait_and_stale_version_ignored(self) -> None:
        sched = CadenceScheduler(1000)
        ok, active_ms, ver = sched.set_interval_ms(250, version=2, last_cycle_start_ms=0, now_ms=200)
        self.assertTrue(ok)
        self.assertEqual(active_ms, 250)
        self.assertEqual(ver, 2)
        # Stale version rejected
        ok_stale, active_after, ver_after = sched.set_interval_ms(1000, version=1)
        self.assertFalse(ok_stale)
        self.assertEqual(active_after, 250)
        self.assertEqual(ver_after, 2)
        # Without safety wait -> next at 250ms (wait=50ms)
        self.assertEqual(sched.compute_wait_ms(cycle_start_ms=0, now_ms=200), 50)
        # With safety wait until 800ms -> must wait until 800ms (wait=600ms)
        self.assertEqual(sched.compute_wait_ms(cycle_start_ms=0, now_ms=200, safety_not_before_ms=800), 600)

    def test_stop_interrupts_long_wait_immediately(self) -> None:
        sched = CadenceScheduler(1000)
        token = CancelToken()
        t0 = time.monotonic()

        def _cancel_soon() -> None:
            time.sleep(0.08)
            token.cancel("ui_stop")
            sched.notify_stop()

        th = threading.Thread(target=_cancel_soon, daemon=True)
        th.start()
        sched.wait_until_next(cycle_start_ms=int(time.monotonic() * 1000), clock=SystemMonotonicClock(), cancel_token=token, safety_not_before_ms=int(time.monotonic() * 1000) + 2000)
        elapsed = time.monotonic() - t0
        th.join(timeout=1.0)
        self.assertLess(elapsed, 0.5)

    def test_effective_preview_fps_independence(self) -> None:
        self.assertEqual(effective_preview_fps(250, 2), 2.0)
        self.assertEqual(effective_preview_fps(250, 5), 4.0)
        self.assertEqual(effective_preview_fps(1000, 5), 1.0)
        clk = FakeMonotonicClock(0)
        self.assertEqual(clk.now_ms(), 0)


if __name__ == "__main__":
    unittest.main()
