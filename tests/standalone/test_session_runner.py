"""Tests for K01 isolated RunSession and QueueRunner."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.contracts import TaskStatus
from standalone.engine.runner import QueueRunner
from standalone.engine.session import ItemOutcome, RunSession
from standalone.plan import validate_and_freeze


def _plan(queue, max_retries=2):
    return validate_and_freeze(
        {
            "schema": 1,
            "mode": "replay",
            "case": "k01_test",
            "recovery": {"mode": "wait", "max_retries": max_retries, "timeout_s": 180},
            "queue": queue,
        }
    )


class SessionRunnerTests(unittest.TestCase):
    def test_duplicate_tasks_and_runs_never_leak_state(self) -> None:
        def handler(session: RunSession, item):
            st = session.state_for(item.item_id)
            st["count"] = st.get("count", 0) + 1
            return ItemOutcome(item.item_id, item.task, TaskStatus.SUCCESS, f"c={st['count']}", 1, 100)

        p = _plan(
            [
                {"item_id": "d1", "task": "dig", "params": {}},
                {"item_id": "d2", "task": "dig", "params": {}},
            ]
        )
        s1 = RunSession("run_a", p)
        s2 = RunSession("run_b", p)
        r1 = QueueRunner({"dig": handler}).run(s1)
        r2 = QueueRunner({"dig": handler}).run(s2)
        self.assertEqual([x.reason for x in r1], ["c=1", "c=1"])
        self.assertEqual([x.reason for x in r2], ["c=1", "c=1"])

    def test_fail_2s_recover_5s_retry_3s_equals_10s(self) -> None:
        calls = {"n": 0}

        def handler(_session, item):
            calls["n"] += 1
            if calls["n"] == 1:
                return ItemOutcome(item.item_id, item.task, TaskStatus.RECOGNITION, "glitch", 1, 2000)
            return ItemOutcome(item.item_id, item.task, TaskStatus.SUCCESS, "ok", 1, 3000)

        def recover(_session, _item, _out):
            return True, 5000, "recovered"

        p = _plan([{"item_id": "i1", "task": "rank", "params": {}}])
        session = RunSession("run_time", p)
        res = QueueRunner({"rank": handler}, recovery_fn=recover).run(session)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].status, TaskStatus.SUCCESS)
        self.assertEqual(res[0].attempts, 2)
        self.assertEqual(res[0].recovery_ms, 5000)
        self.assertEqual(res[0].elapsed_ms, 10_000)

    def test_unknown_blocked_recovery_halt_and_mark_remaining_not_run(self) -> None:
        for bad_status in (TaskStatus.UNKNOWN, TaskStatus.BLOCKED, TaskStatus.RECOVERY):
            with self.subTest(status=bad_status):
                p = _plan(
                    [
                        {"item_id": "i1", "task": "dig", "params": {}},
                        {"item_id": "i2", "task": "daily", "params": {}},
                        {"item_id": "i3", "task": "rank", "params": {}},
                    ]
                )
                s = RunSession(f"r_{bad_status.value}", p)
                runner = QueueRunner(
                    {
                        "dig": lambda _s, it, st=bad_status: ItemOutcome(it.item_id, it.task, st, "halt", 1, 10),
                        "daily": lambda _s, it: ItemOutcome(it.item_id, it.task, TaskStatus.SUCCESS, "should_not_run", 1, 10),
                        "rank": lambda _s, it: ItemOutcome(it.item_id, it.task, TaskStatus.SUCCESS, "should_not_run", 1, 10),
                    }
                )
                res = runner.run(s)
                self.assertEqual([r.status for r in res], [bad_status, TaskStatus.NOT_RUN, TaskStatus.NOT_RUN])


if __name__ == "__main__":
    unittest.main(verbosity=2)
