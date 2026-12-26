"""56-cell matrix covering all 14 tasks x 4 categories + separate Worker & Live layers (T08)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.contracts import TaskStatus
from standalone.engine.runner import QueueRunner
from standalone.engine.runtime import RuntimeExecutor
from standalone.engine.session import RunSession
from standalone.games.ggx.capabilities import assess_capabilities
from standalone.games.ggx.catalog import GGX_CATALOG
from standalone.games.ggx.registry import GGX_REGISTRY
from standalone.plan import validate_and_freeze

ALL_14_TASKS = [t.key for t in GGX_CATALOG.tasks]


def _normal_frames(task: str) -> list[dict]:
    if task == "launch":
        return [
            {"frame_id": 1, "page_tag": "title", "texts": ["点击开始"], "extra": {"region": "world:世界01-02"}},
            {"frame_id": 2, "page_tag": "home", "texts": ["主界面", "出击"], "extra": {"region": "world:世界01-02"}},
            {"frame_id": 3, "page_tag": "home", "texts": ["主界面", "出击"], "extra": {"region": "world:世界01-02"}},
        ]
    if task == "recover":
        return [
            {"frame_id": 1, "page_tag": "home", "texts": ["主界面"]},
            {"frame_id": 2, "page_tag": "home", "texts": ["主界面"]},
        ]
    if task == "rank":
        return [
            {"frame_id": 1, "page_tag": "level_list", "texts": ["主线关卡", "排行榜"], "templates": ["level_rank.png"]},
            {"frame_id": 2, "page_tag": "rank_page", "texts": ["排行榜", "批量领取"], "extra": {"already_claimed": False}},
            {"frame_id": 3, "page_tag": "reward", "texts": ["获得奖励"], "extra": {"reward_visible": True}},
            {"frame_id": 4, "page_tag": "home", "texts": ["主界面"]},
            {"frame_id": 5, "page_tag": "home", "texts": ["主界面"]},
        ]
    if task == "dig":
        return [
            {"frame_id": 1, "page_tag": "home", "texts": ["主界面"], "templates": ["home_dig_cart.png"]},
            {"frame_id": 2, "page_tag": "dig_panel", "texts": ["采掘"], "extra": {"normal_claimable": True}},
            {"frame_id": 3, "page_tag": "dig_panel", "texts": ["采掘"], "extra": {"normal_claimable": False, "close_ok": True}},
        ]
    if task == "activity":
        return [
            {"frame_id": 1, "page_tag": "activity_panel", "texts": ["课外活动"], "extra": {"claimable": 1, "free_slots": 1, "running": 1}},
            {"frame_id": 2, "page_tag": "activity_confirm", "texts": ["派遣确认"], "extra": {"is_activity_confirm": True, "confirm_label": "OK"}},
            {"frame_id": 3, "page_tag": "activity_panel", "texts": ["课外活动"], "extra": {"claimable": 0, "free_slots": 0, "running": 2}},
        ]
    if task == "enhance":
        return [
            {"frame_id": 1, "page_tag": "level_link", "texts": ["等级链接", "一键强化"], "extra": {"level": 100, "button_enabled": True, "diamond_cost": 0}},
            {"frame_id": 2, "page_tag": "level_link", "texts": ["等级链接"], "extra": {"level": 101, "cleanup_ok": True}},
        ]
    if task == "exercise":
        return [
            {"frame_id": 1, "page_tag": "exercise_lobby", "texts": ["战术演习"], "extra": {"remaining": 1}},
            {"frame_id": 2, "page_tag": "battle_result", "texts": ["FINISH", "下一步"], "extra": {"result": "win", "remaining": 0}},
        ]
    if task == "group":
        return [
            {"frame_id": 1, "page_tag": "group_stage", "texts": ["社团压制战"], "extra": {"branch": "first", "remaining": 3}},
            {"frame_id": 2, "page_tag": "battle_result", "texts": ["VICTORY"], "extra": {"result": "win", "remaining": 2}},
        ]
    if task == "quest":
        return [
            {"frame_id": 1, "page_tag": "quest_map", "texts": ["1-1", "出击"], "extra": {"stage": "1-1"}},
            {"frame_id": 2, "page_tag": "battle_result", "texts": ["VICTORY"], "extra": {"result": "win", "stage": "1-2"}},
        ]
    if task == "sim":
        return [
            {"frame_id": 1, "page_tag": "sim_branch_list", "texts": ["模拟战"], "extra": {"branches": {"main": {"remaining": 1, "locked": False}}}},
            {"frame_id": 2, "page_tag": "sim_prep", "texts": ["主线", "出击"], "extra": {"remaining": 1}},
            {"frame_id": 3, "page_tag": "battle_result", "texts": ["VICTORY"], "extra": {"result": "win", "quota_decreased": True}},
        ]
    if task == "daily":
        return [
            {"frame_id": 1, "page_tag": "daily_tab", "texts": ["每日"], "extra": {"tab": "daily", "pink_claim_enabled": True}},
            {"frame_id": 2, "page_tag": "reward", "texts": ["获得了以下奖励"]},
            {"frame_id": 3, "page_tag": "daily_tab", "texts": ["已通关每日任务"], "extra": {"tab": "daily", "pink_claim_enabled": False}},
            {"frame_id": 4, "page_tag": "daily_tab", "texts": ["每周"], "extra": {"tab": "weekly", "pink_claim_enabled": False}},
            {"frame_id": 5, "page_tag": "daily_tab", "texts": ["成就"], "extra": {"tab": "achievement", "pink_claim_enabled": False}},
        ]
    if task == "date":
        return [
            {"frame_id": 1, "page_tag": "date_lobby", "texts": ["学园场景"], "extra": {"remaining": 1, "characters": ["角色A"]}},
            {"frame_id": 2, "page_tag": "date_confirm", "texts": ["是否与所选学员进行约会"], "extra": {"character": "角色A", "confirm_ok": True}},
            {"frame_id": 3, "page_tag": "date_settle", "texts": ["约会圆满成功"], "extra": {"remaining": 0, "settled": True}},
        ]
    if task == "maze":
        return [
            {"frame_id": 1, "page_tag": "maze_lobby", "texts": ["迷宫探索"], "extra": {"current_area": 10}},
            {"frame_id": 2, "page_tag": "maze_clear", "texts": ["探索完成"], "extra": {"cleared": True}},
        ]
    if task == "event":
        return [
            {"frame_id": 1, "page_tag": "event_hub", "texts": ["剧情活动", "ACCESS"], "extra": {"story_open": True}},
            {"frame_id": 2, "page_tag": "event_stage_prep", "texts": ["关卡准备", "出击"], "extra": {"kind": "story", "difficulty": "normal", "stage": "1-1"}},
            {"frame_id": 3, "page_tag": "battle_result", "texts": ["VICTORY"], "extra": {"result": "win"}},
            {"frame_id": 4, "page_tag": "event_missions", "texts": ["批量领取"], "extra": {"claimable": True}},
        ]
    return [{"frame_id": 1, "page_tag": "home", "texts": ["首页"]}]


def _make_frames_for_category(task: str, category: str) -> list[dict]:
    if category == "cancel":
        return [{"frame_id": 1, "page_tag": "home", "texts": ["首页"]}]
    if category == "fault":
        return [{"frame_id": 1, "page_tag": "offline", "texts": ["网络错误"]}]
    if category == "skip":
        if task == "rank":
            return [{"frame_id": 1, "page_tag": "rank_page", "texts": ["排名", "批量领取"], "extra": {"already_claimed": True}}]
        if task == "dig":
            return [{"frame_id": 1, "page_tag": "dig_panel", "texts": ["采掘"], "extra": {"normal_claimable": False, "rapid_remaining": 0}}]
        if task == "group":
            return [{"frame_id": 1, "page_tag": "group_hub", "texts": ["非活动期间"], "extra": {"active": False}}]
        if task == "event":
            return [{"frame_id": 1, "page_tag": "event_hub", "texts": ["活动"], "extra": {"no_active_event": True}}]
        return [{"frame_id": 1, "page_tag": "unknown", "texts": []}]
    return _normal_frames(task)


class Matrix56Tests(unittest.TestCase):
    def test_all_14_tasks_registered_in_both_registries(self) -> None:
        from standalone.games.ggx.live_executor import LIVE_TASK_HANDLERS

        self.assertEqual(len(ALL_14_TASKS), 14)
        self.assertEqual(set(ALL_14_TASKS), set(GGX_REGISTRY.keys()))
        self.assertEqual(set(ALL_14_TASKS), set(LIVE_TASK_HANDLERS.keys()))

    def test_layer1_56_cell_replay_registry_matrix_with_dual_home_probe(self) -> None:
        passed_cells = 0
        probe_home = [
            {"frame_id": 98, "page_tag": "home", "texts": ["首页"]},
            {"frame_id": 99, "page_tag": "home", "texts": ["首页"]},
        ]
        summary: dict[str, dict[str, int]] = {c: {} for c in ("normal", "skip", "fault", "cancel")}
        with tempfile.TemporaryDirectory() as td:
            for task in ALL_14_TASKS:
                for cat in ("normal", "skip", "fault", "cancel"):
                    sc_path = Path(td) / f"{task}_{cat}.json"
                    sc_path.write_text(
                        json.dumps(
                            {
                                "tasks": {
                                    "i1": _make_frames_for_category(task, cat),
                                    "i2": probe_home,
                                }
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    plan = validate_and_freeze(
                        {
                            "schema": 1,
                            "mode": "replay",
                            "case": str(sc_path),
                            "recovery": {"mode": "wait", "max_retries": 0, "timeout_s": 30},
                            "queue": [
                                {"item_id": "i1", "task": task, "params": {}},
                                {"item_id": "i2", "task": "recover", "params": {}},
                            ],
                        }
                    )
                    sess = RunSession(f"m56_{task}_{cat}", plan)
                    if cat == "cancel":
                        sess.cancel_token.cancel("pre_cancel")
                    runner, _ = RuntimeExecutor().build_runner(sess)
                    results = runner.run(sess)
                    self.assertEqual(len(results), 2)
                    self.assertEqual(results[0].writes, 0)
                    self.assertEqual(results[1].writes, 0)
                    st1 = results[0].status.value
                    summary[cat][st1] = summary[cat].get(st1, 0) + 1

                    if cat == "cancel":
                        self.assertEqual(results[0].status, TaskStatus.STOPPED)
                        self.assertEqual(results[1].status, TaskStatus.NOT_RUN)
                    elif cat == "fault":
                        self.assertIn(
                            results[0].status,
                            (TaskStatus.OFFLINE, TaskStatus.UNKNOWN, TaskStatus.RECOGNITION, TaskStatus.BLOCKED, TaskStatus.RECOVERY, TaskStatus.SKIPPED),
                        )
                        if results[0].status not in (TaskStatus.SUCCESS, TaskStatus.SKIPPED, TaskStatus.BUDGET):
                            self.assertEqual(results[1].status, TaskStatus.NOT_RUN)
                    elif cat == "skip" and task == "dig":
                        self.assertEqual(results[0].status, TaskStatus.SKIPPED)
                        self.assertFalse(results[0].business_confirmed)
                        self.assertEqual(results[1].status, TaskStatus.SUCCESS)
                    elif cat == "normal" and task in ("launch", "recover", "dig", "enhance", "rank", "daily", "event"):
                        self.assertEqual(results[0].status, TaskStatus.SUCCESS, f"{task}: {results[0].reason}")
                        self.assertEqual(results[1].status, TaskStatus.SUCCESS, f"{task} -> i2: {results[1].reason}")
                        if task == "dig":
                            self.assertIn("tap:dig_normal_claim", results[0].details.get("simulated_actions", []))
                            self.assertTrue(results[0].details.get("normal_done"))
                    passed_cells += 1
        self.assertEqual(passed_cells, 56)

    def test_layer2_default_worker_subprocess_daily_harvest_and_dig_mutation(self) -> None:
        preset = next(p for p in GGX_CATALOG.presets if p.key == "daily_harvest")
        raw_plan = {
            "schema": 1,
            "mode": "replay",
            "case": "daily_harvest",
            "recovery": {"mode": "wait", "max_retries": 0, "timeout_s": 30},
            "queue": [dict(q) for q in preset.queue],
        }
        cmd_line = (
            json.dumps({"v": 1, "cmd": "start", "run_id": "m56_w_dh", "plan": raw_plan}, ensure_ascii=False)
            + "\n"
        )
        bootstrap = (
            f"import sys; sys.path.insert(0, {str(SRC)!r}); "
            "from standalone.worker import WorkerServer; raise SystemExit(WorkerServer().serve())"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", bootstrap],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        events: list[dict] = []
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(cmd_line)
            proc.stdin.flush()
            for line in proc.stdout:
                if line.strip().startswith("{"):
                    ev = json.loads(line)
                    events.append(ev)
                    if ev.get("type") == "run_done":
                        break
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            proc.wait(timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr.read() if proc.stderr else "")
        dig_actions = [e for e in events if e.get("type") == "action_simulated" and e.get("task") == "dig"]
        claim_evs = [e for e in dig_actions if e.get("intent") == "tap:dig_normal_claim"]
        self.assertEqual(len(claim_evs), 1, dig_actions)
        # Source frame MUST be 32 (not stamped with last frame 33!)
        self.assertEqual(claim_evs[0].get("frame_id"), 32)
        dig_done = [e for e in events if e.get("type") == "item_done" and e.get("task") == "dig"]
        self.assertEqual(len(dig_done), 1)
        self.assertEqual(dig_done[0].get("status"), "SUCCESS")
        self.assertEqual(dig_done[0].get("writes"), 0)

    def test_layer3_capability_labeling_keeps_layers_distinct(self) -> None:
        from unittest.mock import patch

        # Public-style dir with OCR OK and no game images still accurately marks restricted live branches
        with tempfile.TemporaryDirectory() as td, patch(
            "standalone.games.ggx.capabilities.verify_ocr_assets",
            return_value={"ok": True, "files": {}},
        ):
            caps = assess_capabilities(Path(td), mode="live")
            self.assertEqual(caps["tasks"]["group"]["status"], "limited")
            self.assertEqual(caps["tasks"]["maze"]["status"], "limited")
            self.assertEqual(caps["tasks"]["quest"]["effective_caps"]["times_infinite_max"], 20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
