import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from app import cli
from app.runner import Assistant, DeviceEntry, TaskSpec
from muv import env, state, stop
from muv.actions.region import LaunchRegionCheck, RegionVerify, region_matches
from muv.actions.daily import DailyWork
from muv.actions.dig import DigSpeed
from muv.actions.enhance import EnhanceOnce
from muv.actions.guard import Supervisor
from muv.device import Box, Device
from muv.log import Logger
from muv.params import resolve_maze_params
from muv.recover import recover_task
from muv.sim import resolve_selection, resolve_team_settings
from muv.spending import SpendRecord, _records, spend_record


def word(text, x=400, y=250, w=100, h=24):
    return text, Box([x, y, w, h])


def callback(task_id=42, params=None, node_name=""):
    return NS(task_detail=NS(task_id=task_id), custom_action_param=params or {}, node_name=node_name)


def job(*, ok=True, nodes=()):
    return NS(wait=lambda: None, succeeded=ok, get=lambda: NS(nodes=nodes))


def session():
    return Assistant(Logger(echo=False))


class P0SessionTests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()
        patcher = patch.dict(state.GUARD, {"device_binding": None, "identity_pending": None,
                                         "last_recover": 0.0, "paused": False})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_selection_requires_exact_serial_or_unique_name(self):
        a, b = DeviceEntry("MuMu", "adb", "A"), DeviceEntry("MuMu", "adb", "AB")
        with patch.object(env.Settings, "load", return_value=NS(serial="A", adb_path="from-config")), \
             patch.object(Assistant, "list_devices", return_value=[b]) as scan:
            with self.assertRaises(ValueError):
                Assistant.select_device()
            scan.assert_called_once_with("from-config")
            with self.assertRaises(ValueError):
                Assistant.select_device("explicit-adb", "A")
            scan.assert_called_with("explicit-adb")
            scan.return_value = [b, a]
            self.assertIs(Assistant.select_device(), a)
            with self.assertRaises(ValueError):
                Assistant.select_device(target="MuMu")
        with patch.object(env.Settings, "load", return_value=NS(serial="", adb_path="")), \
             patch.object(Assistant, "list_devices", return_value=[a, b]):
            with self.assertRaises(ValueError):
                Assistant.select_device()

    def test_reconnect_and_guard_never_use_b_when_a_is_offline(self):
        a = session()
        a.device = DeviceEntry("A", "adb", "127.0.0.1:16384")
        a.controller = NS(info={"adb_path": "adb", "adb_serial": a.device.address},
                          connected=True, post_connection=Mock(return_value=NS(wait=lambda: None)))
        commands = []

        def adb_run(command, **_):
            commands.append([str(item) for item in command])
            if command[1] == "connect":
                return 1, "offline A"
            return 0, "device" if online else "offline"

        online = False
        with patch("muv.adb.run", side_effect=adb_run), patch("muv.adb.discover", return_value=NS(adb=None, emulators={})):
            self.assertFalse(a.ensure_connection())
            a.controller.post_connection.assert_not_called()
            state.put("device_binding", ("adb", a.device.address))
            guard = Supervisor()
            self.assertFalse(guard._ensure_device())
            self.assertFalse(any("am" in command for command in commands))
            self.assertTrue(all(a.device.address in command for command in commands))
            online = True
            self.assertTrue(a.ensure_connection())
            a.controller.post_connection.assert_called_once()
            a.tasker = NS(post_task=Mock(return_value=job()))
            self.assertTrue(a.run_tasks([TaskSpec("Dig_Claim", "dig")])[0].ok)
            a.tasker.post_task.assert_called_once()
            a.controller.info["adb_serial"] = "B"
            self.assertFalse(a.run_tasks([TaskSpec("Dig_Claim", "dig")])[0].ok)
            a.tasker.post_task.assert_called_once()

    def test_failed_recovery_halts_queue_and_preserves_original_failure(self):
        a = session()
        a.tasker = NS(post_task=Mock(return_value=job(ok=False, nodes=[NS(name="Dig_OpenPanel")])))
        with patch.object(a, "recover", return_value=False) as recover:
            results = a.run_tasks([TaskSpec("Dig_Claim", "dig"), TaskSpec("Sim_Run", "sim")])
        self.assertEqual(len(results), 1)
        self.assertIn("Dig_OpenPanel", results[0].error)
        self.assertIn("恢复失败", results[0].error)
        a.tasker.post_task.assert_called_once()
        recover.assert_called_once_with(mode="restart")

    def test_stop_during_recovery_prevents_repost_and_next_task(self):
        a = session()
        a.tasker = NS(post_task=Mock(return_value=job(ok=False)), post_stop=Mock())

        def interrupted(**_):
            a.stop()
            return True

        with patch.object(a, "recover", side_effect=interrupted):
            results = a.run_tasks([TaskSpec("Dig_Claim", "dig"), TaskSpec("Sim_Run", "sim")])
        self.assertEqual(len(results), 1)
        a.tasker.post_task.assert_called_once()
        a.tasker.post_stop.assert_called_once()

    def test_standalone_and_node_recovery_failure_do_not_trigger_another_recovery(self):
        for entry, nodes in (("Game_Recover", ()), ("Dig_Claim", (NS(name="Resume_Dig", action=NS(success=False)),))):
            with self.subTest(entry=entry):
                a = session()
                a.tasker = NS(post_task=Mock(return_value=job(ok=False, nodes=nodes)))
                with patch.object(a, "recover") as recover:
                    a.run_tasks([TaskSpec(entry, entry)])
                a.tasker.post_task.assert_called_once()
                recover.assert_not_called()

    def test_wait_mode_passes_through_scheduler_and_never_starts_or_restarts(self):
        a = session()
        a.recover_mode = "wait"
        a.controller = NS(connected=True)
        a.tasker = NS(post_task=Mock(return_value=job()))
        self.assertTrue(a.recover())
        self.assertEqual(a.tasker.post_task.call_args.args[1]["Game_Recover"]["custom_action_param"]["mode"], "wait")
        game = NS(ensure_device=Mock(return_value=True), foreground=Mock(return_value="mCurrentFocus=launcher"),
                  shell=Mock(), restart_game=Mock())
        with patch("muv.recover.recover_to_main", return_value=False) as recover:
            self.assertFalse(recover_task(game, mode="wait", timeout=.5, force_restart=True))
        self.assertFalse(recover.call_args.kwargs["allow_restart"])
        game.shell.assert_not_called()
        game.restart_game.assert_not_called()
        guard = Supervisor()
        stop.request_stop()
        with patch.object(guard, "_local") as adb_call:
            guard._relaunch("")
            guard._restart_frozen_game()
        adb_call.assert_not_called()


class P0IdentityTests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()
        self.context = NS(tasker=NS(stopping=False), get_node_data=lambda name: {})

    def test_cli_targets_validate_before_only_business_dispatch(self):
        for nodes, expected in (([], ["Game_Launch"]),
                                ([NS(name="Launch_IdentityVerified", completed=True)], ["Game_Launch", "Dig_Claim"])):
            a = session()
            a.connect = Mock(return_value=True)
            a.shutdown = Mock()
            a.tasker = NS(post_task=Mock(side_effect=[job(nodes=nodes), job()]))
            with patch("app.cli.Assistant", return_value=a), patch("app.cli.pick_device", return_value=NS()), \
                 patch("app.cli.env.ensure_dirs"), patch("app.cli.LOG.bind_file"), patch("app.cli.setup_message", return_value=None):
                self.assertEqual(cli.main(["dig", "--region", "server:Asia"]), 0 if len(expected) == 2 else 1)
            calls = a.tasker.post_task.call_args_list
            self.assertEqual([call.args[0] for call in calls], expected)
            self.assertEqual(calls[0].args[1]["Launch_RegionTarget"]["custom_action_param"]["name"], "Asia")

    def test_unsupported_launch_option_stops_before_dispatch(self):
        with patch.object(cli, "pick_device") as pick, patch("sys.stderr"):
            with self.assertRaises(SystemExit) as rejected:
                cli.main(["dig", "--account", "2"])
            self.assertEqual(rejected.exception.code, 2)
            pick.assert_not_called()

    def test_region_needs_confirmed_selection(self):
        self.assertFalse(region_matches([word("Asia")], "server", "Asia"))
        self.assertFalse(region_matches([word("当前服务器:Asia2")], "server", "Asia"))
        self.assertFalse(region_matches([word("当前区域：Asia2")], "server", "Asia"))
        self.assertTrue(region_matches([word("当前区域：Asia", 592, 288)], "server", "Asia"))
        self.assertTrue(region_matches([word("当前服务器"), word("Asia", 600)], "server", "Asia"))
        self.assertTrue(region_matches([word("当前世界：世界01-02")], "world", "世界01-02"))
        # Real title screen world bar requires title markers and exact world match
        self.assertFalse(region_matches([word("世界01-02", 588, 542)], "world", "世界01-02"))
        self.assertTrue(region_matches([word("TOUCHTO START", 380, 604), word("世界01-02", 588, 542)], "world", "世界01-02"))
        self.assertFalse(region_matches([word("TOUCHTO START", 380, 604), word("世界01-03", 588, 542)], "world", "世界01-02"))

    def test_region_verify_skips_switch_when_matched_and_blocks_after_failed_switch(self):
        state.put("region_verified", None)
        state.put("region_switch_attempted", None)
        nodes = {"Launch_RegionTarget": {"custom_action_param": {"kind": "world", "name": "世界01-02"}}}
        context = NS(
            tasker=NS(stopping=False),
            get_node_data=lambda name: nodes.get(name, {}),
            override_next=Mock(return_value=True),
            override_pipeline=Mock(return_value=True),
        )
        matched_game = NS(ocr=lambda **_: [word("Ver 1.0.79(66)", 13, 647), word("世界01-02", 588, 542)])
        with patch("muv.actions.region.Device", return_value=matched_game):
            self.assertTrue(RegionVerify().run(context, callback(task_id=99)))
        self.assertEqual(state.get("region_verified"), (99, "world", "世界01-02"))
        context.override_next.assert_called_once_with("Launch_Title", ["[JumpBack]Popup_Interrupt", "Launch_Click"])

        # Mismatched world: first pass allows switch attempt, second pass blocks without RestartApp fallback
        state.put("region_verified", None)
        state.put("region_switch_attempted", None)
        wrong_game = NS(ocr=lambda **_: [word("Ver 1.0.79(66)", 13, 647), word("世界01-03", 588, 542)])
        with patch("muv.actions.region.Device", return_value=wrong_game):
            self.assertTrue(RegionVerify().run(context, callback(task_id=100)))
            self.assertFalse(RegionVerify().run(context, callback(task_id=100)))
        context.override_pipeline.assert_called_once_with({"Launch_Title": {"on_error": []}})


class P0ParameterTests(unittest.TestCase):
    def test_bad_input_rejects_entire_queue_before_device_selection(self):
        cases = [
            ["dgi", "--region", "server:US"], ["rank", "dgi", "--region", "server:Asia"],
            ["dgi", "--recover"], ["maze", "--loop", "-2"], ["maze", "--loop", "0"],
            ["maze", "--hp", "-5"], ["maze", "--hp", "101"],
            ["maze", "--exchange", "技能报告I=勇猛", "--exchange", "磁盘=错字"],
            ["maze", "--exchange", "磁盘=可爱", "--exchange", "磁盘=机敏"],
            ["rank", "maze", "--region", "server:US", "--exchange", "技能报告I=错字"],
            ["maze", "--exchange", "错页=聪慧"], ["maze", "--exchange", "单元"],
            ["maze", "--exchange", "单元="], ["--exchange", "磁盘=可爱"],
        ]
        with patch.object(cli, "pick_device") as pick, patch.object(cli, "Assistant") as assistant, \
             patch("sys.stderr"), patch("muv.updater.check_async") as update:
            for argv in cases:
                with self.subTest(argv=argv):
                    self.assertEqual(cli.main(argv), 2)
            pick.assert_not_called()
            assistant.assert_not_called()
            update.assert_not_called()

    def test_maze_boundaries_and_multiple_valid_exchanges(self):
        for loop, hp in ((-1, 0), (1, 100), (3, 30)):
            args = cli.build_parser().parse_args([
                "maze", "--loop", str(loop), "--hp", str(hp),
                "--exchange", "技能报告II=勇猛", "--exchange", " 单元 = 机敏 ",
            ])
            cfg = cli.override_for("maze", args)["Maze_Task"]["custom_action_param"]
            self.assertEqual(resolve_maze_params(cfg)[:4],
                             (loop, 0, hp, {"技能报告II": "勇猛", "单元": "机敏"}))

    def test_invalid_maze_options_cannot_reach_agent_or_shop_actions(self):
        from muv.actions.maze_run import MazeRun
        from muv.maze_shop import MazeShop

        self.addCleanup(stop.reset_stop)
        for cfg in ({"loop": -2}, {"loop": -1.5}, {"hp_threshold": -5}, {"hp_threshold": 101},
                    {"exchange": {"磁盘": "错字"}}, {"exchange_daily": {"单元": ""}}):
            with self.subTest(cfg=cfg):
                game = Mock()
                self.assertFalse(MazeRun()._init(None, cfg, 42, game))
                self.assertEqual(game.mock_calls, [])
                self.assertTrue(stop.stop_requested())
                stop.reset_stop()
        shop = MazeShop(Mock(), {}, Mock())
        with patch.object(shop, "upgrade_infrastructure") as upgrade, patch.object(shop, "tap_section") as tap:
            self.assertFalse(shop.shop({"技能报告I": "错字"}))
            self.assertFalse(shop.shop({"单元": ""}))
            upgrade.assert_not_called()
            tap.assert_not_called()

    def test_invalid_maze_setting_node_and_environment_are_rejected(self):
        read = NS(get_node_data=lambda name: {"custom_action_param": {"loop": -2}})
        with self.assertRaises(ValueError):
            resolve_maze_params({}, read)
        with patch.dict("os.environ", MAA_MUV_MAZE_FORCE='{"hp_threshold":-1}'):
            with self.assertRaises(ValueError):
                resolve_maze_params({"force_param": True})

    def test_maze_instance_a_never_uses_b_even_when_b_is_newest(self):
        with TemporaryDirectory() as tmp, patch.object(env, "INSTANCES_DIR", Path(tmp)):
            def write(instance, loop, exchange):
                Path(tmp, f"{instance}.json").write_text(json.dumps({"TaskItems": [{
                    "name": "迷宫探索", "option": [
                        {"name": "探索次数", "selected_case": loop},
                        {"name": "每日兑换·技能报告I", "selected_case": exchange},
                    ],
                }]}), encoding="utf-8")

            for _ in range(2):
                write("A", "1 次", "不兑换")
                write("B", "无限循环", "勇猛")
                self.assertEqual(resolve_maze_params({"instance": "A"})[:4], (1, 0, 30, {}))
                self.assertEqual(resolve_maze_params({"instance": "B"})[:4], (-1, 0, 30, {"技能报告I": "勇猛"}))
                self.assertEqual(resolve_maze_params({})[:4], (1, 0, 30, {}))
            nodes = {f"Maze_Setting_{key}": {"custom_action_param": value} for key, value in
                     (("Loop", {"loop": 1}), ("Area", {"area": 40}), ("HP", {"hp_threshold": 25}))}
            read = NS(get_node_data=lambda name: nodes.get(name, {"enabled": False}))
            self.assertEqual(resolve_maze_params({"instance": "B"}, read)[:4], (1, 40, 25, {}))

    def test_sim_all_unchecked_does_not_borrow_other_instance(self):
        context = NS(get_node_data=lambda name: {"enabled": False})
        other = {"TaskItems": [{"name": "模拟战", "option": [
            {"name": "模拟战分支", "selected_cases": ["main"]},
            {"name": "模拟战编队·main", "selected_cases": ["enabled"]},
        ]}]}
        with patch("muv.params.instance_config", return_value=other):
            self.assertEqual(resolve_selection(context, {"instance": "A"}), [])
            self.assertTrue(all(mode == "default" for mode in resolve_team_settings(context, {"instance": "A"}).values()))


class P0SpendingTests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()
        _records.clear()
        patcher = patch.dict(state.GUARD, {
            "paused": False,
            "recovery_failed": False,
            "identity_pending": None,
            "device_binding": None,
            "stopped_by_user": False,
            "busy": 0,
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def panel(quota=3):
        return [word("采掘"), word(f"今日剩余次数:{quota}/3"), word("快速领取", 670, 565)]

    @staticmethod
    def dig_dialog(fee):
        cost = "消耗钻石" if fee is None else f"消耗{fee}钻石"
        return [word(f"是否{cost}执行快速领取"), word("实行", 700, 620), word("取消", 480, 620)]

    @staticmethod
    def game(frames):
        return NS(ocr=Mock(side_effect=frames), tap=Mock(), has=Device.has)

    def test_dig_budget_shared_by_nodes_and_full_task_retry(self):
        a = session()
        args = cli.build_parser().parse_args(["dig", "--dig-speed", "--dig-times", "1"])
        game = self.game([self.panel(), self.dig_dialog(0), self.panel(2), self.panel(2), self.panel(2)])
        tokens = []

        def post(_, override):
            context = NS(tasker=NS(stopping=False), get_node_data=override.get)
            tokens.append(override["Task_Operation"]["custom_action_param"]["id"])
            first = len(tokens) == 1
            for _ in range(2 if first else 1):
                self.assertTrue(DigSpeed().run(context, callback(len(tokens))))
            return job(ok=not first)

        a.tasker = NS(post_task=Mock(side_effect=post))
        with patch("muv.actions.dig.Device", return_value=game), patch.object(a, "recover", return_value=True):
            self.assertTrue(a.run_tasks([TaskSpec("Dig_Claim", "dig", cli.override_for("dig", args))])[0].ok)
        self.assertEqual(tokens[0], tokens[1])
        self.assertEqual(sum(call.args[0] >= 750 for call in game.tap.call_args_list), 1)

    def test_dig_rejects_unreadable_fee_over_budget_and_daily_limit(self):
        for quota, fee, budget in ((2, 50, 0), (2, 50, 49), (2, None, 100), (0, 0, 0)):
            with self.subTest(quota=quota, fee=fee, budget=budget):
                game = self.game([self.panel(quota), self.dig_dialog(fee)])
                record = SpendRecord()
                DigSpeed.claim(game, record, 3, budget)
                self.assertEqual(record.count, 0)
                self.assertIsNone(record.pending)
                self.assertFalse(any(call.args[0] >= 750 for call in game.tap.call_args_list))

    def test_dig_disconnect_or_lost_frames_never_send_second_confirm(self):
        for frames in ([[], [], []], [RuntimeError("ADB disconnected")]):
            game = self.game([self.panel(), self.dig_dialog(0), *frames, self.panel()])
            record = SpendRecord()
            with patch("muv.actions.dig.sleep"):
                if len(frames) == 1:
                    with self.assertRaises(RuntimeError):
                        DigSpeed.claim(game, record, 2, 0)
                else:
                    DigSpeed.claim(game, record, 2, 0)
                DigSpeed.claim(game, record, 2, 0)
            self.assertEqual(sum(call.args[0] >= 750 for call in game.tap.call_args_list), 1)
            self.assertIsNotNone(record.pending)

    def test_dig_real_panel_and_balance_diff_dialog(self):
        real_panel = lambda q: [word("采掘", 600, 45), word(f"还剩{q}次", 716, 517, 82, 24), word("快速领取", 758, 549, 99, 32)]
        real_dialog = lambda free_after, q: [
            word("可立即获得120分钟的收益", 497, 129),
            word("是否消耗钻石执行快速领取？", 485, 156),
            word("免费", 429, 203, 44, 25), word("1,985", 552, 198, 77, 28),
            word("7", 722, 201, 22, 21), word(free_after, 808, 198, 77, 29),
            word("付费", 430, 259, 43, 25), word("0", 582, 256, 18, 23), word("0", 868, 258, 16, 19),
            word("今日剩余次数", 508, 383, 144, 27), word(f"{q}/3", 718, 385, 43, 25),
            word("关闭", 490, 630, 62, 34), word("实行", 729, 633, 57, 32),
        ]
        # Free claim (1985 -> 1985 => fee 0) succeeds and verifies quota drop 3 -> 2
        game = self.game([real_panel(3), real_dialog("1,985", 3), real_panel(2)])
        record = SpendRecord()
        DigSpeed.claim(game, record, 1, 0)
        self.assertEqual((record.count, record.spent), (1, 0))
        self.assertEqual(sum(call.args[0] >= 720 for call in game.tap.call_args_list), 2)  # quick + confirm

        # Paid claim (1985 -> 1935 => fee 50) rejected under budget=0, cancels dialog
        game_paid = self.game([real_panel(2), real_dialog("1,935", 2)])
        record_paid = SpendRecord()
        DigSpeed.claim(game_paid, record_paid, 2, 0)
        self.assertEqual((record_paid.count, record_paid.spent), (0, 0))
        self.assertFalse(any(call.args[0] >= 720 and call.args[1] >= 600 for call in game_paid.tap.call_args_list))

    def test_enhance_before_confirmed_and_unknown(self):
        before = [word("等级链接 Lv.3", 100, 60), word("一键强化", 1050, 640)]
        real_before = [word("等级链接", 109, 21), word("LEVEL", 985, 131), word("75/200", 985, 157, 108, 36),
                       word("键强化", 1117, 652, 83, 28)]
        real_after = [word("等级链接", 109, 21), word("LEVEL", 985, 131), word("76/200", 985, 157, 108, 36),
                      word("键强化", 1117, 652, 83, 28)]
        for frames, expected, calls in (([[]], False, 0), ([[word("强化材料不足")]], True, 0),
                                        ([before, [word("等级链接 Lv.4", 100, 60)]], True, 1),
                                        ([real_before, real_after], True, 1),
                                        ([before, [], [], [], before], False, 1)):
            game = self.game(frames)
            game.shot = lambda: np.zeros((720, 1280, 3), dtype=np.uint8)
            record = SpendRecord()
            with patch("muv.actions.enhance.active_pink_button", return_value=True), patch("muv.actions.enhance.sleep"):
                self.assertEqual(EnhanceOnce.apply(game, record), expected)
                if calls:
                    self.assertEqual(EnhanceOnce.apply(game, record), expected)
            self.assertEqual(game.tap.call_count, calls)

    def test_daily_child_shares_operation_and_runs_once_after_confirmed(self):
        work = DailyWork()
        game = Mock()
        args = callback()
        seen = []

        def child(entry, override):
            ctx = NS(get_node_data=override.get)
            seen.append(spend_record(ctx, callback(777), "enhance"))
            return NS(status=NS(succeeded=True))

        context = NS(tasker=NS(stopping=False), get_node_data=lambda _: {}, run_task=Mock(side_effect=child))
        with patch("muv.actions.daily.Device", return_value=game), patch("muv.actions.daily.recover_task", return_value=True), \
             patch.object(work, "scan_undone", return_value=["累计强化任意角色1次", "角色强化"]):
            self.assertTrue(work.run(context, args))
            self.assertTrue(work.run(context, args))
        context.run_task.assert_called_once()
        self.assertIs(seen[0], spend_record(context, args, "enhance"))

    def test_daily_work_stops_on_child_failure_or_unknown_spend(self):
        work = DailyWork()
        game = Mock()
        args = callback(401)
        context = NS(
            tasker=NS(stopping=False),
            get_node_data=lambda _: {},
            run_task=Mock(return_value=NS(status=NS(succeeded=False))),
        )
        with patch("muv.actions.daily.Device", return_value=game), patch("muv.actions.daily.recover_task", return_value=True), \
             patch.object(work, "scan_undone", return_value=["累计强化任意角色1次", "角色强化"]):
            self.assertFalse(work.run(context, args))
        context.run_task.assert_called_once()
        self.assertEqual(spend_record(context, args, "daily").completed, set())

        # 子任务挂起未确认消费时，整项补做必须停止且返回 False
        args2 = callback(402)
        def hang_child(entry, override):
            ctx = NS(get_node_data=override.get)
            spend_record(ctx, callback(888), "enhance").pending = ("enhance", 0, None)
            return NS(status=NS(succeeded=True))
        context2 = NS(tasker=NS(stopping=False), get_node_data=lambda _: {}, run_task=Mock(side_effect=hang_child))
        with patch("muv.actions.daily.Device", return_value=game), patch("muv.actions.daily.recover_task", return_value=True), \
             patch.object(work, "scan_undone", return_value=["累计强化任意角色1次", "角色强化"]):
            self.assertFalse(work.run(context2, args2))

    def test_resume_task_blocks_when_unknown_spend_pending(self):
        from muv.actions.recover_actions import ResumeTask
        state.put("paused", False)
        state.put("recovery_failed", False)
        ctx = NS(tasker=NS(stopping=False), get_node_data=lambda _: {"custom_action_param": {"id": "op-pending"}})
        args = callback(501, params={"entry": "Enhance_Char"})
        spend_record(ctx, args, "enhance").pending = ("enhance", 0, None)
        with patch("muv.actions.recover_actions.recover_task") as recover:
            self.assertFalse(ResumeTask().run(ctx, args))
            recover.assert_not_called()
        self.assertTrue(state.is_paused())
        self.assertTrue(state.get("recovery_failed"))

    def test_dig_cli_and_action_reject_out_of_range_and_cancel_dialog_without_confirm(self):
        parser = cli.build_parser()
        for bad in (["dig", "--dig-times", "0"], ["dig", "--dig-times", "4"], ["dig", "--dig-max-diamonds", "-1"]):
            with self.subTest(bad=bad):
                with self.assertRaises(SystemExit):
                    parser.parse_args(bad)
        # legacy Dig_SpeedClaim.max_hit = 0 必须被拒绝而非静默改为 3
        ctx_legacy0 = NS(tasker=NS(stopping=False), get_node_data=lambda name: {"max_hit": 0} if name == "Dig_SpeedClaim" else {})
        with patch("muv.actions.dig.Device"):
            self.assertFalse(DigSpeed().run(ctx_legacy0, callback(601)))
        # 弹窗缺「实行」按钮但有「关闭」时仍应关闭弹窗，不把遮罩留在屏幕上
        no_confirm_dialog = [word("是否消耗0钻石执行快速领取"), word("关闭", 490, 620, 62, 34)]
        game = self.game([self.panel(2), no_confirm_dialog])
        record = SpendRecord()
        DigSpeed.claim(game, record, 1, 0)
        self.assertEqual(record.count, 0)
        self.assertEqual(game.tap.call_count, 2)  # quick + close
        self.assertLess(game.tap.call_args_list[-1].args[0], 600)

    def test_interface_region_regexes_and_launch_login_and_region_close(self):
        import re
        iface = env.read_json(ROOT / "interface.json")
        cases = iface["option"]["区服选择"]["cases"]
        expected_samples = {
            "服务器 Asia": ("Region_Server_Pick", "Asia"),
            "服务器 US": ("Region_Server_Pick", "US"),
            "世界01-01": ("Region_World_Group", "世界01"),
            "世界02-01": ("Region_World_Group", "世界02"),
        }
        for case in cases:
            for node_name, node in case.get("pipeline_override", {}).items():
                pat = node.get("expected")
                if isinstance(pat, str):
                    self.assertNotIn("\\$", pat, f"{case['name']}.{node_name} contains escaped dollar")
                    re.compile(pat)
            if case["name"] in expected_samples:
                node_name, sample = expected_samples[case["name"]]
                pat = case["pipeline_override"][node_name]["expected"]
                self.assertRegex(sample, pat)

        # Launch_Login 在未登录时必须返回 False，绝不能跳去 Launch_IdentityVerified
        ctx = NS(tasker=NS(stopping=False), get_node_data=lambda _: {}, override_next=Mock(return_value=True))
        self.assertFalse(LaunchRegionCheck().run(ctx, callback(701, node_name="Launch_Login")))
        ctx.override_next.assert_not_called()

        # Region_Close.next 不能含 DirectHit 的 Launch_Click，必须经过 Launch_Title 复核区服
        launch = env.read_json(env.PIPELINE_DIR / "launch.json")
        self.assertNotIn("Launch_Click", launch["Region_Close"]["next"])
        self.assertIn("Launch_Title", launch["Region_Close"]["next"])

    def test_device_ensure_device_and_require_foreground_respect_binding_and_wait_mode(self):
        from muv import device_recovery
        # ensure_device: 绑定设备离线且 wait 模式时绝不拉起模拟器，也不切到其他设备
        dev = Device.__new__(Device)
        dev.settings = NS(emulator="", activity_name=lambda: "pkg/act", package_name=lambda: "pkg")
        dev.controller = NS(info={"adb_path": "adb", "adb_serial": "A"},
                            connected=True, post_connection=Mock(return_value=NS(wait=lambda: None)))
        dev.log = NS(inf=Mock(), wrn=Mock(), err=Mock())
        dev.device_alive = Mock(return_value=False)
        dev.shell = Mock()
        with patch("muv.device_recovery.adbmod.device_online", return_value=False), \
             patch("muv.device_recovery.adbmod.connect", return_value=False), \
             patch("muv.device_recovery.adbmod.discover", return_value=NS(adb=None, emulators={})), \
             patch("muv.device_recovery.adbmod.start_emulator") as start_emu, \
             patch("muv.device_recovery.sleep"), \
             patch.dict(state.GUARD, {"recovery_wait": True}):
            self.assertFalse(device_recovery.ensure_device(dev, timeout=0.01))
            start_emu.assert_not_called()
        # require_foreground: 游戏不在前台时直接抛 RuntimeError，绝不盲点或偷发 am start
        dev.game_running = Mock(return_value=False)
        with self.assertRaises(RuntimeError):
            device_recovery.require_foreground(dev)
        dev.shell.assert_not_called()

    def test_guard_sink_clears_sticky_flags_only_after_explicit_stop(self):
        from maa.event_sink import NotificationType
        from muv.actions.guard import GuardSink
        sink = GuardSink()
        state.GUARD["busy"] = 0
        state.put("recovery_failed", True)
        state.put("identity_pending", 99)
        state.put("device_binding", ("adb", "old-serial"))
        state.put("stopped_by_user", False)
        # 未经用户 Stop 的同队列后续任务不得清除 sticky 拦截标志
        sink.on_tasker_task(None, NotificationType.Starting, NS(entry="Dig_Claim", task_id=100))
        self.assertTrue(state.get("recovery_failed"))
        self.assertEqual(state.get("identity_pending"), 99)
        sink.on_tasker_task(None, NotificationType.Failed, NS(entry="Dig_Claim", task_id=100))
        # 用户点 Stop 后再启动新任务，才清除上次遗留的 sticky 状态和旧设备绑定
        sink.on_tasker_task(None, NotificationType.Starting, NS(entry="MaaTaskerPostStop", task_id=101))
        sink.on_tasker_task(None, NotificationType.Starting, NS(entry="Dig_Claim", task_id=102))
        self.assertFalse(state.get("recovery_failed"))
        self.assertIsNone(state.get("identity_pending"))
        self.assertIsNone(state.get("device_binding"))

        # 队列自然结束后经过足够空闲间隔（>=15s），下一轮启动自动清除上次遗留的 recovery_failed（不清除 identity_pending）
        state.GUARD["busy"] = 0
        state.put("recovery_failed", True)
        state.put("identity_pending", 77)
        state.put("stopped_by_user", False)
        state.put("last_task_end", 100.0)
        with patch("muv.actions.guard.time.monotonic", return_value=105.0):
            sink.on_tasker_task(None, NotificationType.Starting, NS(entry="Quest_Main", task_id=103))
            self.assertTrue(state.get("recovery_failed"))
        sink.on_tasker_task(None, NotificationType.Failed, NS(entry="Quest_Main", task_id=103))
        state.put("last_task_end", 100.0)
        with patch("muv.actions.guard.time.monotonic", return_value=116.0):
            sink.on_tasker_task(None, NotificationType.Starting, NS(entry="Dig_Claim", task_id=104))
            self.assertFalse(state.get("recovery_failed"))
            self.assertEqual(state.get("identity_pending"), 77)


if __name__ == "__main__":
    unittest.main()
