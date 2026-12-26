"""Snapshot and contract tests for the standalone GGX task catalog."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone import cli
from standalone.games.ggx.catalog import GGX_CATALOG


class CatalogTests(unittest.TestCase):
    def test_14_unique_task_keys_and_recovery_flag(self) -> None:
        keys = [t.key for t in GGX_CATALOG.tasks]
        self.assertEqual(len(keys), 14)
        self.assertEqual(len(set(keys)), 14)
        expected = {
            "launch",
            "recover",
            "rank",
            "dig",
            "activity",
            "enhance",
            "exercise",
            "group",
            "quest",
            "sim",
            "daily",
            "date",
            "maze",
            "event",
        }
        self.assertEqual(set(keys), expected)
        recovery_tasks = [t.key for t in GGX_CATALOG.tasks if t.is_recovery]
        self.assertEqual(recovery_tasks, ["recover"])

    def test_high_risk_capabilities_disabled_initially(self) -> None:
        from standalone.games.ggx.registry import GGX_REGISTRY

        for task in GGX_CATALOG.tasks:
            if task.live_enabled:
                self.assertIn("live", task.allowed_modes, f"{task.key} live_enabled requires 'live' in allowed_modes")
                reg = GGX_REGISTRY.get(task.key)
                self.assertIsNotNone(reg, f"{task.key} must be registered")
                self.assertIn("live", reg.modes_supported, f"{task.key} registry must support live")
        for cap in GGX_CATALOG.capabilities:
            self.assertEqual(cap.live_enabled, cap.key == "daily.allow_children", cap.key)
        disk = GGX_CATALOG.get_capability("maze.exchange.disk")
        unit = GGX_CATALOG.get_capability("maze.exchange.unit")
        self.assertIsNotNone(disk)
        self.assertIsNotNone(unit)
        self.assertTrue(disk.disabled)
        self.assertTrue(unit.disabled)

    def test_44_legacy_options_mapped_with_286_cases(self) -> None:
        mapping = GGX_CATALOG.legacy_option_map
        self.assertEqual(len(mapping), 44)
        self.assertEqual([m.index for m in mapping], list(range(1, 45)))
        self.assertEqual(sum(m.legacy_cases_count for m in mapping), 286)
        valid_tasks = {t.key for t in GGX_CATALOG.tasks}
        for item in mapping:
            self.assertIn(item.target_task, valid_tasks)
            self.assertIn(item.disposition, ("mapped", "merged", "disabled"))
            self.assertTrue(item.target_field.startswith(f"{item.target_task}."))

    def test_label_changes_do_not_change_keys(self) -> None:
        task_keys_before = [t.key for t in GGX_CATALOG.tasks]
        param_keys_before = {t.key: [p.name for p in t.params] for t in GGX_CATALOG.tasks}
        alt_strings = {k: f"ALT:{v}" for k, v in GGX_CATALOG.strings.items()}
        self.assertNotEqual(
            GGX_CATALOG.text("task.dig.label"),
            GGX_CATALOG.text("task.dig.label", strings=alt_strings),
        )
        self.assertEqual([t.key for t in GGX_CATALOG.tasks], task_keys_before)
        self.assertEqual(
            {t.key: [p.name for p in t.params] for t in GGX_CATALOG.tasks},
            param_keys_before,
        )

    def test_presets_do_not_grant_live_mode(self) -> None:
        preset_keys = [p.key for p in GGX_CATALOG.presets]
        self.assertEqual(
            preset_keys,
            ["launch_replay", "daily_harvest", "maze_farm", "legacy_cli_daily"],
        )
        for preset in GGX_CATALOG.presets:
            self.assertEqual(preset.mode, "replay")

    def test_all_presets_validate_against_plan_schema(self) -> None:
        from standalone.plan import validate_and_freeze

        for preset in GGX_CATALOG.presets:
            with self.subTest(preset=preset.key):
                raw = {
                    "schema": 1,
                    "mode": preset.mode,
                    "case": f"preset_{preset.key}",
                    "recovery": {"mode": "wait", "max_retries": 2, "timeout_s": 180},
                    "queue": [dict(item) for item in preset.queue],
                }
                plan = validate_and_freeze(raw, catalog=GGX_CATALOG)
                self.assertEqual(len(plan.queue), len(preset.queue))

    def test_cli_catalog_json_output(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["catalog", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["game_id"], "ggx")
        self.assertEqual(len(payload["tasks"]), 14)
        self.assertEqual(len(payload["legacy_option_map"]), 44)


if __name__ == "__main__":
    unittest.main(verbosity=2)
