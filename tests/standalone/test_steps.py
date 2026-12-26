"""Tests for H04 cancellable single-step executor with fake monotonic clock."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.contracts import TaskStatus
from standalone.engine.steps import CancelToken, FakeMonotonicClock, StepConfig, StepDecision, StepExecutor


class StepExecutorTests(unittest.TestCase):
    def test_duplicate_frame_id_does_not_accumulate_confirmation(self) -> None:
        frames = iter([(1, "home"), (1, "home"), (1, "home"), (2, "home")])
        clock = FakeMonotonicClock()
        outcome = StepExecutor().run(
            observe_fn=lambda: next(frames),
            frame_id_fn=lambda o: o[0],
            decide_fn=lambda o, _a: StepDecision("DONE", "home_ok"),
            act_fn=lambda _o, _a: (True, "never"),
            config=StepConfig(deadline_ms=10_000, poll_interval_ms=500, confirm_frames=2),
            clock=clock,
        )
        self.assertEqual(outcome.status, TaskStatus.SUCCESS)
        self.assertEqual(outcome.actions_sent, 0)
        self.assertEqual(outcome.last_frame_id, 2)
        self.assertEqual(len(outcome.traces), 4)

    def test_cancel_before_action_and_during_wait(self) -> None:
        token = CancelToken()
        token.cancel("pre_cancel")
        writes = []
        outcome = StepExecutor().run(
            observe_fn=lambda: (1, "ready"),
            frame_id_fn=lambda o: o[0],
            decide_fn=lambda _o, _a: StepDecision("ACT", "tap"),
            act_fn=lambda _o, _a: (writes.append(1) or True, "tapped"),
            clock=FakeMonotonicClock(),
            cancel_token=token,
        )
        self.assertEqual(outcome.status, TaskStatus.STOPPED)
        self.assertEqual(len(writes), 0)

        # Cancel during post-action wait
        token2 = CancelToken()
        seq = {"n": 0}
        writes2 = []

        def obs():
            seq["n"] += 1
            if seq["n"] == 3:
                token2.cancel("mid_wait_cancel")
            return (seq["n"], "ready" if seq["n"] == 1 else "loading")

        outcome2 = StepExecutor().run(
            observe_fn=obs,
            frame_id_fn=lambda o: o[0],
            decide_fn=lambda o, sent: StepDecision("ACT", "tap") if sent == 0 else StepDecision("WAIT", "loading"),
            act_fn=lambda _o, _a: (writes2.append(1) or True, "tapped"),
            clock=FakeMonotonicClock(),
            cancel_token=token2,
        )
        self.assertEqual(outcome2.status, TaskStatus.STOPPED)
        self.assertEqual(len(writes2), 1)

    def test_timeout_never_retries_action_and_stall_exits(self) -> None:
        writes = []
        seq = {"n": 0}

        def obs():
            seq["n"] += 1
            return (seq["n"], "still_level_list")

        outcome = StepExecutor().run(
            observe_fn=obs,
            frame_id_fn=lambda o: o[0],
            decide_fn=lambda _o, sent: StepDecision("ACT", "tap") if sent == 0 else StepDecision("WAIT", "unchanged", state_key="level_list"),
            act_fn=lambda _o, _a: (writes.append(1) or True, "tapped"),
            config=StepConfig(deadline_ms=10_000, poll_interval_ms=500, max_actions=1, max_stalled_polls=30),
            clock=FakeMonotonicClock(),
        )
        self.assertEqual(outcome.status, TaskStatus.RECOGNITION)
        self.assertEqual(outcome.reason, "postcondition_timeout_no_retry")
        self.assertEqual(len(writes), 1)

        # Stall limit exit before deadline
        seq2 = {"n": 0}
        outcome_stall = StepExecutor().run(
            observe_fn=lambda: ((seq2.__setitem__("n", seq2["n"] + 1)) or (seq2["n"], "stuck")),
            frame_id_fn=lambda o: o[0],
            decide_fn=lambda _o, _s: StepDecision("WAIT", "same", state_key="stuck"),
            act_fn=lambda _o, _a: (True, "none"),
            config=StepConfig(deadline_ms=60_000, poll_interval_ms=500, max_stalled_polls=4),
            clock=FakeMonotonicClock(),
        )
        self.assertEqual(outcome_stall.status, TaskStatus.RECOGNITION)
        self.assertEqual(outcome_stall.reason, "stalled:stuck")
        self.assertEqual(len(outcome_stall.traces), 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
