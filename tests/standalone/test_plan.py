"""Tests for unified RunPlan validation, freezing, and CLI/dict parity."""

from __future__ import annotations

import contextlib
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone import cli
from standalone.contracts import PlanValidationError
from standalone.plan import build_raw_plan_from_cli, validate_and_freeze

SAMPLE_PLAN_PATH = ROOT / "tests" / "standalone" / "cases" / "dig_then_daily.json"


def _base_plan(queue, *, mode="replay", case="unit_case", **extra):
    payload = {
        "schema": 1,
        "mode": mode,
        "case": case,
        "recovery": {"mode": "wait", "max_retries": 0 if mode == "live" else 2, "timeout_s": 180},
        "queue": queue,
    }
    payload.update(extra)
    return payload


class PlanTests(unittest.TestCase):
    def test_sample_dig_then_daily_plan_validates(self) -> None:
        raw = json.loads(SAMPLE_PLAN_PATH.read_text(encoding="utf-8"))
        plan = validate_and_freeze(raw)
        self.assertEqual(plan.schema, 1)
        self.assertEqual(plan.mode, "replay")
        self.assertEqual(len(plan.queue), 2)
        self.assertEqual(plan.queue[0].task, "dig")
        self.assertEqual(plan.queue[0].params_dict(), {"rapid": False, "times": 3, "max_diamonds": 0})
        self.assertEqual(plan.queue[1].task, "daily")
        self.assertEqual(plan.queue[1].params_dict(), {"allow_children": []})
        self.assertEqual(len(plan.digest), 64)

    def test_explicit_empty_selections_are_preserved(self) -> None:
        raw = _base_plan(
            [
                {"item_id": "s1", "task": "sim", "params": {"branches": []}},
                {"item_id": "g1", "task": "group", "params": {"branches": []}},
                {"item_id": "d1", "task": "daily", "params": {"allow_children": []}},
            ]
        )
        plan = validate_and_freeze(raw)
        self.assertEqual(plan.queue[0].params["branches"], ())
        self.assertEqual(plan.queue[1].params["branches"], ())
        self.assertEqual(plan.queue[2].params["allow_children"], ())

    def test_same_task_with_different_params(self) -> None:
        raw = _base_plan(
            [
                {"item_id": "dig_a", "task": "dig", "params": {"rapid": False, "max_diamonds": 0}},
                {"item_id": "dig_b", "task": "dig", "params": {"rapid": True, "times": 1, "max_diamonds": 50}},
            ]
        )
        plan = validate_and_freeze(raw)
        self.assertEqual(len(plan.queue), 2)
        self.assertEqual(plan.queue[0].params["rapid"], False)
        self.assertEqual(plan.queue[1].params["rapid"], True)
        self.assertEqual(plan.queue[1].params["times"], 1)
        self.assertEqual(plan.queue[1].params["max_diamonds"], 50)

    def test_insert_launch_happens_only_after_validation(self) -> None:
        valid = _base_plan([{"item_id": "i1", "task": "dig", "params": {}}])
        plan = validate_and_freeze(valid, insert_launch=True)
        self.assertEqual([q.task for q in plan.queue], ["launch", "dig"])
        self.assertTrue(plan.queue[0].auto_inserted)

        # Already starts with launch -> no duplicate insert
        with_launch = _base_plan([{"item_id": "l1", "task": "launch", "params": {}}, {"item_id": "i1", "task": "dig", "params": {}}])
        plan2 = validate_and_freeze(with_launch, insert_launch=True)
        self.assertEqual([q.task for q in plan2.queue], ["launch", "dig"])
        self.assertFalse(plan2.queue[0].auto_inserted)

        # Recover-only -> do not prepend launch
        only_recover = _base_plan([{"item_id": "r1", "task": "recover", "params": {}}])
        plan3 = validate_and_freeze(only_recover, insert_launch=True)
        self.assertEqual([q.task for q in plan3.queue], ["recover"])

        # Invalid queue -> raises before any insertion
        invalid = _base_plan([{"item_id": "i1", "task": "dig", "params": {"times": 99}}])
        with self.assertRaises(PlanValidationError) as ctx:
            validate_and_freeze(invalid, insert_launch=True)
        self.assertEqual(ctx.exception.issues[0].path, "queue[0].params.times")

    def test_maze_accepts_individual_areas(self) -> None:
        for area in (0, 11, 58, 59, 199, 200):
            plan = validate_and_freeze(_base_plan([{"item_id": "1", "task": "maze", "params": {"area": area}}]))
            self.assertEqual(plan.queue[0].params["area"], area)

    def test_invalid_ranges_enums_disabled_and_bool_as_int(self) -> None:
        bad_cases = [
            ("empty queue", _base_plan([])),
            ("dig times 0", _base_plan([{"item_id": "1", "task": "dig", "params": {"times": 0}}])),
            ("dig times 4", _base_plan([{"item_id": "1", "task": "dig", "params": {"times": 4}}])),
            ("dig bool as int", _base_plan([{"item_id": "1", "task": "dig", "params": {"max_diamonds": True}}])),
            ("dig neg budget", _base_plan([{"item_id": "1", "task": "dig", "params": {"max_diamonds": -1}}])),
            ("sim main_limit 0", _base_plan([{"item_id": "1", "task": "sim", "params": {"main_limit": 0}}])),
            ("sim main_limit 21", _base_plan([{"item_id": "1", "task": "sim", "params": {"main_limit": 21}}])),
            ("sim bad team", _base_plan([{"item_id": "1", "task": "sim", "params": {"teams": {"bad": "power"}}}])),
            ("quest times 0", _base_plan([{"item_id": "1", "task": "quest", "params": {"times": 0}}])),
            ("quest times -2", _base_plan([{"item_id": "1", "task": "quest", "params": {"times": -2}}])),
            ("maze area 201", _base_plan([{"item_id": "1", "task": "maze", "params": {"area": 201}}])),
            ("maze area negative", _base_plan([{"item_id": "1", "task": "maze", "params": {"area": -1}}])),
            ("maze loop 0", _base_plan([{"item_id": "1", "task": "maze", "params": {"loop": 0}}])),
            ("maze hp 101", _base_plan([{"item_id": "1", "task": "maze", "params": {"hp_threshold": 101}}])),
            ("maze hp -1", _base_plan([{"item_id": "1", "task": "maze", "params": {"hp_threshold": -1}}])),
            ("maze disabled disk", _base_plan([{"item_id": "1", "task": "maze", "params": {"exchange": {"disk": "勇猛"}}}])),
            ("maze disabled unit", _base_plan([{"item_id": "1", "task": "maze", "params": {"exchange": {"unit": "勇猛"}}}])),
            ("launch bad region", _base_plan([{"item_id": "1", "task": "launch", "params": {"region": "server:Mars"}}])),
            ("date times 0", _base_plan([{"item_id": "1", "task": "date", "params": {"times": 0}}])),
            ("date times 6", _base_plan([{"item_id": "1", "task": "date", "params": {"times": 6}}])),
            ("date too many chars", _base_plan([{"item_id": "1", "task": "date", "params": {"characters": ["", "", "", "", "", ""]}}])),
            ("date unknown char", _base_plan([{"item_id": "1", "task": "date", "params": {"characters": ["未知角色"]}}])),
            ("duplicate item_id", _base_plan([{"item_id": "dup", "task": "rank", "params": {}}, {"item_id": "dup", "task": "dig", "params": {}}])),
            ("forbidden account arg", _base_plan([{"item_id": "1", "task": "launch", "params": {}}], account="alice")),
            ("duplicate date char", _base_plan([{"item_id": "1", "task": "date", "params": {"characters": ["鉴纯夏", "鉴纯夏"]}}])),
            ("unknown top field", _base_plan([{"item_id": "1", "task": "rank", "params": {}}], extra_field=1)),
            ("live mode unconfirmed blocked", _base_plan([{"item_id": "1", "task": "rank", "params": {}}], mode="live", case="", device={"serial": "emulator-5554"}, authorization={"confirmed": False})),
            ("live mode missing account_confirmed blocked", _base_plan([{"item_id": "1", "task": "rank", "params": {}}], mode="live", case="", device={"serial": "emulator-5554"}, authorization={"confirmed": True})),
            ("live mode high-risk cap blocked", _base_plan([{"item_id": "1", "task": "dig", "params": {"rapid": True, "max_diamonds": 50}}], mode="live", case="", device={"serial": "emulator-5554"}, authorization={"confirmed": True, "account_confirmed": True, "allowed_tasks": ["dig"], "allowed_capabilities": ["dig.rapid"]})),
        ]
        for label, payload in bad_cases:
            with self.subTest(label=label):
                with self.assertRaises(PlanValidationError):
                    validate_and_freeze(payload)

    def test_live_mode_checks_account_tasks_capabilities_and_auto_launch(self) -> None:
        from dataclasses import replace
        from standalone.games.ggx.catalog import GGX_CATALOG

        live_tasks = tuple(
            replace(t, live_enabled=True, allowed_modes=("replay", "observe", "live"))
            if t.key in ("launch", "dig")
            else t
            for t in GGX_CATALOG.tasks
        )
        live_caps = tuple(
            replace(c, live_enabled=True) if c.key == "dig.rapid" else c
            for c in GGX_CATALOG.capabilities
        )
        live_cat = replace(GGX_CATALOG, tasks=live_tasks, capabilities=live_caps)

        # Missing account_confirmed -> rejected
        with self.assertRaises(PlanValidationError) as ctx:
            validate_and_freeze(
                _base_plan(
                    [{"item_id": "d1", "task": "dig", "params": {"rapid": False}}],
                    mode="live",
                    case="",
                    device={"serial": "emulator-5554"},
                    authorization={"confirmed": True, "account_confirmed": False, "allowed_tasks": ["dig"]},
                ),
                catalog=live_cat,
            )
        self.assertTrue(any(i.path == "authorization.account_confirmed" for i in ctx.exception.issues))

        # Unauthorized task -> rejected
        with self.assertRaises(PlanValidationError) as ctx:
            validate_and_freeze(
                _base_plan(
                    [{"item_id": "d1", "task": "dig", "params": {"rapid": False}}],
                    mode="live",
                    case="",
                    device={"serial": "emulator-5554"},
                    authorization={"confirmed": True, "account_confirmed": True, "allowed_tasks": []},
                ),
                catalog=live_cat,
            )
        self.assertTrue(any(i.code == "unauthorized_task" for i in ctx.exception.issues))

        # Unauthorized high-risk capability -> rejected
        with self.assertRaises(PlanValidationError) as ctx:
            validate_and_freeze(
                _base_plan(
                    [{"item_id": "d1", "task": "dig", "params": {"rapid": True, "max_diamonds": 50}}],
                    mode="live",
                    case="",
                    device={"serial": "emulator-5554"},
                    authorization={"confirmed": True, "account_confirmed": True, "allowed_tasks": ["dig"], "allowed_capabilities": []},
                ),
                catalog=live_cat,
            )
        self.assertTrue(any(i.code == "unauthorized_capability" for i in ctx.exception.issues))

        # insert_launch must not bypass allowed_tasks for launch
        with self.assertRaises(PlanValidationError) as ctx:
            validate_and_freeze(
                _base_plan(
                    [{"item_id": "d1", "task": "dig", "params": {"rapid": False}}],
                    mode="live",
                    case="",
                    device={"serial": "emulator-5554"},
                    authorization={"confirmed": True, "account_confirmed": True, "allowed_tasks": ["dig"]},
                ),
                catalog=live_cat,
                insert_launch=True,
            )
        self.assertTrue(any(i.path == "queue[auto_launch].task" for i in ctx.exception.issues))

        # All authorized -> succeeds
        ok_plan = validate_and_freeze(
            _base_plan(
                [{"item_id": "d1", "task": "dig", "params": {"rapid": True, "max_diamonds": 50}}],
                mode="live",
                case="",
                device={"serial": "emulator-5554"},
                authorization={"confirmed": True, "account_confirmed": True, "allowed_tasks": ["launch", "dig"], "allowed_capabilities": ["dig.rapid"]},
            ),
            catalog=live_cat,
            insert_launch=True,
        )
        self.assertEqual([q.task for q in ok_plan.queue], ["launch", "dig"])

    def test_cli_and_dict_produce_identical_canonical_json(self) -> None:
        raw_from_dict = json.loads(SAMPLE_PLAN_PATH.read_text(encoding="utf-8"))
        raw_from_cli = build_raw_plan_from_cli(
            ["dig", "daily"],
            mode="replay",
            case="dig_then_daily",
            params_by_task={
                "dig": {"rapid": False, "max_diamonds": 0},
                "daily": {"allow_children": []},
            },
        )
        p1 = validate_and_freeze(raw_from_dict)
        p2 = validate_and_freeze(raw_from_cli)
        self.assertEqual(p1.to_json(), p2.to_json())
        self.assertEqual(p1.digest, p2.digest)

        # CLI validate subcommand returns identical canonical JSON
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["validate", "--plan", str(SAMPLE_PLAN_PATH), "--json"])
        self.assertEqual(code, 0)
        cli_json = json.loads(buf.getvalue())
        self.assertEqual(cli_json, p1.to_dict())

    def test_frozen_plan_is_immutable_and_invalid_cli_returns_2(self) -> None:
        raw = json.loads(SAMPLE_PLAN_PATH.read_text(encoding="utf-8"))
        plan = validate_and_freeze(copy.deepcopy(raw))
        with self.assertRaises(TypeError):
            plan.queue[0].params["rapid"] = True  # type: ignore[index]

        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
            json.dump(_base_plan([{"item_id": "1", "task": "rank", "params": {}}, {"item_id": "2", "task": "dig", "params": {"times": 9}}]), tf)
            bad_path = Path(tf.name)
        try:
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                code = cli.main(["validate", "--plan", str(bad_path)])
            self.assertEqual(code, 2)
            self.assertIn("queue[1].params.times", err_buf.getvalue())
        finally:
            bad_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
