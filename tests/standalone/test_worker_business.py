"""Subprocess & real-registry tests for WorkerServer, CLI run, and StudioBridge (P01-P06, B01-B13)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from standalone.studio.bridge import StudioBridge

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"


def _run_worker_start(plan: dict, *, timeout_s: float = 10.0) -> list[dict]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_ROOT)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "standalone", "worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    events: list[dict] = []
    assert proc.stdin is not None and proc.stdout is not None
    try:
        cmd = json.dumps({"v": 1, "cmd": "start", "run_id": "t_run", "plan": plan}, ensure_ascii=False)
        proc.stdin.write(cmd + "\n")
        proc.stdin.flush()
        # Keep stdin open until run_done arrives (EOF must NOT mask fake success!)
        for line in proc.stdout:
            if not line.strip():
                continue
            ev = json.loads(line)
            events.append(ev)
            if ev.get("type") == "run_done":
                break
        proc.stdin.close()
        proc.wait(timeout=timeout_s)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
    return events


class WorkerBusinessTests(unittest.TestCase):
    def test_missing_case_never_returns_fake_success(self) -> None:
        events = _run_worker_start({
            "schema": 1,
            "mode": "replay",
            "case": "deliberately_absent",
            "queue": [{"item_id": "i1", "task": "rank", "params": {}}],
        })
        items = [e for e in events if e.get("type") == "item_done"]
        done = [e for e in events if e.get("type") == "run_done"]
        self.assertEqual(len(items), 1)
        self.assertEqual(len(done), 1)
        self.assertEqual(items[0]["status"], "BLOCKED")
        self.assertIn("missing_scenario", items[0]["reason"])
        self.assertEqual(items[0]["writes"], 0)
        self.assertFalse(done[0]["ok"])

    def test_rank_k1_through_k5_via_subprocess_worker(self) -> None:
        # K1: normal claim + return home -> SUCCESS, second item runs
        ev1 = _run_worker_start({
            "schema": 1,
            "mode": "replay",
            "case": "K1_normal",
            "queue": [
                {"item_id": "i1", "task": "rank", "params": {}},
                {"item_id": "i2", "task": "rank", "params": {}},
            ],
        })
        it1 = [e for e in ev1 if e.get("type") == "item_done"]
        self.assertEqual([x["status"] for x in it1], ["SUCCESS", "SUCCESS"])
        self.assertEqual(it1[0]["writes"], 0)
        self.assertTrue(it1[0]["business_confirmed"])
        self.assertTrue(it1[0]["cleanup_ok"])
        self.assertTrue(any(e.get("type") == "page_changed" and e.get("page") == "rank_page" for e in ev1))
        self.assertTrue(any(e.get("type") == "field_changed" and e.get("field") == "batch_claim" for e in ev1))

        # K2: already claimed -> SKIPPED, 0 simulated claims
        ev2 = _run_worker_start({
            "schema": 1,
            "mode": "replay",
            "case": "K2_already_claimed",
            "queue": [{"item_id": "i1", "task": "rank", "params": {}}],
        })
        it2 = [e for e in ev2 if e.get("type") == "item_done"]
        self.assertEqual(it2[0]["status"], "SKIPPED")
        self.assertEqual(it2[0]["details"]["simulated_writes"], 0)

        # K3: offline after submit -> UNKNOWN + pending_op, second item NOT_RUN
        ev3 = _run_worker_start({
            "schema": 1,
            "mode": "replay",
            "case": "K3_offline_after_submit",
            "queue": [
                {"item_id": "i1", "task": "rank", "params": {}},
                {"item_id": "i2", "task": "rank", "params": {}},
            ],
        })
        it3 = [e for e in ev3 if e.get("type") == "item_done"]
        self.assertEqual([x["status"] for x in it3], ["UNKNOWN", "NOT_RUN"])
        self.assertTrue(it3[0]["pending_operation_id"])

        # K4: claimed but cleanup incomplete -> RECOVERY (NOT SUCCESS!), second item NOT_RUN
        ev4 = _run_worker_start({
            "schema": 1,
            "mode": "replay",
            "case": "K4_claimed_no_cleanup",
            "queue": [
                {"item_id": "i1", "task": "rank", "params": {}},
                {"item_id": "i2", "task": "rank", "params": {}},
            ],
        })
        it4 = [e for e in ev4 if e.get("type") == "item_done"]
        self.assertEqual([x["status"] for x in it4], ["RECOVERY", "NOT_RUN"])
        self.assertTrue(it4[0]["business_confirmed"])
        self.assertFalse(it4[0]["cleanup_ok"])

        # K5: distractor & duplicate frame_id -> no claim
        ev5 = _run_worker_start({
            "schema": 1,
            "mode": "replay",
            "case": "K5_distractor",
            "queue": [{"item_id": "i1", "task": "rank", "params": {}}],
        })
        it5 = [e for e in ev5 if e.get("type") == "item_done"]
        self.assertNotEqual(it5[0]["status"], "SUCCESS")
        self.assertEqual(it5[0]["details"]["simulated_writes"], 0)

    def test_cli_run_tasks_all_13_and_bridge_strict_guards(self) -> None:
        all_tasks = [
            "launch", "recover", "rank", "dig", "activity", "enhance",
            "exercise", "group", "quest", "sim", "daily", "date", "maze",
        ]
        plan = {
            "schema": 1,
            "mode": "replay",
            "case": "tasks_all_13",
            "queue": [{"item_id": f"t_{k}", "task": k, "params": {}} for k in all_tasks],
        }
        with tempfile.TemporaryDirectory() as tmp:
            plan_path = Path(tmp) / "all13.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONPATH"] = str(SRC_ROOT)
            env["PYTHONUTF8"] = "1"
            proc = subprocess.run(
                [sys.executable, "-m", "standalone", "run", "--plan", str(plan_path), "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=10,
                check=False,
            )
            data = json.loads(proc.stdout)
            self.assertEqual(data["source"], "replay_registry")
            self.assertEqual(len(data["results"]), 13)
            self.assertTrue(all(r["writes"] == 0 for r in data["results"]))

            # Bridge resolve_pending rejects empty / placeholder reasons
            br = StudioBridge(data_dir=Path(tmp) / "data")
            try:
                for bad in ("", "  ", "-", "ok", "test", "n/a"):
                    res = br.resolve_pending("op_1", "CONFIRMED", bad)
                    self.assertFalse(res["ok"])

                # Worker exiting rc==0 WITHOUT run_done MUST report error: missing_terminal_event
                br._status = "running"
                br._run_id = "r_no_term"
                br._started_at = 0.0
                fake_proc = subprocess.Popen(
                    [sys.executable, "-c", "print('not-a-terminal-event')"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                br._read_worker(fake_proc, "r_no_term", None)
                if fake_proc.stderr is not None:
                    fake_proc.stderr.close()
                snap = br.poll_state(0)
                self.assertEqual(snap["status"], "error")
                self.assertEqual(snap["error"], "missing_terminal_event")
            finally:
                br.shutdown()


    def test_all_builtin_presets_succeed_in_replay_mode(self) -> None:
        from standalone.games.ggx.catalog import GGX_CATALOG

        for preset in GGX_CATALOG.presets:
            with self.subTest(preset=preset.key):
                events = _run_worker_start({
                    "schema": 1,
                    "mode": "replay",
                    "case": preset.key,
                    "queue": [dict(item) for item in preset.queue],
                })
                items = [e for e in events if e.get("type") == "item_done"]
                done = [e for e in events if e.get("type") == "run_done"]
                self.assertEqual(len(done), 1)
                self.assertTrue(done[0]["ok"], (preset.key, items, done))
                self.assertEqual(len(items), len(preset.queue))
                for it in items:
                    self.assertEqual(it["status"], "SUCCESS", (preset.key, it))
                    self.assertEqual(it["writes"], 0, (preset.key, it))


if __name__ == "__main__":
    unittest.main()
