"""Tests for H05 home classifier and HOME-01..HOME-05 replay scenarios."""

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
from standalone.adapters.vision.types import Box, TemplateMatch, TextMatch
from standalone.contracts import TaskStatus
from standalone.engine.steps import CancelToken
from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE, FrameObservation, classify_frame
from standalone.games.ggx.pages.return_home import _level_list_frame, run_builtin_home_case, run_return_home


class ReturnHomeTests(unittest.TestCase):
    def test_builtin_home_01_through_05_pass(self) -> None:
        for cid in ("HOME-01", "HOME-02", "HOME-03", "HOME-04", "HOME-05"):
            with self.subTest(case=cid):
                res = run_builtin_home_case(cid)
                self.assertTrue(res["ok"], f"{cid} failed: {res.get('failures')}")

    def test_home_03_all_distractors_zero_writes(self) -> None:
        distractors = [
            ("popup_flag", FrameObservation(1, "DEV-A", DEFAULT_GAME_PACKAGE, is_popup=True)),
            ("blank", FrameObservation(1, "DEV-A", DEFAULT_GAME_PACKAGE, is_blank=True)),
            ("menu_open", FrameObservation(1, "DEV-A", DEFAULT_GAME_PACKAGE, texts=(TextMatch("各项设置", Box(100, 100, 80, 24), 0.99), TextMatch("返回标题界面", Box(100, 200, 80, 24), 0.99)))),
            ("network_error", FrameObservation(1, "DEV-A", DEFAULT_GAME_PACKAGE, texts=(TextMatch("网络连接失败", Box(500, 300, 200, 32), 0.99),))),
            ("loading", FrameObservation(1, "DEV-A", DEFAULT_GAME_PACKAGE, texts=(TextMatch("NOW LOADING", Box(500, 600, 200, 32), 0.99),))),
            ("login_title", FrameObservation(1, "DEV-A", DEFAULT_GAME_PACKAGE, texts=(TextMatch("TOUCH TO START", Box(500, 600, 200, 32), 0.99),))),
            ("missing_template", _level_list_frame(1, template_available=False)),
            ("home_rule_conflict", FrameObservation(1, "DEV-A", DEFAULT_GAME_PACKAGE, texts=(TextMatch("总战力 1", Box(100, 20, 80, 24), 0.99), TextMatch("首页", Box(430, 660, 60, 24), 0.99), TextMatch("任务", Box(1180, 200, 60, 24), 0.99)))),
        ]
        for name, frame in distractors:
            with self.subTest(distractor=name):
                res = run_return_home(case_id=f"HOME-03-{name}", observe_fn=lambda f=frame: f, expected_serial="DEV-A")
                self.assertEqual(res["writes"], 0, f"{name} must emit 0 writes")
                self.assertEqual(res["status"], TaskStatus.BLOCKED.value)

    def test_home_04_recheck_device_change_button_gone_and_cancel(self) -> None:
        # Device changed
        res_dev = run_return_home(
            case_id="HOME-04-dev",
            observe_fn=lambda: _level_list_frame(1),
            recheck_fn=lambda: _level_list_frame(2, serial="DEV-B"),
            expected_serial="DEV-A",
        )
        self.assertEqual(res_dev["writes"], 0)
        self.assertEqual(res_dev["status"], TaskStatus.BLOCKED.value)

        # Button disappeared
        res_btn = run_return_home(
            case_id="HOME-04-btn",
            observe_fn=lambda: _level_list_frame(1),
            recheck_fn=lambda: _level_list_frame(2, with_nav_match=False),
            expected_serial="DEV-A",
        )
        self.assertEqual(res_btn["writes"], 0)
        self.assertEqual(res_btn["status"], TaskStatus.BLOCKED.value)

        # Cancel right during recheck
        tok = CancelToken()

        def _recheck_and_cancel():
            tok.cancel("stop_during_recheck")
            return _level_list_frame(2)

        res_cancel = run_return_home(
            case_id="HOME-04-cancel",
            observe_fn=lambda: _level_list_frame(1),
            recheck_fn=_recheck_and_cancel,
            expected_serial="DEV-A",
            cancel_token=tok,
        )
        self.assertEqual(res_cancel["writes"], 0)
        self.assertEqual(res_cancel["status"], TaskStatus.STOPPED.value)

    def test_cli_replay_home_02_outputs_frame_decisions(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(["replay", "--case", "HOME-02", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["writes"], 1)
        self.assertTrue(len(payload["decisions"]) >= 3)
        self.assertTrue(any(d.get("phase") == "pre_tap_recheck" for d in payload["decisions"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
