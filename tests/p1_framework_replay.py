"""P1 native MaaFramework replay tests (separate process from Agent-side unit tests).

Verifies:
- B3: real PP-OCRv4 known-sample OCR + click-free Agent IPC probe via Assistant
- B4: real Global Dry-Run queue (Game_Launch / Dig_Claim / Maze_Task) through DryRunController with 0 real ADB ops
- C3: local-ROI-first + full-screen fallback recognition and missing-optional-template safety
"""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))

from maa.toolkit import Toolkit

Toolkit.init_option(str(ROOT))

import c1_replay_bench
import selftest
from app.runner import Assistant, DeviceEntry, TaskSpec
from muv import env
from muv.local_assets import setup_message
from muv.log import Logger


class P1FrameworkReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if error := setup_message(env.RESOURCE_DIR):
            raise unittest.SkipTest(error)

    def test_b3_native_sample_ocr_and_click_free_agent_probe(self):
        a = Assistant(Logger(echo=False), global_dry_run=True)
        self.addCleanup(a.shutdown)
        sample_img, expected = selftest.build_ocr_sample_image()
        self.assertTrue(a.connect(DeviceEntry("DryRun", "dry-run-adb", "p1-b3"), dry_run_frames=lambda: sample_img))
        self.assertEqual(a.controller.blocked_actions, [])

        # 1) 真实截帧尺寸校验
        cap_res, timed_out = selftest.check_screencap(a)
        self.assertFalse(timed_out)
        self.assertEqual(cap_res.status, "OK")
        self.assertEqual(cap_res.detail, "1280×720")

        # 2) 真实 PP-OCRv4 已知样本识别
        ocr_res, timed_out = selftest.check_ocr(a)
        self.assertFalse(timed_out)
        self.assertEqual(ocr_res.status, "OK", ocr_res.detail)
        for token in expected:
            self.assertIn(token, ocr_res.detail.replace(" ", ""))

        # 3) 真实 Agent IPC 无点击探针
        agent_res, timed_out = selftest.check_agent(a)
        self.assertFalse(timed_out)
        self.assertEqual(agent_res.status, "OK", agent_res.detail)

        # 全程 0 次真实或模拟写入操作
        self.assertEqual(a.controller.blocked_actions, [])

    def test_b4_native_global_dry_run_isolates_launch_dig_maze_queue(self):
        from muv.dry_run import default_home_frame

        real_adb_calls = []

        def forbid_adb(*args, **kwargs):
            real_adb_calls.append((args, kwargs))
            raise AssertionError("全局预演绝不能调用真实 ADB")

        a = Assistant(Logger(echo=False), global_dry_run=True)
        self.addCleanup(a.shutdown)
        home_frame = default_home_frame()
        with patch.dict(os.environ, {"MAA_MUV_GLOBAL_DRY_RUN": "1"}), \
             patch("muv.adb.run", side_effect=forbid_adb), \
             patch("muv.adb.connect", side_effect=forbid_adb), \
             patch("muv.adb.start_emulator", side_effect=forbid_adb):
            self.assertTrue(a.connect(DeviceEntry("DryRun", "dry-run-adb", "p1-b4"), dry_run_frames=lambda: home_frame))
            specs = [
                # 不覆盖 Launch_Main / Launch_Boot：真实 PP-OCRv4 在默认合成首页帧上直接识别「总战力」并走完身份校验
                TaskSpec("Game_Launch", "launch", {
                    "Launch_Kill": {"post_delay": 0}, "Launch_Start": {"post_delay": 0},
                    "Launch_Boot": {"post_delay": 0},
                }),
                TaskSpec("Dig_Claim", "dig", {
                    "Dig_Claim": {"action": "DoNothing", "next": ["Dig_ClosePanel"]},
                    "Dig_ClosePanel": {"recognition": "DirectHit", "post_delay": 0, "next": []},
                }),
                TaskSpec("Maze_Task", "maze", {
                    "Maze_Task": {"action": "Click", "target": [640, 360], "post_delay": 0, "next": []},
                }),
            ]
            results = a.run_tasks(specs, auto_recover=False)
            self.assertTrue(all(r.ok for r in results), [r.summary() for r in results])
            self.assertIn("Launch_Main", results[0].nodes)
            self.assertIn("Launch_IdentityVerified", results[0].nodes)
            # Pipeline 发出的 stop_app / start_app / click 均被隔离控制器拦截，真实设备 0 操作
            kinds = [item[0] for item in a.controller.blocked_actions]
            self.assertIn("stop_app", kinds)
            self.assertIn("start_app", kinds)
            self.assertIn("click", kinds)
        self.assertEqual(real_adb_calls, [])

    def test_c3_local_roi_fallback_and_unknown_victory_never_false_positives(self):
        # 1) C1/C3 基准验证：所有节点 0 漏识别、0 误判，且命中与未命中均提速
        bench = c1_replay_bench.run_native_ocr_benchmark(repeats=2)
        self.assertEqual(bench["before_misses"], 0)
        self.assertEqual(bench["after_misses"], 0)
        self.assertEqual(bench["false_positives"], 0)
        self.assertGreater(bench["speedup"], 1.0)
        self.assertGreater(bench["miss_speedup"], 1.0)

        # 2) 小区域漏读（故意把文本放在局部 ROI 之外的画面下方）时，Flag_MainPage 仍通过全屏复核命中
        shifted_img = c1_replay_bench._render_scene([((200, 520), "总战力 99999", 36)])
        a = Assistant(Logger(echo=False), global_dry_run=True)
        self.addCleanup(a.shutdown)
        self.assertTrue(a.connect(DeviceEntry("DryRun", "dry-run-adb", "p1-c3"), dry_run_frames=lambda: shifted_img))
        self.assertTrue(a.preview("Flag_MainPage"), "局部 ROI 外文本应由全屏复核命中")

        # 3) 主线详情页左上角含「主线关卡」绝不能误命中 Activity_OnLevel 或 Rank_OnLevelPage
        detail_img = c1_replay_bench._render_scene([((40, 20), "主线关卡", 30), ((1100, 650), "开始关卡", 30)])
        a.controller._backend._frame_provider = lambda: detail_img
        self.assertFalse(a.preview("Activity_OnLevel"), "详情页左上「主线关卡」绝不能误判为关卡列表")
        self.assertFalse(a.preview("Rank_OnLevelPage"), "详情页左上「主线关卡」绝不能误判为排行榜关卡列表")

        # 4) 仅含「战斗报告」（无 VICTORY 且模板未命中）绝不能误判为 Sim_ResultVictory
        unknown_img = c1_replay_bench._render_scene([((80, 640), "战斗报告", 32)])
        a.controller._backend._frame_provider = lambda: unknown_img
        self.assertFalse(a.preview("Sim_ResultVictory"), "未知结算画面绝不能误判为胜利")


if __name__ == "__main__":
    unittest.main(verbosity=2)
