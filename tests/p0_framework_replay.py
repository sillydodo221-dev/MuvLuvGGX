"""Run native MaaFramework tests in a process separate from Agent-side unit tests."""

import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

import numpy as np
from maa.controller import CustomController
from maa.custom_action import CustomAction
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Use the real framework in this process. Register selected Agent actions as
# in-process callbacks for replay. The Agent IPC test starts the actual child.
Toolkit.init_option(str(ROOT))


class ReplayRegistry:
    @staticmethod
    def custom_action(_name):
        return lambda action: action


server_module = ModuleType("maa.agent.agent_server")
server_module.AgentServer = ReplayRegistry
sys.modules[server_module.__name__] = server_module

from app.runner import Assistant, TaskSpec
from muv import env, state, stop
from muv.actions import REGISTERED, register_all
from muv.device import Box, Device
from muv.local_assets import setup_message
from muv.log import Logger
from muv.params import resolve_maze_params
from muv.sim import resolve_selection
from muv.spending import operation_id


def word(text, x=400, y=250):
    return text, Box([x, y, 100, 24])


def session():
    return Assistant(Logger(echo=True))


class ReplayController(CustomController):
    def __init__(self):
        super().__init__()
        self.actions = []

    def connect(self):
        return True

    def request_uuid(self):
        return "p0-replay"

    def get_custom_info(self):
        return {"adb_path": "replay-only-adb.exe", "adb_serial": "REPLAY-A"}

    def get_features(self):
        return 0

    def start_app(self, intent):
        self.actions.append(("start", intent))
        return True

    def stop_app(self, intent):
        self.actions.append(("stop", intent))
        return True

    def screencap(self):
        return np.zeros((720, 1280, 3), dtype=np.uint8)

    def click(self, x, y):
        self.actions.append(("click", x, y))
        return True

    def shell(self, cmd, timeout):
        if cmd == "echo maa-ok":
            return "maa-ok"
        if "mCurrentFocus" in cmd:
            return "mCurrentFocus com.erolabs.kms.muvluvgg/Main"
        self.actions.append(("shell", cmd))
        return None

    def swipe(self, *args):
        return False

    touch_down = touch_move = touch_up = click_key = input_text = key_down = key_up = swipe


class P0FrameworkReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if error := setup_message(env.RESOURCE_DIR):
            raise unittest.SkipTest(error)
        register_all()

    def setUp(self):
        stop.reset_stop()
        patcher = patch.dict(state.GUARD, {"device_binding": None, "identity_pending": None,
                                         "recovery_failed": False, "paused": False})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.controller = ReplayController()
        self.assertTrue(self.controller.post_connection().wait().succeeded)
        self.resource = Resource()
        self.assertTrue(self.resource.post_bundle(str(env.RESOURCE_DIR)).wait().succeeded)

    def bind(self):
        tasker = Tasker()
        self.assertTrue(tasker.bind(self.resource, self.controller))
        return tasker

    def _launch_at_title(self, destination):
        for name in ("LaunchCheck", "RegionVerify", "LaunchRegionCheck", "LaunchVerified"):
            self.assertTrue(self.resource.register_custom_action(name, REGISTERED[name]()))
        self.resource.override_pipeline({
            "Popup_Interrupt": {"enabled": False}, "Popup_Close": {"enabled": False},
            "Popup_CloseBtn": {"enabled": False}, "Popup_AfterLaunch": {"enabled": False},
            "Launch_Kill": {"post_delay": 0}, "Launch_Start": {"post_delay": 0},
            "Launch_Boot": {"post_delay": 0, "next": ["Launch_Title"]},
            "Launch_Title": {"recognition": "DirectHit"},
            "Launch_Click": {"post_delay": 0, "next": [destination]},
            destination: {"recognition": "DirectHit"},
            "Task_ReturnHome_ThenVerify": {"action": "DoNothing"},
        })
        a = session()
        a.tasker = self.bind()
        result = a.run_tasks([TaskSpec("Game_Launch", "start", {})])[0]
        self.assertEqual([x[0] for x in self.controller.actions], ["stop", "start", "click"])
        self.assertIn("Launch_Click", result.nodes)
        self.assertIn(destination, result.nodes)
        return result

    def test_normal_title_enters_home_automatically(self):
        result = self._launch_at_title("Launch_Main")
        self.assertTrue(result.ok)
        self.assertIn("Launch_IdentityVerified", result.nodes)

    def test_login_prompt_stops_without_another_click(self):
        result = self._launch_at_title("Launch_Login")
        self.assertFalse(result.ok)
        self.assertNotIn("Launch_IdentityVerified", result.nodes)

    def test_reward_path_reaches_real_region_guard_before_business(self):
        for name in ("LaunchCheck", "LaunchRegionCheck", "LaunchVerified", "RecoverHome"):
            self.assertTrue(self.resource.register_custom_action(name, REGISTERED[name]()))
        self.resource.override_pipeline({
            "Popup_Interrupt": {"enabled": False}, "Popup_Close": {"enabled": False},
            "Popup_CloseBtn": {"enabled": False}, "Popup_AfterLaunch": {"enabled": False},
            "Launch_Kill": {"post_delay": 0}, "Launch_Start": {"post_delay": 0},
            "Launch_Boot": {"post_delay": 0, "next": ["Launch_Reward"]},
            "Launch_Reward": {"recognition": "DirectHit", "post_delay": 0},
            "Launch_Main": {"recognition": "DirectHit"},
            "Task_ReturnHome_ThenVerify": {"action": "DoNothing"},
        })
        a = session()
        a.tasker = self.bind()
        specs = [TaskSpec("Game_Launch", "start", {"Launch_RegionTarget": {"custom_action_param": {"kind":"server", "name":"Asia"}}}),
                 TaskSpec("Dig_Claim", "dig", {"Dig_Claim": {"next": []}})]
        with patch.object(Device, "ocr", return_value=[word("总战力")]), patch.object(Device, "on_main_page", return_value=True), \
             patch("muv.actions.recover_actions.return_home", return_value=True) as dig, \
             patch("muv.actions.region.LaunchRegionCheck._verify_region", return_value=False):
            self.assertFalse(a.run_tasks(specs)[0].ok)
            dig.assert_not_called()
        with patch.object(Device, "ocr", return_value=[word("总战力")]), patch.object(Device, "on_main_page", return_value=True), \
             patch("muv.device.sleep"), \
             patch("muv.actions.recover_actions.return_home", return_value=True) as dig, \
             patch("muv.actions.region.region_matches", return_value=True):
            result = a.run_tasks(specs)
            self.assertTrue(all(item.ok for item in result))
            self.assertEqual(len(result), 2)
            self.assertIn("Launch_Reward", result[0].nodes)
            self.assertIn("Launch_RegionCheck", result[0].nodes)
            dig.assert_called_once()

    def test_quest_gui_limit_repeats_native_win_and_manual_stop(self):
        """Use real MaaFramework round counters, anchors and Agent spending checks."""
        from types import SimpleNamespace
        from threading import Event
        from muv.actions.quest import QUEST_TARGET
        cases = env.read_json(ROOT / "interface.json")["option"]["推关次数"]["cases"]
        for name in ("QuestStart", "QuestSettle"):
            self.assertTrue(self.resource.register_custom_action(name, REGISTERED[name]()))
        self.resource.override_pipeline({
            "Popup_Interrupt": {"enabled": False},
            "Quest_Main": {"action": "DoNothing", "post_delay": 0},
            "Quest_Round": {"next": ["Quest_ToLevel"], "post_delay": 0},
            "Quest_ToLevel": {"action": "DoNothing", "next": ["Quest_BattlePrep"], "post_delay": 0},
            "Quest_BattlePrep": {"recognition": "DirectHit", "post_delay": 0,
                                 "next": ["[Anchor]Quest_BattleEnd"], "on_error": []},
            "Quest_BattleEnd": {"recognition": "DirectHit", "post_delay": 0, "on_error": []},
            "Quest_BackToList": {"action": "DoNothing", "post_delay": 0},
            "Quest_Finish": {"next": [], "post_delay": 0},
        })
        tasker = self.bind()
        for case, expected in zip(cases, [1, 2, 3, 4], strict=True):
            taps = []
            fourth_win = Event()
            def read(**kwargs):
                n = len(taps) // 2
                return [word("关卡准备", 100, 25), word("主线关卡【NORMAL】", 716, 149),
                        word(f"4-{19 + n}", 986, 152), word("出击", 1100, 660)]
            game = SimpleNamespace(ocr=read, tap=lambda *args: taps.append(args),
                                   shot=lambda: None, clear_popups=lambda image: image, texts=Device.texts)
            def win(*args, **kwargs):
                QUEST_TARGET.clear()  # next story detail selects a new stage
                if len(taps) == 7:
                    fourth_win.set()
                return "win", None, [word("下一步", 1050, 650)]
            with self.subTest(case=case["name"]), patch("muv.actions.quest.Device", return_value=game), \
                    patch("muv.actions.quest.detect_battle_result", side_effect=win):
                job = tasker.post_task("Quest_Main", case["pipeline_override"])
                if expected == 4:
                    try:
                        self.assertTrue(fourth_win.wait(12))
                    finally:
                        tasker.post_stop().wait()
                    self.assertEqual(len(taps), 8)
                    continue
                self.assertTrue(job.wait().succeeded)
                nodes = [node.name for node in job.get().nodes]
                self.assertEqual(nodes.count("Quest_BattleEnd"), expected)
                self.assertEqual(nodes.count("Quest_Round"), expected)
                self.assertEqual(len(taps), expected * 2)
                self.assertEqual(nodes[-1], "Quest_Finish")
        self.assertFalse(self.controller.actions)

    def test_current_gui_overrides_round_trip_through_native_tasker(self):
        results = []

        class OptionsProbe(CustomAction):
            def run(self, context, argv):
                results.append((operation_id(context, argv), resolve_maze_params({}, context)[:4],
                                resolve_selection(context, {})))
                return True

        self.assertTrue(self.resource.register_custom_action("OptionsProbe", OptionsProbe()))
        tasker = self.bind()
        options = env.read_json(ROOT / "interface.json")["option"]
        defaults = {"Maze_Task": {"custom_action": "OptionsProbe", "next": [], "on_error": []}}
        a = {**defaults, "Task_Operation": {"custom_action_param": {"id": "replay-A"}}}
        for option_name, label in (("探索次数", "1 次"), ("迷宫难度", "区域40"), ("血量阈值", "20%")):
            choice = next(case for case in options[option_name]["cases"] if label in case["name"])
            a.update(choice["pipeline_override"])
        b = {**defaults, "Task_Operation": {"custom_action_param": {"id": "replay-B"}},
             "Maze_Setting_Loop": {"custom_action_param": {"loop": -1}},
             "Maze_Exchange_Report1_勇猛": {"enabled": True}, "Sim_Option_main": {"enabled": True}}
        for override in (a, b, a):
            self.assertTrue(tasker.post_task("Maze_Task", override).wait().succeeded)
        self.assertEqual(results, [("replay-A", (1, 40, 20, {}), []),
                                   ("replay-B", (-1, 0, 30, {"技能报告I": "勇猛"}), ["main"]),
                                   ("replay-A", (1, 40, 20, {}), [])])
        self.assertEqual(self.controller.actions, [])

    def test_invalid_maze_inputs_stop_without_recovery_or_device_actions(self):
        for name in ("MazeRun", "ResumeTask"):
            self.assertTrue(self.resource.register_custom_action(name, REGISTERED[name]()))
        tasker = self.bind()
        with patch("muv.actions.recover_actions.recover_task", return_value=False) as recover, \
             patch("muv.actions.maze_run.recover_task", return_value=False) as enter:
            for cfg in ({"exchange": {"技能报告I": "错字"}}, {"loop": -2}, {"hp_threshold": -5}):
                with self.subTest(cfg=cfg):
                    job = tasker.post_task("Maze_Task", {"Maze_Task": {"custom_action_param": cfg}})
                    self.assertFalse(job.wait().succeeded)
                    self.assertTrue(stop.stop_requested())
            recover.assert_not_called()
            enter.assert_not_called()
            self.assertEqual(self.controller.actions, [])

    def test_real_agent_ipc_registers_and_executes_custom_action_without_device(self):
        a = session()
        a.resource = self.resource
        self.addCleanup(a.shutdown)
        self.assertTrue(a._start_agent())
        a.tasker = self.bind()
        self.assertIn("DigSpeed", a.agent.custom_action_list)
        self.assertTrue(a.tasker.post_task("Launch_IdentityVerified").wait().succeeded)
        self.assertEqual(self.controller.actions, [])

    def test_dig_limits_and_spend_record_survive_native_resubmission(self):
        self.assertTrue(self.resource.register_custom_action("DigSpeed", REGISTERED["DigSpeed"]()))
        tasker = self.bind()
        override = {
            "Dig_SpeedClaim": {"recognition": "DirectHit", "next": [], "on_error": []},
            "Task_Operation": {"custom_action_param": {"id": "native-dig"}},
            "Dig_Settings_Count": {"custom_action_param": {"times": 1}},
            "Dig_Settings_Budget": {"custom_action_param": {"max_diamonds": 50}},
        }
        frames = [[word("采掘"), word("今日剩余次数:2/3"), word("快速领取", 670, 560)],
                  [word("是否消耗50钻石执行快速领取"), word("实行", 700, 620)],
                  [word("采掘"), word("今日剩余次数:1/3"), word("快速领取", 670, 560)]]
        with patch.object(Device, "ocr", side_effect=frames), patch("muv.device.sleep"):
            for _ in range(2):
                self.assertTrue(tasker.post_task("Dig_SpeedClaim", override).wait().succeeded)
        self.assertEqual(self.controller.actions, [("click", 720, 572), ("click", 750, 632)])

    def test_failed_resume_node_does_not_leave_work_for_the_scheduler(self):
        for name in ("RecoverHome", "ResumeTask"):
            self.assertTrue(self.resource.register_custom_action(name, REGISTERED[name]()))
        a = session()
        a.tasker = self.bind()
        a.recover = Mock()
        with patch("muv.actions.recover_actions.return_home", return_value=False), \
             patch("muv.actions.recover_actions.recover_task", return_value=False) as recover:
            results = a.run_tasks([TaskSpec("Dig_Claim", "dig"), TaskSpec("Sim_Run", "sim")])
        recover.assert_called_once()
        a.recover.assert_not_called()
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].recovery_failed)
        self.assertFalse(results[0].ok)
        self.assertEqual(self.controller.actions, [])

    def test_enhance_pre_consumption_failure_resumes_and_succeeds_without_max_hit_block(self):
        for name in ("RecoverHome", "ResumeTask", "EnhanceOnce", "SafeBack", "ReturnHome"):
            self.assertTrue(self.resource.register_custom_action(name, REGISTERED[name]()))
        tasker = self.bind()
        override = {
            "Enhance_OpenLevelLink": {"recognition": "DirectHit", "post_delay": 0},
            "Enhance_OneKey": {"recognition": "DirectHit"},
            "Enhance_After": {"next": ["Enhance_Back"]},
            "Enhance_Back": {"next": ["Enhance_Finish"]},
            "Task_ReturnHome": {"action": "DoNothing", "next": []},
            "Task_Operation": {"custom_action_param": {"id": "native-enhance-resume"}},
        }
        calls = {"n": 0}

        def fake_enhance_apply(game, record):
            calls["n"] += 1
            if calls["n"] == 1:
                return False  # 操作前失败（未设 pending），经 Resume_Enhance 重试
            record.pending = ("enhance", 0, None)
            record.confirm()
            return True

        with patch("muv.actions.recover_actions.return_home", return_value=True), \
             patch("muv.actions.recover_actions.recover_task", return_value=True) as rec, \
             patch.object(Device, "game_running", return_value=True), \
             patch.object(Device, "back"), \
             patch("muv.actions.enhance.EnhanceOnce.apply", side_effect=fake_enhance_apply):
            job = tasker.post_task("Enhance_Char", override).wait()
            self.assertTrue(job.succeeded)
            nodes = [n.name for n in job.get().nodes]
        self.assertEqual(calls["n"], 2)
        self.assertIn("Resume_Enhance", nodes)
        rec.assert_called_once()

    def test_popup_network_error_under_jumpback_redirects_to_resume_and_restores_next(self):
        import time
        from maa.custom_recognition import CustomRecognition

        prep_calls = {"n": 0}

        class OnceNetError(CustomRecognition):
            def analyze(self, context, argv):
                if prep_calls["n"] == 1:
                    return CustomRecognition.AnalyzeResult(box=[0, 0, 10, 10], detail="")
                return None

        self.assertTrue(self.resource.register_custom_recognition("OnceNetError", OnceNetError()))
        for name in ("DismissPopup", "ResumeTask", "SimPrepareTeam"):
            self.assertTrue(self.resource.register_custom_action(name, REGISTERED[name]()))
        tasker = self.bind()

        def fake_prep(context, argv):
            prep_calls["n"] += 1
            context.set_anchor("Sim_ClickGo", "Sim_ClickGo")
            return True

        def fake_reco(entry, image):
            return Mock(hit=(entry == "Popup_NetworkError" and prep_calls["n"] == 1))

        override = {
            "Popup_Interrupt": {"recognition": "Custom", "custom_recognition": "OnceNetError", "post_delay": 0},
            "Sim_TeamSetup": {"recognition": "DirectHit", "timeout": 60000},
            "Sim_ClickGo": {"recognition": "DirectHit", "action": "DoNothing", "next": [], "on_error": []},
            "Resume_Sim": {"next": ["Sim_TeamSetup"]},
        }
        with patch.object(REGISTERED["SimPrepareTeam"], "run", side_effect=fake_prep), \
             patch("muv.actions.recover_actions.recover_task", return_value=True) as recover, \
             patch("maa.context.Context.run_recognition", side_effect=fake_reco), \
             patch("muv.device.Device.shot", return_value=np.zeros((720, 1280, 3), dtype=np.uint8)), \
             patch("muv.device.Device.clear_popups", side_effect=lambda img: img):
            t0 = time.monotonic()
            job = tasker.post_task("Sim_TeamSetup", override).wait()
            elapsed = time.monotonic() - t0
            self.assertTrue(job.succeeded)
            nodes = [n.name for n in job.get().nodes]
        self.assertLess(elapsed, 5.0)
        self.assertEqual(prep_calls["n"], 2)
        self.assertIn("Popup_Interrupt", nodes)
        self.assertIn("Resume_Sim", nodes)
        self.assertIn("Sim_ClickGo", nodes)
        recover.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
