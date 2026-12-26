"""Tests for the deterministic multi-frame replay engine."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
CASES_DIR = ROOT / "tests" / "standalone" / "cases"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone import cli
from standalone.adapters.replay import load_case, run_replay_case
from standalone.contracts import TaskStatus


class ReplayTests(unittest.TestCase):
    def test_four_synthetic_cases_pass_and_are_deterministic_for_20_rounds(self) -> None:
        case_names = (
            "normal_two_step",
            "stalled_frames",
            "cancelled_midway",
            "frame_read_failure",
        )
        for name in case_names:
            path = CASES_DIR / f"{name}.json"
            baseline = run_replay_case(load_case(path), base_dir=CASES_DIR).to_dict()
            self.assertTrue(baseline["ok"], f"{name} failed: {baseline['failures']}")
            for round_idx in range(2, 21):
                again = run_replay_case(load_case(path), base_dir=CASES_DIR).to_dict()
                self.assertEqual(again, baseline, f"{name} drifted on round {round_idx}")

    def test_missing_fixture_returns_blocked_not_skipped(self) -> None:
        payload = {
            "case_id": "missing_fixture_case",
            "expected_status": "SUCCESS",
            "frames": [
                {"frame_id": 1, "state_tag": "step0", "fixture_path": "does_not_exist.png"},
            ],
            "rules": [{"when_state": "step0", "next_status": "SUCCESS"}],
        }
        result = run_replay_case(payload, base_dir=CASES_DIR)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, TaskStatus.BLOCKED)
        self.assertIn("missing_fixture", result.reason)
        self.assertEqual(len(result.actions), 0)

    def test_frames_exhausted_fails_explicitly(self) -> None:
        payload = {
            "case_id": "exhausted_case",
            "expected_status": "SUCCESS",
            "frames": [
                {"frame_id": 1, "state_tag": "step0"},
            ],
            "rules": [
                {"when_state": "step0", "action_kind": "tap", "action_target": "btn", "max_times": 1},
                {"when_state": "done", "next_status": "SUCCESS"},
            ],
        }
        result = run_replay_case(payload)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, TaskStatus.RECOGNITION)
        self.assertEqual(result.reason, "frames_exhausted")

    def test_unexpected_extra_action_fails_assertion(self) -> None:
        payload = {
            "case_id": "extra_action_case",
            "expected_status": "SUCCESS",
            "allowed_actions": ["tap:btn_a"],
            "expected_actions": ["tap:btn_a"],
            "frames": [
                {"frame_id": 1, "state_tag": "s0"},
                {"frame_id": 2, "state_tag": "s1"},
                {"frame_id": 3, "state_tag": "done"},
            ],
            "rules": [
                {"when_state": "s0", "action_kind": "tap", "action_target": "btn_a", "max_times": 1},
                {"when_state": "s1", "action_kind": "tap", "action_target": "btn_unexpected", "max_times": 1},
                {"when_state": "done", "next_status": "SUCCESS"},
            ],
        }
        result = run_replay_case(payload)
        self.assertFalse(result.ok)
        self.assertEqual(result.unexpected_actions, ("tap:btn_unexpected",))

    def test_empty_allowed_actions_flags_any_emitted_action_as_unexpected(self) -> None:
        payload = {
            "case_id": "zero_allowed_case",
            "expected_status": "SUCCESS",
            "allowed_actions": [],
            "expected_actions": [],
            "assert_exact_actions": False,
            "frames": [
                {"frame_id": 1, "state_tag": "s0"},
                {"frame_id": 2, "state_tag": "done"},
            ],
            "rules": [
                {"when_state": "s0", "action_kind": "tap", "action_target": "sneaky", "max_times": 1},
                {"when_state": "done", "next_status": "SUCCESS"},
            ],
        }
        result = run_replay_case(payload)
        self.assertFalse(result.ok)
        self.assertEqual(result.unexpected_actions, ("tap:sneaky",))

    def test_invalid_fault_kind_and_duplicate_frame_id_tracking(self) -> None:
        from standalone.adapters.replay import FakeClock, Frame, ReplayDevice, ReplayError

        with self.assertRaises(ReplayError):
            load_case(
                {
                    "case_id": "bad_fault",
                    "expected_status": "SUCCESS",
                    "frames": [],
                    "rules": [],
                    "faults": [{"kind": "teleport", "at_step": 1}],
                }
            )
        with self.assertRaises(ReplayError):
            load_case(
                {
                    "case_id": "bool_frame_id",
                    "expected_status": "SUCCESS",
                    "frames": [{"frame_id": True, "state_tag": "s0"}],
                    "rules": [],
                }
            )
        dev = ReplayDevice([Frame(frame_id=7, timestamp_ms=0, state_tag="s"), Frame(frame_id=7, timestamp_ms=500, state_tag="s")], FakeClock())
        dev.capture()
        self.assertFalse(dev.last_frame_duplicate)
        dev.capture()
        self.assertTrue(dev.last_frame_duplicate)

    def test_disconnect_fault_stops_with_zero_subsequent_actions(self) -> None:
        payload = {
            "case_id": "disconnect_case",
            "expected_status": "OFFLINE",
            "expected_actions": ["tap:first"],
            "forbidden_actions": ["tap:second"],
            "frames": [
                {"frame_id": 1, "state_tag": "s0"},
                {"frame_id": 2, "state_tag": "s1"},
            ],
            "rules": [
                {"when_state": "s0", "action_kind": "tap", "action_target": "first", "max_times": 1},
                {"when_state": "s1", "action_kind": "tap", "action_target": "second", "max_times": 1},
            ],
            "faults": [{"kind": "disconnect", "at_step": 2, "reason": "usb_unplugged"}],
        }
        result = run_replay_case(payload)
        self.assertTrue(result.ok)
        self.assertEqual(result.status, TaskStatus.OFFLINE)
        self.assertEqual([a.signature() for a in result.actions], ["tap:first"])

    def test_legacy_manifest_covers_11_p0_and_3_p1_methods(self) -> None:
        manifest = json.loads((CASES_DIR / "legacy_replay_manifest.json").read_text(encoding="utf-8"))
        cases = manifest["cases"]
        self.assertEqual(len(cases), 14)
        p0 = [c for c in cases if c["legacy_file"] == "tests/p0_framework_replay.py"]
        p1 = [c for c in cases if c["legacy_file"] == "tests/p1_framework_replay.py"]
        self.assertEqual(len(p0), 11)
        self.assertEqual(len(p1), 3)
        required = {"new_case_id", "legacy_file", "legacy_method", "target_card", "expected_status", "allowed_actions", "forbidden_actions", "source"}
        for item in cases:
            self.assertTrue(required.issubset(item.keys()))

    def test_cli_replay_subcommand(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["replay", "--case", "normal_two_step", "--json"])
        self.assertEqual(code, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "SUCCESS")


if __name__ == "__main__":
    unittest.main(verbosity=2)
