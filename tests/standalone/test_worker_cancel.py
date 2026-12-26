"""Tests for K02 worker JSONL protocol and K03 cooperative cancellation."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.contracts import TaskStatus
from standalone.engine.cancel import CancelCoordinator
from standalone.engine.session import ItemOutcome
from standalone.protocol import EventStreamTracker, ProtocolError, format_event, parse_command
from standalone.worker import WorkerServer


class WorkerCancelTests(unittest.TestCase):
    def test_protocol_rejects_bad_version_garbage_and_unknown_cmd(self) -> None:
        for bad in ("", "not-json", "[]", '{"v":2,"cmd":"ping"}', '{"v":1,"cmd":"rm_rf"}'):
            with self.subTest(bad=bad):
                with self.assertRaises(ProtocolError):
                    parse_command(bad)

        tracker = EventStreamTracker("r1")
        self.assertTrue(tracker.ingest_line(format_event("r1", 1, "step", state="中文改文案")).accepted)
        self.assertFalse(tracker.ingest_line(format_event("r1", 1, "step")).accepted)  # duplicate
        self.assertFalse(tracker.ingest_line(format_event("old", 2, "step")).accepted)  # stale run
        gap = tracker.ingest_line(format_event("r1", 4, "step"))  # gap 1->4
        self.assertTrue(gap.accepted)
        self.assertTrue(gap.need_snapshot)
        self.assertFalse(tracker.ingest_line(format_event("r1", 3, "step")).accepted)  # out of order
        self.assertFalse(tracker.ingest_line("{bad").accepted)
        self.assertTrue(tracker.ingest_line(format_event("r1", 5, "run_done", ok=True)).accepted)
        self.assertFalse(tracker.ingest_line(format_event("r1", 6, "run_done", ok=True)).accepted)  # duplicate terminal

    def test_cancel_coordinator_revokes_first_is_idempotent_and_tracks_inflight(self) -> None:
        order: list[str] = []
        coord = CancelCoordinator()
        coord.register_write_revoker(lambda: order.append("revoke"))
        coord.record_inflight_write("op-123")
        ack1 = coord.request_stop("btn_stop")
        self.assertEqual(order, ["revoke"])
        self.assertTrue(ack1.write_revoked)
        self.assertEqual(ack1.inflight_pending_ops, ("op-123",))
        self.assertTrue(coord.token.is_cancelled)
        ack2 = coord.request_stop("btn_stop_again")
        self.assertTrue(ack2.already_stopped)

    def test_worker_handles_start_cancel_single_terminal_and_eof(self) -> None:
        started_next = []
        block_ev = threading.Event()

        def slow_dig(session, item):
            block_ev.set()
            # Simulate long OCR loop that checks cancel token
            for _ in range(50):
                if session.cancel_token.is_cancelled:
                    return ItemOutcome(item.item_id, item.task, TaskStatus.STOPPED, "cancelled_mid_ocr", 1, 10)
                time.sleep(0.02)
            return ItemOutcome(item.item_id, item.task, TaskStatus.SUCCESS, "late", 1, 1000)

        def next_rank(_session, item):
            started_next.append(item.item_id)
            return ItemOutcome(item.item_id, item.task, TaskStatus.SUCCESS, "never", 1, 10)

        plan = {
            "schema": 1,
            "mode": "replay",
            "case": "worker_cancel",
            "recovery": {"mode": "wait", "max_retries": 0, "timeout_s": 30},
            "queue": [
                {"item_id": "d1", "task": "dig", "params": {}},
                {"item_id": "r1", "task": "rank", "params": {}},
            ],
        }
        stdout = io.StringIO()
        stderr = io.StringIO()
        cmds = "\n".join(
            [
                json.dumps({"v": 1, "cmd": "start", "run_id": "rw1", "plan": plan}),
                json.dumps({"v": 1, "cmd": "cancel", "run_id": "rw1", "reason": "ui_stop"}),
            ]
        ) + "\n"

        # Delay cancel until slow_dig begins
        class _GatedStdin:
            def __init__(self, lines):
                self._lines = lines

            def __iter__(self):
                yield self._lines[0]
                block_ev.wait(timeout=2.0)
                yield self._lines[1]
                time.sleep(0.2)

        srv = WorkerServer(
            stdin=_GatedStdin(cmds.splitlines(keepends=True)),
            stdout=stdout,
            stderr=stderr,
            handlers={"dig": slow_dig, "rank": next_rank},
        )
        rc = srv.serve()
        self.assertEqual(rc, 0)
        events = [json.loads(ln) for ln in stdout.getvalue().splitlines() if ln.strip()]
        terminals = [e for e in events if e["type"] == "run_done"]
        self.assertEqual(len(terminals), 1)
        self.assertTrue(terminals[0]["cancelled"])
        self.assertEqual(started_next, [])
        self.assertTrue(any(e["type"] == "stop_ack" for e in events))


if __name__ == "__main__":
    unittest.main(verbosity=2)
