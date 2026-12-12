"""断线 / 连接超时 / 加载转圈 / 画面卡死 直接重启恢复的单元测试（无需连接模拟器）。"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muv import env, stop
from muv.device import Box, CaptureError, Device
from muv.health import (
    LoadingWatch,
    StuckWatch,
    is_network_or_internal_error,
    loading_screen,
)
from muv.maze import Maze
from muv.recover import recover_to_main


class FakeDevice:
    """可编程假设备：按帧返回 (image, texts)，记录重启 / 点击 / shell 调用。"""

    def __init__(self, frames, foreground="mCurrentFocus=Window{com.erolabs.kms.muvluvgg}"):
        self.frames = list(frames)
        self.index = 0
        self.restarts = 0
        self.taps = []
        self.shells = []
        self._fg = foreground
        self.settings = SimpleNamespace(
            package_name=lambda: "com.erolabs.kms.muvluvgg",
            activity_name=lambda: "com.erolabs.kms.muvluvgg/com.kms.muvluv.UnityPlayerActivityOverride",
        )
        self.context = SimpleNamespace(run_recognition=lambda *a, **kw: SimpleNamespace(hit=False))

    def _cur(self):
        i = min(self.index, len(self.frames) - 1)
        return self.frames[i]

    def shot(self):
        frame = self._cur()
        self.index += 1
        if frame == "CAPTURE_ERROR":
            raise CaptureError("mock adb drop")
        return frame[0]

    def ocr(self, image=None, roi=None, entry="_OCRScan", dismiss_popups=True):
        i = min(max(0, self.index - 1), len(self.frames) - 1)
        frame = self.frames[i]
        return [] if frame == "CAPTURE_ERROR" else frame[1]

    def is_blank(self, image):
        return Device.is_blank(image)

    def dismiss_popup(self, image):
        return False

    def has(self, texts, *keywords):
        return Device.has(texts, *keywords)

    def find(self, texts, *keywords):
        return Device.find(texts, *keywords)

    def texts(self, texts):
        return Device.texts(texts)

    def on_main_page(self, texts):
        return Device.on_main_page(self, texts)

    def home_menu_open(self, texts):
        return Device.home_menu_open(texts)

    def on_title(self, texts=None, image=None):
        return Device.on_title(self, texts, image)

    def title_ratio(self, image):
        return Device.title_ratio(image)

    def title_enter(self, texts=None, delay=5.0):
        self.taps.append((640, 628))
        return True

    def tap(self, x, y, delay=0.6):
        self.taps.append((x, y))

    def tap_text(self, texts, *keywords, delay=0.6):
        box = self.find(texts, *keywords)
        if box is None:
            return False
        self.taps.append(box.center())
        return True

    def shell(self, cmd, timeout=20000):
        self.shells.append(cmd)

    def foreground(self):
        return self._fg

    def ensure_device(self, timeout=90):
        return True

    def restart_game(self, wait=25):
        self.restarts += 1


def _colored_img():
    # 类似截图里的绿色森林过场：非白屏，颜色丰富
    img = np.zeros((720, 1280, 3), dtype=np.uint8)
    img[:, :, 1] = 110
    img[:, :, 0] = 40
    return img


def _home_texts():
    return [(w, Box([100, 100, 60, 30])) for w in ("首页", "社团", "剧情", "关卡", "学员", "总战力", "礼物")]


class RecoverTests(unittest.TestCase):
    def setUp(self):
        self.saved_stop = dict(stop._STATE)
        stop.reset_stop()
        stop.bind_context(None)

    def tearDown(self):
        stop._STATE.update(self.saved_stop)

    def test_health_detection(self):
        self.assertTrue(is_network_or_internal_error([("网络连接错误，请重试", Box([0, 0, 10, 10]))]))
        self.assertTrue(is_network_or_internal_error([("连接超时", Box([0, 0, 10, 10]))]))
        self.assertTrue(is_network_or_internal_error([("Cannot access a closed Stream", Box([0, 0, 10, 10]))]))
        self.assertFalse(is_network_or_internal_error(_home_texts()))

        # 只有水印或无文字的过场画面应被判为 loading
        self.assertTrue(loading_screen([]))
        self.assertTrue(loading_screen([("EROLABS", Box([1200, 680, 60, 20]))]))
        self.assertTrue(loading_screen([("NOW LOADING", Box([1000, 650, 120, 30]))]))
        self.assertTrue(loading_screen([("通信中...", Box([600, 350, 80, 30]))]))
        self.assertFalse(loading_screen(_home_texts()))

    def test_network_timeout_popup_restarts_directly(self):
        img = _colored_img()
        net_texts = [
            ("连接超时", Box([500, 300, 200, 40])),
            ("重新连接", Box([600, 500, 120, 40])),
        ]
        # 第 1 帧命中连接超时弹窗 → 直接重启 → 后续两帧确认首页
        game = FakeDevice([
            (img, net_texts),
            (img, _home_texts()),
            (img, _home_texts()),
        ])
        with mock.patch("muv.recover.sleep", lambda s: None):
            ok = recover_to_main(game, timeout=60, allow_restart=True)
        self.assertTrue(ok)
        self.assertEqual(game.restarts, 1)
        self.assertEqual(game.taps, [], "允许重启时不应该再浪费时间点重新连接按钮")

    def test_colored_spinning_loading_restarts_after_timeout(self):
        img = _colored_img()
        # 持续转圈过场（非白屏、无有效文字），模拟截图场景
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(sec):
            clock[0] += sec

        frames = [(img, [("EROLABS", Box([1200, 680, 50, 20]))])] * 22 + [
            (img, _home_texts()),
            (img, _home_texts()),
        ]
        game = FakeDevice(frames)
        with mock.patch("muv.recover.time.monotonic", fake_monotonic), \
             mock.patch("muv.health.time.monotonic", fake_monotonic), \
             mock.patch("muv.recover.sleep", fake_sleep):
            ok = recover_to_main(game, timeout=120, allow_restart=True)
        self.assertTrue(ok)
        self.assertEqual(game.restarts, 1)

    def test_frozen_non_loading_screen_restarts_instead_of_looping(self):
        img = _colored_img()
        frozen_texts = [
            (f"冻结文本{i}", Box([100 + i * 50, 200, 80, 30])) for i in range(8)
        ]
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(sec):
            clock[0] += sec

        # 前 25 帧完全冻结（点击与返回键都无效），重启后进入首页
        frames = [(img, frozen_texts)] * 25 + [
            (img, _home_texts()),
            (img, _home_texts()),
        ]
        game = FakeDevice(frames)
        # 每次 tap / shell 推进 1.5s 模拟真实耗时
        orig_tap = game.tap
        orig_shell = game.shell
        game.tap = lambda x, y, d=0.6: (orig_tap(x, y, d), fake_sleep(max(1.2, d)))
        game.shell = lambda cmd, t=20000: (orig_shell(cmd, t), fake_sleep(1.0))

        with mock.patch("muv.recover.time.monotonic", fake_monotonic), \
             mock.patch("muv.health.time.monotonic", fake_monotonic), \
             mock.patch("muv.recover.sleep", fake_sleep):
            ok = recover_to_main(game, timeout=120, allow_restart=True)
        self.assertTrue(ok)
        self.assertEqual(game.restarts, 1)

    def test_maze_step_stalls_on_colored_loading_across_ticks(self):
        img = _colored_img()
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(sec):
            clock[0] += sec

        game = FakeDevice([(img, [])] * 20)
        maze = Maze(game)
        with mock.patch("muv.health.time.monotonic", fake_monotonic), \
             mock.patch("muv.maze.sleep", fake_sleep):
            results = []
            for _ in range(16):
                res = maze.step()
                results.append(res)
                if res == "stalled":
                    break
        self.assertEqual(results[-1], "stalled")
        self.assertGreaterEqual(clock[0], 25.0)

    def test_pipeline_popup_network_error_and_resume_nodes_exist(self):
        popup = env.read_json(env.PIPELINE_DIR / "popup.json")
        common = env.read_json(env.PIPELINE_DIR / "common.json")
        self.assertIn("Popup_NetworkError", popup["Popup_Interrupt"]["any_of"])
        self.assertEqual(common["Common_Back"]["custom_action"], "SafeBack")
        for name in (
            "Resume_Dig", "Resume_Activity", "Resume_Enhance", "Resume_Sim",
            "Resume_Quest", "Resume_Rank", "Resume_Group", "Resume_Date",
            "Resume_Maze", "Resume_Exercise", "Resume_Daily",
        ):
            self.assertIn(name, common)

    def test_safe_back_refuses_to_click_desktop(self):
        from muv.actions.recover_actions import SafeBack

        clicks = []
        fake_game = SimpleNamespace(
            game_running=lambda: False,
            back=lambda d=0.9: clicks.append(d),
        )
        ctx = SimpleNamespace(tasker=SimpleNamespace(stopping=False))
        argv = SimpleNamespace(task_detail=SimpleNamespace(task_id=99))
        with mock.patch("muv.actions.recover_actions.Device", return_value=fake_game):
            self.assertFalse(SafeBack().run(ctx, argv))
        self.assertEqual(clicks, [])

        fake_game.game_running = lambda: True
        with mock.patch("muv.actions.recover_actions.Device", return_value=fake_game):
            self.assertTrue(SafeBack().run(ctx, argv))
        self.assertEqual(len(clicks), 1)

    def test_supervisor_restarts_after_60s_frozen_screen(self):
        from muv.actions.guard import Supervisor

        sup = Supervisor()
        clock = [100.0]
        static_fp = np.full((36, 64), 80.0, dtype=np.float32)
        moving_fp = np.full((36, 64), 140.0, dtype=np.float32)
        restarts = []

        sup._restart_frozen_game = lambda timeout=60.0: restarts.append(clock[0])

        with mock.patch("muv.actions.guard.time.monotonic", lambda: clock[0]):
            # 画面有变化时不会触发重启
            sup._capture_fingerprint = lambda: static_fp
            sup._check_screen_freeze()
            clock[0] += 30.0
            sup._capture_fingerprint = lambda: moving_fp
            sup._check_screen_freeze()
            clock[0] += 40.0
            sup._check_screen_freeze()
            self.assertEqual(restarts, [])

            # 连续静止满 60 秒触发直接重启
            clock[0] += 25.0
            sup._check_screen_freeze()
            self.assertEqual(len(restarts), 1)

    def test_wait_mode_timeout_in_recover_to_main_never_restarts_game(self):
        img = _colored_img()
        clock = [0.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(sec):
            clock[0] += sec

        net_texts = [("连接超时", Box([500, 300, 200, 40])), ("重新连接", Box([600, 500, 120, 40]))]
        game = FakeDevice([(img, net_texts)] * 30)
        with mock.patch("muv.recover.time.monotonic", fake_monotonic), \
             mock.patch("muv.health.time.monotonic", fake_monotonic), \
             mock.patch("muv.recover.sleep", fake_sleep):
            ok = recover_to_main(game, timeout=20, allow_restart=False)
        self.assertFalse(ok)
        self.assertEqual(game.restarts, 0)

    def test_scheduler_recovery_failure_submits_once_and_records_node_and_cli_wait_override(self):
        from app import cli
        from app.runner import Assistant, TaskSpec
        from muv.log import Logger

        a = Assistant(Logger(echo=False))
        resume_fail = SimpleNamespace(name="Resume_Dig", action=SimpleNamespace(success=False))
        a.tasker = SimpleNamespace(
            post_task=mock.Mock(return_value=SimpleNamespace(
                wait=lambda: None, succeeded=True, get=lambda: SimpleNamespace(nodes=[resume_fail]),
            ))
        )
        with mock.patch.object(a, "recover") as rec:
            results = a.run_tasks([TaskSpec("Dig_Claim", "dig"), TaskSpec("Sim_Run", "sim")])
        a.tasker.post_task.assert_called_once()
        rec.assert_not_called()
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].ok)
        self.assertTrue(results[0].recovery_failed)
        self.assertIn("Resume_Dig", results[0].error)

        # CLI launch 与 recover 均透传 --recover-mode wait（不杀进程/不重启）
        args = cli.build_parser().parse_args(["launch", "--recover-mode", "wait"])
        ov_launch = cli.override_for("launch", args)
        self.assertEqual(ov_launch["Launch_Kill"]["action"], "DoNothing")
        self.assertEqual(ov_launch["Launch_Start"]["action"], "DoNothing")
        self.assertEqual(ov_launch["Launch_Restart"]["custom_action"], "ResumeLaunch")
        ov_recover = cli.override_for("recover", args)
        self.assertEqual(ov_recover["Game_Recover"]["custom_action_param"]["mode"], "wait")


if __name__ == "__main__":
    unittest.main()
