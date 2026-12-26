"""Regression cases derived from live transitions. No ADB required."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from standalone.contracts import TaskStatus
from standalone.engine.cadence import CadenceScheduler
from standalone.engine.steps import FakeMonotonicClock, StepConfig, StepDecision, StepExecutor
from standalone.games.ggx.pages.return_home import _level_list_frame, run_return_home
from standalone.games.ggx.shared.battle import classify_battle_result
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.tasks.date import run_date
from standalone.games.ggx.tasks.daily import run_daily
from standalone.games.ggx.tasks.dig import run_dig
from standalone.games.ggx.tasks.enhance import run_enhance
from standalone.games.ggx.tasks.exercise import run_exercise
from standalone.games.ggx.tasks.maze import AreaSelector, run_maze
from standalone.games.ggx.tasks.quest import run_quest
from standalone.games.ggx.tasks.sim import run_sim


def frame(tag, **extra):
    return TaskFrame(1, page_tag=tag, extra=extra)


WIN = TaskFrame(2, page_tag="battle_result", texts=("VICTORY",))


class LiveTransitions(unittest.TestCase):
    def test_daily_one_dismissal_until_tab_is_verified(self):
        claim = frame("daily_tab", tab="daily", pink_claim_enabled=True)
        reward = TaskFrame(2, page_tag="reward", texts=("获得了以下奖励",))
        again = TaskFrame(3, page_tag="reward", texts=reward.texts)
        result = run_daily(TaskContext(), [claim, claim, reward, again])
        self.assertEqual(result.actions, ("tap:daily_claim:daily", "tap:daily_dismiss_reward"))
        self.assertEqual(result.status, TaskStatus.UNKNOWN)
        self.assertFalse(result.business_confirmed)

    def test_slow_setting_never_extends_deadline(self):
        clock = FakeMonotonicClock()
        result = StepExecutor().run(
            observe_fn=lambda: 1, frame_id_fn=int,
            decide_fn=lambda *_: StepDecision("WAIT", "loading"),
            act_fn=lambda *_: self.fail("unexpected action"),
            clock=clock, cadence=CadenceScheduler(1000), config=StepConfig(deadline_ms=350))
        self.assertEqual(result.elapsed_ms, 350)
        self.assertEqual(len(result.traces), 1)

    def test_no_action_after_slow_ocr_or_from_reused_frame(self):
        for slow in (False, True):
            clock = FakeMonotonicClock()
            def decide(*_):
                if slow:
                    clock.sleep_ms(551)
                return StepDecision("ACT" if clock.now_ms() else "WAIT")
            res = StepExecutor().run(
                observe_fn=lambda: 1, frame_id_fn=int, decide_fn=decide,
                act_fn=lambda *_: self.fail("stale write"), clock=clock,
                config=StepConfig(deadline_ms=550))
            self.assertEqual(res.actions_sent, 0)

    def test_area_arrow_requires_stable_new_number(self):
        selector = AreaSelector(59)
        def read(fid, area, ms):
            return selector.observe(TaskFrame(fid, page_tag="maze_lobby",
                                             extra={"current_area": area, "monotonic_ms": ms}))
        self.assertEqual(read(1, 58, 0), "right")
        self.assertEqual(read(2, 58, 100), "wait")
        self.assertEqual(read(3, 59, 140), "wait")
        self.assertEqual(read(4, 59, 290), "wait")
        self.assertEqual(read(4, 59, 330), "wait")
        self.assertEqual(read(5, 59, 350), "ready")

    def test_balance_requires_new_verified_team_before_sortie(self):
        menu = TaskFrame(1, page_tag="sim_branch_list", extra={"branches": {"smart": {"remaining": 6}}})
        extra = dict(branch="smart", remaining=6, stage=25)
        prep = TaskFrame(2, page_tag="sim_prep", extra=extra)
        ok = TaskFrame(3, page_tag="sim_prep", extra=dict(extra, team_mode="balance", team_verified=True))
        def run(post):
            return run_sim(TaskContext(), [menu, prep, prep, post], branches=("smart",), teams={"smart": "balance"})
        self.assertEqual(run(ok).actions, ("tap:sim_branch:smart", "tap:auto_team_balance", "tap:sim_sortie:smart"))
        for error in ("The operation has timed out.", "mono-io-layer-error (111)", "网络连接错误"):
            blocked = run(TaskFrame(3, page_tag="sim_prep", texts=(error,), extra=ok.extra))
            self.assertEqual(blocked.status, TaskStatus.BLOCKED)
            self.assertEqual(blocked.actions, ("tap:sim_branch:smart", "tap:auto_team_balance"))

    def test_level_up_after_temporary_return_to_campus(self):
        result = run_date(TaskContext(), [
            frame("date_campus", remaining=3, candidates=["A"]),
            frame("date_confirm", character="A", remaining=3),
            frame("date_settle", character="A", remaining_after=2),
            frame("date_campus", remaining=2, candidates=["B"]),
            frame("date_campus", remaining=2, candidates=["B"], popup_blocking=True),
            frame("date_campus", remaining=2, candidates=["C"], settlement_cleared=True),
        ], times=2)
        self.assertNotIn("tap:date_select:B", result.actions)
        self.assertEqual(result.actions[-1], "tap:date_select:C")

    def test_sale_masks_victory(self):
        result = classify_battle_result(TaskFrame(2, texts=("VICTORY", "FLASH SALE", "350")))
        self.assertEqual(result.result, "unknown")

    def test_free_mining_then_paid_quote(self):
        initial = frame("dig_panel", normal_claimable=False, remaining=3, diamond_cost=0)
        dialog = TaskFrame(2, page_tag="dig_rapid_confirm", extra={"diamond_cost": 0})
        same = TaskFrame(3, page_tag="dig_panel", extra={"remaining": 3})
        after = TaskFrame(4, page_tag="dig_panel", extra={"remaining": 2, "diamond_cost": 50})
        res = run_dig(TaskContext(), [initial, initial, dialog, dialog, same, after], rapid=True)
        self.assertEqual(res.actions, ("tap:dig_speed_open", "tap:dig_speed_confirm"))
        self.assertEqual(res.status, TaskStatus.BUDGET)
        self.assertEqual(res.details["rapid_spent"], 0)
        self.assertEqual(res.details["rapid_done"], 1)
        for fid, price in ((1, 0), (2, 50), (2, None)):
            changed = TaskFrame(fid, page_tag="dig_rapid_confirm", extra={"diamond_cost": price})
            blocked = run_dig(TaskContext(), [initial, changed], rapid=True)
            self.assertEqual(blocked.actions, ("tap:dig_speed_open",))
            self.assertEqual(blocked.status, TaskStatus.BLOCKED)

    def test_repeated_mining_panel_never_settles(self):
        ready = frame("dig_panel", normal_claimable=True)
        result = run_dig(TaskContext(), [ready, ready])
        self.assertEqual(result.status, TaskStatus.UNKNOWN)
        self.assertEqual(result.actions, ("tap:dig_normal_claim",))

    def test_maze_resume_and_discard_are_not_completion(self):
        lobby = frame("maze_lobby", current_area=58)
        resume = frame("maze_lobby", mid_run_resume=True, resume_stage="shop")
        result = run_maze(TaskContext(), [lobby, lobby, resume, resume, frame("maze_shop"),
                                           frame("maze_shop", discard_ore_confirm=True)])
        self.assertEqual(result.status, TaskStatus.BLOCKED)
        self.assertEqual(result.writes, 2)
        self.assertFalse(result.business_confirmed)

    def test_exercise_skip_once_and_reject_stale_post_result(self):
        prep = frame("exercise_prep", remaining=4)
        battle = frame("battle", skip_visible=True)
        result = run_exercise(TaskContext(), [prep, battle, battle, WIN, prep])
        self.assertEqual(result.status, TaskStatus.UNKNOWN)
        self.assertEqual(result.actions.count("tap:exercise_skip"), 1)
        self.assertEqual(result.actions.count("tap:exercise_sortie:4"), 1)

    def test_exercise_needs_result(self):
        result = run_exercise(TaskContext(), [frame("exercise_prep", remaining=i) for i in (1, 0)])
        self.assertEqual(result.status, TaskStatus.UNKNOWN)

    def test_sim_attribute_uses_full_quota_without_repeat(self):
        frames = []
        for rem in range(10, 0, -1):
            menu = frame("sim_branch_list", branches={"aggressive": {"remaining": rem}})
            prep = frame("sim_prep", remaining=rem, branch="aggressive")
            frames.extend([menu, menu, prep, prep, WIN, WIN])
        res = run_sim(TaskContext(), frames, branches=("aggressive",))
        self.assertEqual(res.details["wins"]["aggressive"], 10)
        for action in ("sim_branch:aggressive", "sim_sortie:aggressive", "sim_victory_next"):
            self.assertEqual(res.actions.count("tap:" + action), 10)

    def test_sim_no_counter_requires_new_stage(self):
        menu = frame("sim_branch_list", branches={"main": {"locked": False}})
        prep = frame("sim_prep", stage=76)
        res = run_sim(TaskContext(), [menu, prep, WIN, menu, prep], main_limit=2)
        self.assertEqual(res.status, TaskStatus.BLOCKED)
        self.assertEqual(res.actions.count("tap:sim_sortie:main"), 1)

    def test_sim_defeat_never_retries(self):
        menu = frame("sim_branch_list", branches={"smart": {"remaining": 6}})
        prep = frame("sim_prep", branch="smart", remaining=6)
        defeat = TaskFrame(3, page_tag="battle_result", texts=("DEFEAT", "再战"))
        res = run_sim(TaskContext(), [menu, prep, defeat, menu, prep], branches=("smart",))
        self.assertEqual(res.actions.count("tap:sim_sortie:smart"), 1)
        self.assertNotIn("tap:sim_victory_next", res.actions)
        self.assertFalse(res.business_confirmed)

    def test_quest_team_popup(self):
        res = run_quest(TaskContext(), [frame("quest_prep", stage="5-21", popup_blocking=True)])
        self.assertEqual(res.writes, 0)

    def test_date_target_and_quota(self):
        campus = frame("date_campus", remaining=5, candidates=["A", "B"])
        wrong = run_date(TaskContext(), [campus, frame("date_confirm", character="B")])
        self.assertEqual(wrong.status, TaskStatus.BLOCKED)
        confirm = frame("date_confirm", character="A")
        result = run_date(TaskContext(), [campus, campus, confirm, confirm, frame("date_settle", remaining_after=5)])
        self.assertEqual(result.actions, ("tap:date_select:A", "tap:date_confirm:A"))
        self.assertEqual(result.status, TaskStatus.UNKNOWN)

    def test_enhance_one_level_required(self):
        for level in (80, 81, 82, None):
            res = run_enhance(TaskContext(), [
                frame("level_link", level=80, button_enabled=True),
                frame("level_link", level=level, success_toast=True),
            ])
            self.assertEqual(res.business_confirmed, level == 81)
            self.assertEqual(res.writes, 1)

    def test_no_extra_wait_after_slow_recognition(self):
        clock = FakeMonotonicClock()
        starts = []

        def observe():
            starts.append(clock.now_ms())
            clock.sleep_ms(210)
            return len(starts)

        StepExecutor().run(observe_fn=observe, frame_id_fn=int, clock=clock,
                           decide_fn=lambda *_: StepDecision("DONE", "ready"),
                           act_fn=lambda *_: self.fail("unexpected action"),
                           config=StepConfig(poll_interval_ms=150))
        self.assertEqual(starts, [0, 210])

    def test_recheck_deadline_and_duplicate(self):
        for delay, fid in ((160, 2), (0, 1)):
            clk = FakeMonotonicClock()

            def check():
                clk.sleep_ms(delay)
                return _level_list_frame(fid)

            res = run_return_home(case_id="stale", expected_serial="DEV-A", clock=clk,
                                  observe_fn=lambda: _level_list_frame(1), recheck_fn=check,
                                  config=StepConfig(deadline_ms=150))
            self.assertEqual(res["writes"], 0)
            self.assertEqual(res["status"], "BLOCKED")

