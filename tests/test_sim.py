import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from muv.device import Box, Device
from muv.sim import (BRANCHES, BY_KEY, branch_status, normalize_selection, resolve_selection, instance_selection,
                     resolve_team_settings, resolve_main_limit, validate_main_limit, daily_remaining, battle_result, on_branch_page, on_stage_page, party_power, team_empty)
from muv.actions.sim import SIM_STATE, SimSelectBranch, SimReturnBranches, SimPrepareTeam, record_result
from muv import stop


def word(value, x, y):
    return value, Box([x, y, 100, 24])


class SimSelectionTests(unittest.TestCase):
    def test_order_comes_from_layout_not_click_order(self):
        self.assertEqual(normalize_selection(["cute", "smart", "main", "aggressive", "shy"]),
                         [branch.key for branch in BRANCHES])
        self.assertEqual(normalize_selection(["all"]), [branch.key for branch in BRANCHES])
        self.assertEqual(normalize_selection(["cute", "cute", "main"]), ["main", "cute"])

    def test_empty_is_an_explicit_opt_out_and_unknown_is_rejected(self):
        self.assertEqual(normalize_selection([]), [])
        self.assertEqual(normalize_selection('[]'), [])
        with self.assertRaises(ValueError):
            normalize_selection(["unknown"])

    def test_mfa_checkbox_storage_and_empty_selection(self):
        for values in (["cute", "main"], []):
            data = {"TaskItems": [{"name": "模拟战", "option": [
                {"name": "模拟战分支", "selected_cases": values}]}]}
            with patch("muv.params.instance_config", return_value=data):
                self.assertEqual(instance_selection("instance-A"), normalize_selection(values))
                self.assertEqual(resolve_selection(None, {"instance": "instance-A"}), normalize_selection(values))

    def test_cli_override_wins_over_frontend_and_flags_do_not_replace_each_other(self):
        with patch("muv.sim.instance_selection", return_value=["cute"]):
            self.assertEqual(resolve_selection(None, {"branches": ["main"], "force_param": True}), ["main"])
        context = SimpleNamespace(get_node_data=lambda name: {"enabled": name.endswith(("main", "cute"))})
        with patch("muv.sim.instance_selection", return_value=None):
            self.assertEqual(resolve_selection(context, {}), ["main", "cute"])

    def test_real_open_arrows_and_locked_overlay(self):
        fixture = Path(__file__).parent / "fixtures/sim_branches.png"
        if not fixture.is_file():
            self.skipTest("需要本机游戏截图")
        image = np.array(Image.open(fixture))[:, :, ::-1]
        self.assertEqual(branch_status(image, [], BY_KEY["main"])[0], "open")
        self.assertEqual(branch_status(image, [], BY_KEY["cute"])[0], "open")
        for key in ("aggressive", "smart", "shy"):
            branch = BY_KEY[key]
            x, y, _, _ = branch.roi
            self.assertEqual(branch_status(image, [word("将在周四解锁", x + 50, y + 30)], branch)[0], "closed")
            self.assertEqual(branch_status(image, [], branch)[0], "unknown")

    def test_stage_title_must_not_be_mistaken_for_five_branch_page(self):
        stages = [word("模拟战斗", 100, 22), word("ALL ATTRIBUTES SIMULATE", 90, 98),
                  word("CURRENT STAGE 54", 110, 190), word("出击准备", 1080, 665)]
        self.assertFalse(on_branch_page(stages))
        self.assertTrue(on_stage_page(stages))
        board = [word("模拟战斗", 100, 22), word("ALL ATTRIBUTES", 680, 170),
                 word("AGGRESSIVE", 330, 377), word("CUTE", 1100, 506)]
        self.assertTrue(on_branch_page(board))
        self.assertFalse(on_stage_page(board))

    def test_nested_team_settings_are_independent_and_opt_in(self):
        data = {"TaskItems": [{"name": "模拟战", "option": [{"name": "模拟战分支", "sub_options": {
            "main": [{"name": "模拟战编队·main", "selected_cases": ["enabled"], "sub_options": {
                "enabled": [{"name": "模拟战编队方式·main", "selected_case": "defense"}]}}],
            "cute": [{"name": "模拟战编队·cute", "selected_cases": [], "sub_options": {
                "enabled": [{"name": "模拟战编队方式·cute", "selected_case": "balance"}]}}],
        }}]}]}
        context = SimpleNamespace(get_node_data=lambda name: {})
        with patch("muv.params.instance_config", return_value=data):
            teams = resolve_team_settings(context, {"instance": "instance-A"})
        self.assertEqual(teams["main"], "defense")
        self.assertEqual(teams["cute"], "default")
        self.assertEqual(teams["smart"], "default")
        teams = resolve_team_settings(None, {"force_param": True, "team": "power", "teams": {"cute": "balance"}})
        self.assertEqual(teams["main"], "power")
        self.assertEqual(teams["cute"], "balance")

    def test_current_pipeline_branch_and_team_flags_take_priority(self):
        stale = {"TaskItems": [{"name": "模拟战", "option": [
            {"name": "模拟战分支", "selected_cases": ["cute"], "sub_options": [
                {"name": "模拟战编队·main", "selected_cases": ["enabled"]},
            ]},
        ]}]}
        context = SimpleNamespace(get_node_data=lambda name: {"enabled": name in {
            "Sim_Option_main", "Sim_Option_smart", "Sim_Team_smart_defense",
        }})
        with patch("muv.params.instance_config", return_value=stale):
            self.assertEqual(resolve_selection(context, {}), ["main", "smart"])
            teams = resolve_team_settings(context, {})
        self.assertEqual(teams["main"], "default")
        self.assertEqual(teams["smart"], "defense")

    def test_power_ignores_enemy_and_empty_slots_when_team_has_members(self):
        enemy = word("51,577", 520, 363)
        self.assertEqual(party_power([word("0", 294, 366), enemy]), 0)
        self.assertTrue(team_empty([word("0", 294, 366), enemy]))
        self.assertFalse(team_empty([word("83,225", 198, 362), enemy]))


class SimQueueTests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()
        SIM_STATE.clear()
        SIM_STATE.update(queue=["aggressive", "cute"], index=0, current=None, skipped=[])
        self.next = []
        self.context = SimpleNamespace(tasker=SimpleNamespace(stopping=False),
                                       set_anchor=lambda name, target: self.next.append((name, target)) or True)
        self.args = SimpleNamespace(task_detail=SimpleNamespace(task_id=89012))

    def test_zero_quota_on_stage_page_bypasses_disabled_prepare_button(self):
        SIM_STATE.update(queue=["cute"], attempts={})
        board = [word("模拟战斗", 110, 20), word("AGGRESSIVE", 330, 380), word("CUTE", 1100, 510)]
        stage = [word("出击准备", 1100, 660), word("今日还剩0次", 1100, 626)]
        game = SimpleNamespace(shot=lambda: np.zeros((720,1280,3), dtype=np.uint8),
                               dismiss_popup=lambda image: False, ocr=None, tap=lambda *args: None)
        with patch("muv.actions.sim.Device", return_value=game), \
             patch("muv.actions.sim.branch_status", return_value=("open", "")), \
             patch.object(game, "ocr", side_effect=[board, [], stage]):
            self.assertTrue(SimSelectBranch().run(self.context, self.args))
        self.assertEqual(self.next[-1], ("Sim_ClickStage", "Sim_ReturnBranches"))
        self.assertIn("0 次", SIM_STATE["skip_reason"])

    def test_locked_branch_does_not_receive_a_click_and_next_selected_branch_runs(self):
        class Game:
            has = staticmethod(Device.has)

            def __init__(self):
                self.clicks = []

            def shot(self):
                return np.zeros((720, 1280, 3), dtype=np.uint8)

            def dismiss_popup(self, image):
                return False

            def ocr(self, *args, **kwargs):
                return [word("出击准备", 1100, 650)] if self.clicks else []

            def tap(self, x, y, delay):
                self.clicks.append((x, y))

        game = Game()
        def status(image, texts, branch):
            return ("closed", "未开放") if branch.key == "aggressive" else ("open", "已开放")
        with patch("muv.actions.sim.Device", return_value=game), \
             patch("muv.actions.sim.on_branch_page", return_value=True), \
             patch("muv.actions.sim.branch_status", side_effect=status):
            self.assertTrue(SimSelectBranch().run(self.context, self.args))
        self.assertEqual(game.clicks, [BY_KEY["cute"].point])
        self.assertEqual(SIM_STATE["current"], "cute")
        self.assertEqual(SIM_STATE["skipped"], ["aggressive"])

    def test_next_branch_is_only_scheduled_after_list_is_verified(self):
        SIM_STATE["current"] = "aggressive"
        game = SimpleNamespace(ocr=lambda **_: [], has=Device.has, on_main_page=lambda t:False)
        with patch("muv.actions.sim.Device", return_value=game), \
             patch("muv.actions.sim.on_branch_page", return_value=True):
            self.assertTrue(SimReturnBranches().run(self.context, self.args))
        self.assertEqual(SIM_STATE["index"], 1)
        self.assertIsNone(SIM_STATE["current"])
        self.assertEqual(self.next[-1][1], "Sim_SelectNext")

    def test_battle_cannot_be_marked_done_before_it_ends(self):
        SIM_STATE["current"] = "aggressive"
        game = SimpleNamespace(ocr=lambda **_: [word("TURN", 870, 15)], has=Device.has, on_main_page=lambda t:False)
        with patch("muv.actions.sim.Device", return_value=game), \
             patch("muv.actions.sim.on_branch_page", return_value=False):
            self.assertFalse(SimReturnBranches().run(self.context, self.args))
        self.assertEqual(SIM_STATE["index"], 0)
        self.assertEqual(self.next, [])

    def test_unchecked_auto_team_never_replaces_a_valid_team(self):
        SIM_STATE.update(current="cute", teams={"cute": "default"})
        game = SimpleNamespace(ocr=lambda **kw: [word("83,225", 198, 362), word("今日还剩10次", 1050, 630)], has=Device.has)
        with patch("muv.actions.sim.Device", return_value=game), patch("muv.actions.team.apply_team") as apply:
            self.assertTrue(SimPrepareTeam().run(self.context, self.args))
        apply.assert_not_called()
        self.assertEqual(self.next[-1][1], "Sim_ClickGo")

    def test_unchecked_empty_team_is_skipped_without_clicking_start(self):
        SIM_STATE.update(current="cute", teams={"cute": "default"})
        game = SimpleNamespace(ocr=lambda **kw: [word("0", 294, 366), word("今日还剩10次", 1050, 630)], has=Device.has)
        with patch("muv.actions.sim.Device", return_value=game), patch("muv.actions.team.apply_team") as apply:
            self.assertTrue(SimPrepareTeam().run(self.context, self.args))
        apply.assert_not_called()
        self.assertEqual(self.next[-1][1], "Sim_ReturnBranches")
        self.assertIn("队伍为空", SIM_STATE["skip_reason"])

    def test_all_three_selected_team_modes_are_used_before_start(self):
        for kind in ("power", "defense", "balance"):
            SIM_STATE.update(current="cute", teams={"cute": kind}, remaining={}, result=None)
            game = SimpleNamespace(ocr=lambda **kw: [word("83,225", 198, 362), word("今日还剩10次", 1050, 630)], has=Device.has)
            with patch("muv.actions.sim.Device", return_value=game), \
                 patch("muv.actions.team.apply_team", return_value=True) as apply:
                self.assertTrue(SimPrepareTeam().run(self.context, self.args))
            apply.assert_called_once_with(game, kind)
            self.assertEqual(self.next[-1][1], "Sim_ClickGo")


class SimLimitTests(unittest.TestCase):
    def test_daily_quota_not_confused_with_stage_or_power(self):
        for n in (10, 9, 1, 0):
            self.assertEqual(daily_remaining([word(f"今日 还剩 {n} 次", 1050, 630), word("12345", 180, 366)]), n)
        self.assertEqual(daily_remaining([word("今日还剩", 1000, 630), word("10次", 1140, 630)]), 10)
        self.assertIsNone(daily_remaining([word("STAGE10", 1100, 200)]))

    def test_limits_reject_out_of_range_and_roundtrip_frontend(self):
        for value in (1, "20"):
            self.assertEqual(validate_main_limit(value), int(value))
        for value in (0, 21, -1, True, 1.2, "bad"):
            with self.assertRaises(ValueError): validate_main_limit(value)
        data = {"TaskItems": [{"name": "模拟战", "option": [{"name": "模拟战分支", "sub_options": [
            {"name": "模拟战主分支推关次数", "selected_case": "20"}]}]}]}
        with patch("muv.params.instance_config", return_value=data):
            self.assertEqual(resolve_main_limit(None, {"instance": "instance-A"}), 20)
            self.assertEqual(resolve_main_limit(None, {"force_param": True, "main_limit": 2}), 2)

    def test_defeat_takes_priority_and_report_alone_is_not_a_win(self):
        self.assertEqual(battle_result([word("VICTORY", 100, 100)]), "win")
        self.assertEqual(battle_result([word("DEFEAT", 100, 100), word("VICTORY", 100, 200)]), "loss")
        self.assertEqual(battle_result([word("战斗报告", 100, 600)]), "unknown")
        self.assertEqual(battle_result([word("战斗报告", 100, 650), word("再战", 1100, 665)]), "loss")


class SimLoopTests(unittest.TestCase):
    setUp = SimQueueTests.setUp
    def test_main_and_attribute_continue_only_after_a_win(self):
        for key, count, limit, result, expected in (
            ("main", 1, 2, "win", "Sim_ClickStage"),
            ("main", 20, 20, "win", "Sim_SelectNext"),
            ("cute", 1, 1, "win", "Sim_ClickStage"),
            ("cute", 10, 1, "win", "Sim_SelectNext"),
            ("main", 1, 20, "loss", "Sim_SelectNext"),
            ("cute", 1, 1, "loss", "Sim_SelectNext"),
            ("main", 1, 20, "unknown", "Sim_SelectNext"),
        ):
            SIM_STATE.update(current=key, index=0, main_limit=limit, result=result,
                             attempts={key: count}, skip_reason=None, stop_reason=None)
            frames = iter([[word("出击准备", 1100, 665)], [word("模拟战斗", 110, 20)]])
            game = SimpleNamespace(ocr=lambda **_: next(frames), back=lambda delay: None, has=Device.has, on_main_page=lambda t:False)
            with patch("muv.actions.sim.Device", return_value=game), \
                 patch("muv.actions.sim.on_branch_page", side_effect=lambda t: t[0][0] == "模拟战斗"):
                self.assertTrue(SimReturnBranches().run(self.context, self.args))
            self.assertEqual(self.next[-1][1], expected, (key,count,result))
            self.assertEqual(SIM_STATE["index"], 0 if expected == "Sim_ClickStage" else 1)

    def test_quota_exhaustion_or_non_decrement_stops_before_team_and_start(self):
        for remaining, previous in ((0,None),(9,9),(10,9),(None,None)):
            SIM_STATE.update(current="cute", teams={"cute":"power"}, remaining={} if previous is None else {"cute":previous},
                             result="win", skip_reason=None)
            texts=[] if remaining is None else [word(f"今日还剩{remaining}次",1050,630)]
            game=SimpleNamespace(ocr=lambda **kw:texts,has=Device.has)
            with patch("muv.actions.sim.Device",return_value=game), patch("muv.actions.team.apply_team") as apply:
                self.assertTrue(SimPrepareTeam().run(self.context,self.args))
            apply.assert_not_called()
            self.assertEqual(self.next[-1][1],"Sim_ReturnBranches")

    def test_result_is_counted_once_even_if_next_button_needs_retry(self):
        SIM_STATE.update(current="main", result=None, attempts={})
        game=SimpleNamespace(shot=lambda:np.zeros((720,1280,3),dtype=np.uint8),tap=lambda *args:None,texts=Device.texts)
        with patch("PIL.Image.fromarray"):
            for _ in range(2): self.assertTrue(record_result(game,[word("DEFEAT",100,100),word("下一步",1100,665)]))
        self.assertEqual(SIM_STATE["attempts"],{"main":1})
        self.assertIn("战败",SIM_STATE["stop_reason"])


    def test_defeat_never_clicks_retry_and_home_return_continues_next_branch(self):
        SIM_STATE.update(current="main", result="loss", attempts={"main":1}, stop_reason="战败")
        clicks=[]
        game=SimpleNamespace(tap=lambda *args:clicks.append(args))
        self.assertFalse(record_result(game,[word("再次挑战",1100,665)]))
        self.assertEqual(clicks,[])
        self.assertTrue(record_result(game,[word("再次挑战",1100,665),word("返回主页",25,650)]))
        self.assertEqual(clicks[0][:2],(75,662))
        game=SimpleNamespace(ocr=lambda **_:[],on_main_page=lambda t:True)
        with patch("muv.actions.sim.Device",return_value=game):
            self.assertTrue(SimReturnBranches().run(self.context,self.args))
        self.assertEqual(SIM_STATE["index"],1)
        self.assertIsNone(SIM_STATE["current"])
        self.assertEqual(self.next[-1][1],"Sim_ToLevel")

    def test_victory_title_template_recovers_ocr_miss_but_unknown_stops(self):
        for hit,expected in ((True,"win"),(False,"unknown")):
            SIM_STATE.update(current="main",result=None,attempts={},stop_reason=None)
            game=SimpleNamespace(shot=lambda:np.zeros((720,1280,3),dtype=np.uint8),tap=lambda *args:None,
                                 texts=Device.texts,context=SimpleNamespace(run_recognition=lambda *a:SimpleNamespace(hit=hit)))
            with patch("PIL.Image.fromarray"):
                self.assertTrue(record_result(game,[word("战斗报告",100,650),word("下一步",1100,665)]))
            self.assertEqual(SIM_STATE["result"],expected)
            self.assertEqual(bool(SIM_STATE["stop_reason"]),not hit)


    def test_recovery_does_not_restart_a_defeated_branch(self):
        SIM_STATE.update(queue=["main"],index=0,current="main",result="loss",stop_reason="战败",attempts={"main":1})
        game=SimpleNamespace(shot=lambda:np.zeros((720,1280,3),dtype=np.uint8),
                             dismiss_popup=lambda im:False,ocr=lambda *a,**kw:[])
        with patch("muv.actions.sim.Device",return_value=game), patch("muv.actions.sim.on_branch_page",return_value=True):
            self.assertTrue(SimSelectBranch().run(self.context,self.args))
        self.assertEqual(SIM_STATE["index"],1)
        self.assertTrue(SIM_STATE["finished"])
        self.assertEqual(self.next[-1][1],"Sim_Finish")

    def test_main_limit_is_checked_again_before_team_or_battle(self):
        SIM_STATE.update(current="main",main_limit=2,attempts={"main":2},teams={"main":"power"})
        game=SimpleNamespace(ocr=lambda **_:[])
        with patch("muv.actions.sim.Device",return_value=game), patch("muv.actions.team.apply_team") as apply:
            self.assertTrue(SimPrepareTeam().run(self.context,self.args))
        apply.assert_not_called()
        self.assertEqual(self.next[-1][1],"Sim_ReturnBranches")

    def test_sim_team_settings_handles_none_context_and_all_unchecked_isolation(self):
        other = {"TaskItems": [{"name": "模拟战", "option": [
            {"name": "模拟战分支", "selected_cases": ["main"]},
            {"name": "模拟战编队·main", "selected_cases": ["enabled"]},
        ]}]}
        with patch("muv.params.instance_config", return_value=other):
            self.assertEqual(resolve_team_settings(None, {"instance": "A"})["main"], "power")
            all_off = SimpleNamespace(get_node_data=lambda _name: {"enabled": False})
            self.assertEqual(resolve_selection(all_off, {"instance": "A"}), [])
            self.assertTrue(all(v == "default" for v in resolve_team_settings(all_off, {"instance": "A"}).values()))

    def test_sim_sortie_pending_guard_and_no_resource_clears_pending(self):
        from muv.actions.sim import SimSortie, SimNoResource
        from muv.spending import _records, spend_record

        _records.clear()
        SIM_STATE.update(current="cute", remaining={"cute": 2})
        taps = []
        overridden = []
        ctx = SimpleNamespace(
            tasker=SimpleNamespace(stopping=False),
            get_node_data=lambda _: {"custom_action_param": {"id": "sim-op-1"}},
            override_next=lambda name, nxt: overridden.append((name, nxt)) or True,
        )
        args = SimpleNamespace(task_detail=SimpleNamespace(task_id=88), custom_action_param={})
        prep_ok = [word("关卡准备", 100, 30), word("今日还剩2次", 1050, 630), word("出击", 1100, 650)]
        game = SimpleNamespace(ocr=lambda **_: prep_ok, tap=lambda *a: taps.append(a), has=Device.has)
        with patch("muv.actions.sim.Device", return_value=game):
            self.assertTrue(SimSortie().run(ctx, args))
            self.assertIsNotNone(spend_record(ctx, args, "sim").pending)
            # pending 未确认时第二次出击必须被拦截
            self.assertFalse(SimSortie().run(ctx, args))
        self.assertEqual(len(taps), 1)

        # SimNoResource 清空 pending、置 exhausted 并点掉「取消」
        no_res_game = SimpleNamespace(
            ocr=lambda **_: [word("次数不足", 500, 300), word("取消", 480, 520)],
            tap=lambda *a: taps.append(a),
            has=Device.has,
        )
        with patch("muv.actions.sim.Device", return_value=no_res_game):
            self.assertTrue(SimNoResource().run(ctx, args))
        rec = spend_record(ctx, args, "sim")
        self.assertIsNone(rec.pending)
        self.assertTrue(rec.exhausted)
        self.assertEqual(len(taps), 2)

    def test_sim_reconciles_pending_on_reentry_and_resume_allows_sim(self):
        from muv import state
        from muv.actions.recover_actions import ResumeTask
        from muv.actions.sim import SimPlan
        from muv.spending import _records, spend_record

        _records.clear()
        SIM_STATE.clear()
        ctx = SimpleNamespace(
            tasker=SimpleNamespace(stopping=False),
            get_node_data=lambda _: {"custom_action_param": {"id": "sim-op-reconcile"}},
            set_anchor=lambda name, target: self.next.append((name, target)) or True,
        )
        args = SimpleNamespace(task_detail=SimpleNamespace(task_id=91), custom_action_param={"branches": ["cute"], "force_param": True})
        rec = spend_record(ctx, args, "sim")

        # 1) ResumeTask 允许 Sim_Run 带 sim pending 恢复，但若有其他未核销消费（如 enhance）仍应拦截
        rec.pending = ("cute", 0, 3)
        with patch("muv.actions.recover_actions.Device") as dev, \
             patch("muv.actions.recover_actions.recover_task", return_value=True) as recover, \
             patch.dict(state.GUARD, {"paused": False, "recovery_failed": False, "force_restart_next": False}):
            self.assertTrue(ResumeTask().run(ctx, SimpleNamespace(
                task_detail=SimpleNamespace(task_id=91), custom_action_param={"entry": "Sim_Run"},
            )))
            dev.assert_called_once()
            recover.assert_called_once()
            spend_record(ctx, args, "enhance").pending = ("enhance", 0, None)
            self.assertFalse(ResumeTask().run(ctx, SimpleNamespace(
                task_detail=SimpleNamespace(task_id=91), custom_action_param={"entry": "Sim_Run"},
            )))
            self.assertTrue(state.get("recovery_failed"))
        _records.clear()

        # 2) 属性分支剩余次数未减少（3 → 3）：清除 pending，允许继续出击
        rec = spend_record(ctx, args, "sim")
        SIM_STATE.update(queue=["cute"], index=0, current="cute", attempts={}, remaining={"cute": 3},
                         teams={"cute": "default"}, main_limit=1, skipped=[], completed=[], finished=False)
        rec.pending = ("cute", 0, 3)
        same_game = SimpleNamespace(
            ocr=lambda **_: [word("关卡准备", 100, 30), word("今日还剩3次", 1050, 630), word("90,000", 200, 360)],
            has=Device.has,
        )
        with patch("muv.actions.sim.Device", return_value=same_game):
            self.assertTrue(SimPrepareTeam().run(ctx, args))
        self.assertIsNone(rec.pending)
        self.assertEqual(SIM_STATE["attempts"].get("cute", 0), 0)
        self.assertEqual(self.next[-1], ("Sim_ClickGo", "Sim_ClickGo"))

        # 3) 属性分支剩余次数减少（3 → 2）：确认 pending 并计入 attempts
        rec.pending = ("cute", 0, 3)
        dec_game = SimpleNamespace(
            ocr=lambda **_: [word("关卡准备", 100, 30), word("今日还剩2次", 1050, 630), word("90,000", 200, 360)],
            has=Device.has,
        )
        with patch("muv.actions.sim.Device", return_value=dec_game):
            self.assertTrue(SimPrepareTeam().run(ctx, args))
        self.assertIsNone(rec.pending)
        self.assertEqual(SIM_STATE["attempts"].get("cute"), 1)
        self.assertEqual(SIM_STATE["remaining"].get("cute"), 2)
        self.assertEqual(self.next[-1], ("Sim_ClickGo", "Sim_ClickGo"))

        # 4) 属性分支剩余次数降为 0（1 → 0）：确认 pending 并跳过本分支返回列表
        rec.pending = ("cute", 0, 1)
        zero_game = SimpleNamespace(
            ocr=lambda **_: [word("关卡准备", 100, 30), word("今日还剩0次", 1050, 630), word("90,000", 200, 360)],
            has=Device.has,
        )
        with patch("muv.actions.sim.Device", return_value=zero_game):
            self.assertTrue(SimPrepareTeam().run(ctx, args))
        self.assertIsNone(rec.pending)
        self.assertEqual(SIM_STATE["attempts"].get("cute"), 2)
        self.assertEqual(self.next[-1], ("Sim_ClickGo", "Sim_ReturnBranches"))

        # 5) 主分支 pending（main_limit=1）：保守计 1 次并收尾本分支，不无限重试
        SIM_STATE.update(queue=["main"], index=0, current="main", attempts={}, remaining={},
                         teams={"main": "default"}, main_limit=1, skipped=[], completed=[], finished=False)
        rec.pending = ("main", 0, None)
        main_game = SimpleNamespace(
            ocr=lambda **_: [word("关卡准备", 100, 30), word("90,000", 200, 360)],
            has=Device.has,
        )
        with patch("muv.actions.sim.Device", return_value=main_game):
            self.assertTrue(SimPrepareTeam().run(ctx, args))
        self.assertIsNone(rec.pending)
        self.assertEqual(SIM_STATE["attempts"].get("main"), 1)
        self.assertEqual(self.next[-1], ("Sim_ClickGo", "Sim_ReturnBranches"))


if __name__ == "__main__":
    unittest.main()
