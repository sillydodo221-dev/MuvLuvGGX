"""Stage B (B3 & B4) tests: selftest credibility and dry-run isolation."""

import os
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import selftest
from app import cli
from app.runner import Assistant, DeviceEntry, TaskSpec
from muv import env, state, stop
from muv.actions.guard import Supervisor
from muv.device_recovery import ensure_device, restart_game
from muv.dry_run import DryRunBackend
from muv.log import Logger


class CaptureCompatibilityTests(unittest.TestCase):
    def test_gui_default_and_mumu_fast_both_load_the_same_resource(self):
        from maa.define import MaaAdbScreencapMethodEnum as Method

        interface = env.read_json(ROOT / "interface.json")
        controllers = interface["controller"]
        self.assertEqual(controllers[0]["name"], "Adb")
        methods = {item["name"]: item["adb"]["screencap"] for item in controllers}
        self.assertEqual(methods["Adb"], Method.Encode)
        self.assertEqual(methods["MuMuFast"], Method.EmulatorExtras)
        self.assertTrue({"Adb", "MuMuFast"} <= set(interface["resource"][0]["controller"]))

    def test_only_enabled_mumu_plugin_uses_fast_capture(self):
        from maa.define import MaaAdbScreencapMethodEnum as Method

        for plugin, enabled, mask, expect in (
            ("ldplayer", True, 64, Method.Encode),
            ("nox", True, 127, Method.Encode),
            ("mumu", False, 64, Method.Encode),
            ("mumu", True, 2, Method.Encode),
            ("mumu", True, 64, Method.EmulatorExtras),
        ):
            with self.subTest(plugin=plugin, enabled=enabled, mask=mask):
                device = DeviceEntry("2", "adb", "emulator-5556", mask,
                                     config={"extras": {plugin: {"enable": enabled}}})
                self.assertEqual(device.capture_method(), expect)
        self.assertEqual(DeviceEntry("MuMu", "adb", "emulator-5554").capture_method(), Method.Encode)


class FakeSelftestAssistant:
    def __init__(
        self,
        *,
        preview_fn=None,
        capture_fn=None,
        ocr_fn=None,
        agent_fn=None,
    ):
        self.preview_fn = preview_fn or (lambda entry: True)
        self.capture_fn = capture_fn or (lambda: np.zeros((720, 1280, 3), dtype=np.uint8))
        self.ocr_fn = ocr_fn or (lambda image: ["总战力 12345"])
        self.agent_fn = agent_fn or (lambda: (True, "已注册 39 个动作，无点击探针通过"))
        self.stop_event = threading.Event()
        self.stopped = 0
        self.device_ops = []

    def connect(self, device):
        return True

    def preview(self, entry):
        return self.preview_fn(entry)

    def capture_frame(self):
        return self.capture_fn()

    def ocr_sample(self, image):
        return self.ocr_fn(image)

    def check_agent(self):
        return self.agent_fn()

    def stop(self):
        self.stopped += 1
        self.stop_event.set()

    def shutdown(self):
        self.stop()


class SelftestB3Tests(unittest.TestCase):
    def _run_main(self, assistant, *, resource_dir=None, extra_argv=()):
        logger = Logger(echo=False)
        with patch("app.runner.Assistant.select_device", return_value=DeviceEntry("MuMu", "adb", "127.0.0.1:16384")), \
             patch("app.runner.Assistant", return_value=assistant), \
             patch.object(selftest, "LOG", logger), \
             patch.object(selftest.env, "ensure_dirs"), \
             patch.object(selftest.env, "RESOURCE_DIR", resource_dir or env.RESOURCE_DIR):
            return selftest.main(list(extra_argv))

    def test_normal_selftest_exits_zero_with_zero_device_mutations_even_when_optional_missing(self):
        with TemporaryDirectory() as tmp:
            assistant = FakeSelftestAssistant(
                preview_fn=lambda entry: entry != "Flag_MainPage",  # 页面不适用 -> NA
            )
            ok, results = selftest.run_selftest(assistant, resource_dir=Path(tmp), logger=Logger(echo=False))
            self.assertTrue(ok)
            by_cat = {r.category: r for r in results if r.category != "schedule"}
            self.assertEqual(by_cat["screencap"].status, "OK")
            self.assertEqual(by_cat["ocr"].status, "OK")
            self.assertEqual(by_cat["agent"].status, "OK")
            self.assertEqual(by_cat["page"].status, "NA")
            self.assertEqual(by_cat["optional_asset"].status, "WARN")
            self.assertEqual(assistant.device_ops, [])
            self.assertEqual(self._run_main(assistant, resource_dir=Path(tmp)), 0)

    def test_all_entries_miss_fails_with_nonzero_exit(self):
        assistant = FakeSelftestAssistant(preview_fn=lambda entry: False)
        ok, results = selftest.run_selftest(assistant, logger=Logger(echo=False))
        self.assertFalse(ok)
        sched_fails = [r for r in results if r.category == "schedule" and r.status == "FAIL"]
        self.assertEqual(len(sched_fails), len(selftest.ENTRIES))
        self.assertEqual(self._run_main(assistant), 1)

    def test_screencap_failure_and_wrong_size_fail(self):
        for bad_frame in (
            None,
            np.zeros((600, 800, 3), dtype=np.uint8),
            np.zeros((720, 1280), dtype=np.uint8),
            np.zeros((720, 1280, 4), dtype=np.uint8),
        ):
            with self.subTest(bad_frame=None if bad_frame is None else bad_frame.shape):
                assistant = FakeSelftestAssistant(capture_fn=lambda f=bad_frame: f)
                ok, results = selftest.run_selftest(assistant, logger=Logger(echo=False))
                self.assertFalse(ok)
                cap = next(r for r in results if r.category == "screencap")
                self.assertEqual(cap.status, "FAIL")
                self.assertEqual(self._run_main(assistant), 1)

    def test_optional_live_page_timeout_marks_na_without_failing_required_selftest(self):
        assistant_holder = {}

        def slow_page(entry, override=None):
            if entry == "Flag_MainPage":
                assistant_holder["a"].stop_event.wait(2.0)
                return False
            return True

        assistant = FakeSelftestAssistant(preview_fn=slow_page)
        assistant.preview = slow_page
        assistant_holder["a"] = assistant
        ok, results = selftest.run_selftest(assistant, timeout=0.15, logger=Logger(echo=False))
        self.assertTrue(ok)
        page = next(r for r in results if r.category == "page")
        self.assertEqual(page.status, "NA")
        self.assertGreaterEqual(assistant.stopped, 1)

        # Assistant.stop() 同时取消 ocr_sample 使用的辅助 Tasker
        a = Assistant(Logger(echo=False))
        aux = Mock()
        a.tasker = Mock()
        a._aux_tasker = aux
        a.stop()
        a.tasker.post_stop.assert_called_once()
        aux.post_stop.assert_called_once()

    def test_empty_ocr_fails(self):
        assistant = FakeSelftestAssistant(ocr_fn=lambda image: [])
        ok, results = selftest.run_selftest(assistant, logger=Logger(echo=False))
        self.assertFalse(ok)
        ocr = next(r for r in results if r.category == "ocr")
        self.assertEqual(ocr.status, "FAIL")
        self.assertIn("空", ocr.detail)
        self.assertEqual(self._run_main(assistant), 1)

    def test_agent_exception_and_failure_fail(self):
        def boom():
            raise RuntimeError("agent ipc broken")

        for fn in (boom, lambda: (False, "TaskSettings 失败")):
            assistant = FakeSelftestAssistant(agent_fn=fn)
            ok, results = selftest.run_selftest(assistant, logger=Logger(echo=False))
            self.assertFalse(ok)
            ag = next(r for r in results if r.category == "agent")
            self.assertEqual(ag.status, "FAIL")
            self.assertEqual(self._run_main(assistant), 1)

    def test_timeout_stops_active_check_and_leaves_no_lingering_checks(self):
        calls = []
        worker_exited = threading.Event()
        assistant_holder = {}

        def hanging_preview(entry):
            calls.append(entry)
            assistant_holder["a"].stop_event.wait(5.0)
            worker_exited.set()
            return False

        assistant = FakeSelftestAssistant(preview_fn=hanging_preview)
        assistant_holder["a"] = assistant
        ok, results = selftest.run_selftest(assistant, timeout=0.15, logger=Logger(echo=False))
        self.assertFalse(ok)
        self.assertGreaterEqual(assistant.stopped, 1)
        self.assertTrue(worker_exited.wait(1.0), "超时后检查线程应随 stop() 退出而不遗留")
        # 超时后不应再调度后续入口与后续阶段
        self.assertEqual(len(calls), 1)
        self.assertTrue(any(r.status == "FAIL" and "超时" in r.detail for r in results))


class DryRunB4Tests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()

    def test_shop_dry_run_scope_message_is_explicit(self):
        self.assertIn("MAA_MUV_DRY_RUN", env.SHOP_DRY_RUN_SCOPE)
        self.assertIn("迷宫商店", env.SHOP_DRY_RUN_SCOPE)
        self.assertIn("--dry-run", env.SHOP_DRY_RUN_SCOPE)

    def test_global_dry_run_queue_launch_dig_maze_sends_zero_real_device_commands(self):
        real_device_calls = []

        def forbid(*args, **kwargs):
            real_device_calls.append((args, kwargs))
            raise AssertionError("全局预演绝不能调用真实设备或 ADB")

        controller = DryRunBackend(serial="dry-run-test")
        # 模拟 Pipeline / Agent 尝试点击、滑动、输入、启停应用、shell 重启
        self.assertTrue(controller.click(640, 360))
        self.assertTrue(controller.swipe(640, 500, 640, 200, 300))
        self.assertTrue(controller.input_text("secret"))
        self.assertTrue(controller.start_app("pkg/act"))
        self.assertTrue(controller.stop_app("pkg"))
        self.assertEqual(controller.shell("echo maa-ok", 1000), "maa-ok")
        self.assertEqual(controller.shell("am force-stop pkg", 1000), "")
        self.assertEqual(
            [item[0] for item in controller.blocked_actions],
            ["click", "swipe", "input_text", "start_app", "stop_app", "shell"],
        )

        # 通过 CLI --dry-run 跑包含 launch / dig / maze 的完整队列，并触发 device_recovery 与 Supervisor
        submitted = []

        def fake_connect(self_assistant, device, **kwargs):
            self_assistant.device = device
            self_assistant.controller = DryRunBackend(serial=device.address)
            self_assistant.tasker = SimpleNamespace(
                post_task=lambda entry, override=None: (
                    submitted.append(entry),
                    SimpleNamespace(
                        wait=lambda: None,
                        succeeded=True,
                        get=lambda: SimpleNamespace(
                            nodes=[SimpleNamespace(name="Launch_IdentityVerified", completed=True)]
                            if entry == "Game_Launch" else [SimpleNamespace(name=entry, completed=True)]
                        ),
                    ),
                )[1],
                post_stop=lambda: None,
            )
            self_assistant.connected = True
            return True

        with patch.dict(os.environ, {"MAA_MUV_GLOBAL_DRY_RUN": "1"}), \
             patch("muv.adb.run", side_effect=forbid), \
             patch("muv.adb.connect", side_effect=forbid), \
             patch("muv.adb.start_emulator", side_effect=forbid), \
             patch.object(Assistant, "connect", fake_connect), \
             patch.object(Assistant, "shutdown"), \
             patch("app.cli.env.ensure_dirs"), \
             patch("app.cli.LOG.bind_file"), \
             patch("app.cli.setup_message", return_value=""):
            rc = cli.main(["--dry-run", "launch", "dig", "maze"])
            self.assertEqual(rc, 0)
            self.assertEqual(submitted, ["Game_Launch", "Dig_Claim", "Maze_Task"])

            # 验证后台守护与设备恢复在全局预演下也绝不向真实设备发指令
            fake_game = SimpleNamespace(
                controller=controller,
                settings=SimpleNamespace(package_name=lambda: "pkg", activity_name=lambda: "pkg/act", emulator="mumu"),
                log=Logger(echo=False).tagged("DryTest"),
                shell=forbid,
                device_alive=lambda: False,
            )
            restart_game(fake_game, wait=0)
            self.assertTrue(ensure_device(fake_game, timeout=1))
            sup = Supervisor()
            state.put("device_binding", ("real-adb.exe", "REAL-DEVICE"))
            sup._relaunch("launcher")
            sup._restart_frozen_game()
            self.assertFalse(sup._ensure_device())

        self.assertEqual(real_device_calls, [])

    def test_global_dry_run_env_blocks_device_writes_on_real_controller_and_home_frame_is_valid(self):
        from muv.device import Device
        from muv.dry_run import default_home_frame

        frame = default_home_frame()
        self.assertEqual(frame.shape, (720, 1280, 3))
        self.assertFalse(Device.is_blank(frame))

        real_ctrl = SimpleNamespace(
            info={"adb_path": "D:/MuMuPlayer/nx_main/adb.exe", "adb_serial": "emulator-5554"},
            post_click=Mock(),
            post_swipe=Mock(),
            post_input_text=Mock(),
            post_shell=Mock(),
        )
        dev = Device.__new__(Device)
        dev.controller = real_ctrl
        dev.log = Logger(echo=False).tagged("DryDev")
        with patch.dict(os.environ, {"MAA_MUV_GLOBAL_DRY_RUN": "1"}):
            dev.tap(100, 200, 0)
            dev.swipe(10, 20, 30, 40, 100)
            dev.input_text("secret")
            dev.shell("am force-stop pkg")
        real_ctrl.post_click.assert_not_called()
        real_ctrl.post_swipe.assert_not_called()
        real_ctrl.post_input_text.assert_not_called()
        real_ctrl.post_shell.assert_not_called()

    def test_missing_template_overrides_disables_absent_templates_and_clears_when_present(self):
        from tempfile import TemporaryDirectory
        from muv.local_assets import TEMPLATES, missing_template_overrides

        with TemporaryDirectory() as tmp:
            res = Path(tmp) / "resource"
            res.mkdir(parents=True)
            overrides = missing_template_overrides(res)
            self.assertEqual(set(overrides.keys()), {"Dig_Cart", "Rank_Entry", "Home_TopButton", "Sim_ResultVictory"})
            self.assertFalse(overrides["Rank_Entry"]["enabled"])
            self.assertFalse(overrides["Home_TopButton"]["enabled"])

            for rel in TEMPLATES:
                p = res / "image" / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"PNG")
            self.assertEqual(missing_template_overrides(res), {})

    def test_cli_dry_run_override_bounds_business_tasks_and_keeps_launch_recover(self):
        from muv.dry_run import cli_dry_run_override

        launch_ov = cli_dry_run_override("launch", "Game_Launch", {"Launch_Kill": {"action": "DoNothing"}})
        self.assertEqual(launch_ov["Launch_Kill"]["post_delay"], 0)
        self.assertEqual(launch_ov["Launch_Start"]["post_delay"], 0)
        self.assertEqual(launch_ov["Launch_Boot"]["post_delay"], 0)

        rec_base = {"Game_Recover": {"custom_action_param": {"mode": "restart", "timeout": 180}}}
        self.assertEqual(cli_dry_run_override("recover", "Game_Recover", rec_base), rec_base)

        dig_ov = cli_dry_run_override("dig", "Dig_Claim", {"Dig_Settings_Count": {"custom_action_param": {"value": 1}}})
        self.assertEqual(dig_ov["Dig_Claim"]["next"], ["Flag_MainPage"])
        self.assertEqual(dig_ov["Dig_Claim"]["on_error"], [])
        self.assertEqual(dig_ov["Flag_MainPage"]["next"], [])
        self.assertIn("Dig_Settings_Count", dig_ov)


if __name__ == "__main__":
    unittest.main()
