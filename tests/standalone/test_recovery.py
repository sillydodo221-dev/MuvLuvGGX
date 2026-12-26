"""Tests for K08 read-only guard monitor and shared recovery budget."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.contracts import TaskStatus
from standalone.engine.recovery import GuardMonitor, RecoveryCoordinator
from standalone.engine.steps import CancelToken, FakeMonotonicClock


class RecoveryTests(unittest.TestCase):
    def test_guard_reports_loading_and_stuck_timeouts_without_writes(self) -> None:
        m = GuardMonitor(load_timeout_ms=10_000, stuck_timeout_ms=15_000)
        self.assertEqual(m.inspect(now_ms=0, online=True, foreground_ok=True, network_error=False, is_loading=True, state_key="").kind, "ok")
        self.assertEqual(m.inspect(now_ms=10_000, online=True, foreground_ok=True, network_error=False, is_loading=True, state_key="").kind, "loading_timeout")
        self.assertEqual(m.inspect(now_ms=11_000, online=True, foreground_ok=True, network_error=False, is_loading=False, state_key="pageX").kind, "ok")
        self.assertEqual(m.inspect(now_ms=26_000, online=True, foreground_ok=True, network_error=False, is_loading=False, state_key="pageX").kind, "stuck_timeout")

    def test_wait_mode_zero_restarts_and_shared_budget(self) -> None:
        clk = FakeMonotonicClock()
        calls = {"stop": 0, "restart": 0, "emu": 0}
        coord = RecoveryCoordinator(
            mode="wait",
            bound_serial="DEV-A",
            max_retries=1,
            cooldown_ms=5000,
            clock=clk,
            wait_probe_fn=lambda: False,
            stop_app_fn=lambda _s: (calls.__setitem__("stop", calls["stop"] + 1) or True),
            restart_app_fn=lambda _s: (calls.__setitem__("restart", calls["restart"] + 1) or True),
            launch_emulator_fn=lambda _s: (calls.__setitem__("emu", calls["emu"] + 1) or True),
        )
        rep = GuardMonitor().inspect(now_ms=0, online=False, foreground_ok=True, network_error=False, is_loading=False, state_key="")
        out = coord.recover(rep)
        self.assertFalse(out.ok)
        self.assertEqual(out.status, TaskStatus.RECOVERY)
        self.assertEqual(calls, {"stop": 0, "restart": 0, "emu": 0})
        # Second call from guard shares the SAME budget -> exhausted
        clk.sleep_ms(6000)
        out2 = coord.recover(rep)
        self.assertEqual(out2.reason, "retry_budget_exhausted")

    def test_restart_mode_respects_device_cancel_and_verified_emulator(self) -> None:
        clk = FakeMonotonicClock()
        tok = CancelToken()
        calls: list[str] = []
        coord = RecoveryCoordinator(
            mode="restart",
            bound_serial="DEV-A",
            max_retries=2,
            cooldown_ms=1000,
            verified_emulator_instance=True,
            clock=clk,
            cancel_token=tok,
            stop_app_fn=lambda s: (calls.append(f"stop:{s}") or True),
            restart_app_fn=lambda s: (calls.append(f"start:{s}") or True),
            launch_emulator_fn=lambda s: (calls.append(f"emu:{s}") or True),
        )
        rep = GuardMonitor().inspect(now_ms=0, online=False, foreground_ok=True, network_error=False, is_loading=False, state_key="")
        # Wrong device B -> blocked with zero calls
        self.assertEqual(coord.recover(rep, target_serial="DEV-B").status, TaskStatus.BLOCKED)
        self.assertEqual(calls, [])
        # Bound device A -> launches verified emulator + restart once
        ok = coord.recover(rep, target_serial="DEV-A")
        self.assertTrue(ok.ok)
        self.assertEqual(calls, ["emu:DEV-A", "stop:DEV-A", "start:DEV-A"])
        # Cancel stops further recovery
        tok.cancel("stop")
        clk.sleep_ms(2000)
        self.assertEqual(coord.recover(rep, target_serial="DEV-A").status, TaskStatus.STOPPED)


if __name__ == "__main__":
    unittest.main(verbosity=2)
