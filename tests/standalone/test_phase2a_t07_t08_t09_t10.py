"""Phase 2A regression tests covering T07, T08, T09, and T10."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.vision.types import Box, TextMatch
from standalone.contracts import PlanValidationError, QueueItem, TaskStatus
from standalone.engine.cancel import CancelCoordinator
from standalone.engine.dispatch import DELIVERY_SENT_OK, WriteGate
from standalone.engine.runtime import RuntimeExecutor
from standalone.engine.session import RunSession
from standalone.env_probe import detect_webview2
from standalone.games.ggx import live_executor as ggx
from standalone.games.ggx.capabilities import assess_capabilities, check_plan_live_compatibility
from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE, FrameObservation, classify_frame
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.tasks.dig import run_dig
from standalone.plan import validate_and_freeze
from standalone.studio.bridge import StudioBridge


class _FakeClock:
    def __init__(self, start_ms: int = 0) -> None:
        self.now = start_ms

    def __call__(self) -> int:
        return self.now

    def advance(self, ms: int) -> None:
        self.now += ms


class _FakeLock:
    is_held = True


def _make_frame(fid: int, *labels: tuple[str, int, int], fg: str = DEFAULT_GAME_PACKAGE) -> ggx.LiveFrame:
    texts = tuple(TextMatch(t, Box(x - 20, y - 10, 40, 20), 0.99) for t, x, y in labels)
    obs = FrameObservation(
        frame_id=fid,
        device_serial="DEV-A",
        foreground_package=fg,
        texts=texts,
        nav_home_match=None,
        nav_home_template_available=True,
        source="synthetic",
    )
    cls = classify_frame(obs, expected_package=DEFAULT_GAME_PACKAGE)
    return ggx.LiveFrame(
        frame_id=fid,
        image_bgr=np.full((720, 1280, 3), (125, 40, 230), dtype=np.uint8),
        serial="DEV-A",
        foreground_package=fg,
        texts=texts,
        nav_home_match=None,
        nav_home_template_available=True,
        classification=cls,
        obs=obs,
        backend="fake",
    )


def _make_home_frame(fid: int, *extra: tuple[str, int, int]) -> ggx.LiveFrame:
    return _make_frame(
        fid,
        ("RANK 64", 120, 40),
        ("总战力 500000", 260, 40),
        ("首页", 440, 670),
        ("社团", 550, 670),
        ("剧情", 660, 670),
        ("关卡", 770, 670),
        ("礼物", 1210, 180),
        ("任务", 1210, 260),
        ("好友", 1210, 340),
        *extra,
    )


def _make_live_session(clock: _FakeClock | None = None) -> ggx.LiveRuntimeSession:
    coord = CancelCoordinator()
    with patch.object(ggx.LiveRuntimeSession, "_resolve_adb", return_value=Path("FAKE")):
        sess = ggx.LiveRuntimeSession(
            mode="live",
            serial="DEV-A",
            allowed_tasks=["launch", "recover"],
            cancel_token=coord.token,
            cancel_coord=coord,
            clock_ms=clock,
        )
    sess.gate = WriteGate(
        lock=_FakeLock(),  # type: ignore[arg-type]
        bound_serial="DEV-A",
        expected_package=DEFAULT_GAME_PACKAGE,
        generation=sess.generation,
        cancel_token=coord.token,
        granted_permissions=frozenset({ggx.PILOT_RETURN_HOME_PERMISSION, ggx.NAV_PERM, "live.launch", "live.recover"}),
        write_cb=lambda _it: DELIVERY_SENT_OK,
        clock_ms=sess._clock_ms,
    )
    sess.sleep_cancellable = lambda s: (clock.advance(int(s * 1000)) if clock else None) or True  # type: ignore[method-assign]
    return sess


class T07CapabilitiesAndParamsTests(unittest.TestCase):
    def test_capabilities_across_three_resource_environments(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1) Missing OCR models -> all 14 unavailable
            empty_res = Path(td) / "empty"
            empty_res.mkdir()
            c_empty = assess_capabilities(empty_res, mode="live")
            self.assertFalse(c_empty["ocr_ok"])
            self.assertEqual(c_empty["summary"]["unavailable"], 14)

            # 2) Public resources (OCR present, no game images) -> templates flagged, OCR fallbacks listed
            pub_res = Path(td) / "public"
            pub_res.mkdir()
            with patch("standalone.games.ggx.capabilities.verify_ocr_assets", return_value={"ok": True, "files": {}}):
                c_pub = assess_capabilities(pub_res, mode="live")
            self.assertTrue(c_pub["ocr_ok"])
            self.assertFalse(c_pub["game_images_present"])
            self.assertEqual(c_pub["summary"]["unavailable"], 0)
            self.assertEqual(c_pub["tasks"]["group"]["status"], "limited")
            self.assertEqual(c_pub["tasks"]["maze"]["status"], "limited")
            self.assertEqual(c_pub["tasks"]["quest"]["effective_caps"]["times_infinite_max"], 20)
            self.assertTrue(c_pub["tasks"]["rank"]["missing_templates"])

            # 3) Full local resources -> templates present, rank/dig/sim available
            full_res = Path(td) / "full"
            for rel in ("image/nav_home.png", "image/level_rank.png", "image/home_dig_cart.png", "image/sim/victory.png", "date_avatars/a.png"):
                p = full_res / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"png")
            with patch("standalone.games.ggx.capabilities.verify_ocr_assets", return_value={"ok": True, "files": {}}):
                c_full = assess_capabilities(full_res, mode="live")
            self.assertEqual(c_full["tasks"]["rank"]["status"], "available")
            self.assertEqual(c_full["tasks"]["dig"]["status"], "available")
            self.assertEqual(c_full["tasks"]["date"]["status"], "available")
            self.assertEqual(c_full["tasks"]["group"]["status"], "limited")
            self.assertEqual(c_full["tasks"]["maze"]["status"], "limited")

    def test_live_rejects_unsupported_params_while_replay_allows_them(self) -> None:
        base_auth = {
            "confirmed": True,
            "account_confirmed": True,
            "allowed_tasks": ["maze", "group", "recover"],
            "allowed_capabilities": [],
        }
        unsupported_cases = [
            {"recovery": {"mode": "wait", "max_retries": 2, "timeout_s": 60}, "queue": [{"item_id": "m1", "task": "maze", "params": {}}]},
            {"queue": [{"item_id": "m1", "task": "maze", "params": {"area": 50}}]},
            {"queue": [{"item_id": "m1", "task": "maze", "params": {"loop": 3}}]},
            {"queue": [{"item_id": "m1", "task": "maze", "params": {"hp_threshold": 50}}]},
            {"queue": [{"item_id": "g1", "task": "group", "params": {"branches": ["challenge"]}}]},
            {"queue": [{"item_id": "g1", "task": "group", "params": {"difficulty": "HARD"}}]},
            {"queue": [{"item_id": "g1", "task": "group", "params": {"teams": {"first": "power"}}}]},
        ]
        for body in unsupported_cases:
            live_plan = {"schema": 1, "mode": "live", "device": {"serial": "DEV-A"}, "authorization": base_auth, **body}
            with self.assertRaises(PlanValidationError, msg=str(body)):
                validate_and_freeze(live_plan)
            # Compatibility diff reports exact differences for old profiles
            self.assertTrue(check_plan_live_compatibility(live_plan), body)
            # Replay still allows those params for demonstration
            replay_plan = {"schema": 1, "mode": "replay", "case": "maze_farm", **body}
            if body.get("recovery"):
                replay_plan["recovery"] = body["recovery"]
            frozen = validate_and_freeze(replay_plan)
            self.assertEqual(frozen.mode, "replay")

    def test_launch_region_verified_and_recover_honors_timeout(self) -> None:
        sess = _make_live_session()
        seq = iter([_make_home_frame(1), _make_home_frame(2)])
        sess.capture_and_read = lambda **_kw: next(seq)  # type: ignore[method-assign]
        out_block = ggx.LIVE_TASK_HANDLERS["launch"](sess, QueueItem("l1", "launch", {"region": "world:世界01-02"}))
        self.assertEqual(out_block.status, TaskStatus.BLOCKED)
        self.assertEqual(out_block.reason, "launch_region_unverified")
        self.assertTrue(out_block.details["halt_queue"])

        seq_ok = iter([_make_home_frame(3, ("世界01-02", 640, 500)), _make_home_frame(4)])
        sess.capture_and_read = lambda **_kw: next(seq_ok)  # type: ignore[method-assign]
        out_ok = ggx.LIVE_TASK_HANDLERS["launch"](sess, QueueItem("l2", "launch", {"region": "world:世界01-02"}))
        self.assertEqual(out_ok.status, TaskStatus.SUCCESS)

        clock = _FakeClock(0)
        s_rec = _make_live_session(clock=clock)
        s_rec.capture_and_read = lambda **_kw: _make_frame(1, ("LOADING", 640, 360))  # type: ignore[method-assign]
        out_rec = ggx.LIVE_TASK_HANDLERS["recover"](s_rec, QueueItem("rec1", "recover", {"mode": "wait", "timeout_s": 10}))
        self.assertEqual(out_rec.status, TaskStatus.RECOVERY)
        self.assertEqual(out_rec.reason, "recover_wait_timeout")
        self.assertGreaterEqual(out_rec.details["waited_ms"], 10_000)

    def test_i18n_five_locales_symmetric_with_new_keys(self) -> None:
        txt = (SRC / "standalone" / "studio" / "web" / "i18n.js").read_text(encoding="utf-8")
        locales = ("zh-CN", "zh-TW", "en-US", "ja-JP", "ko-KR")
        key_sets: dict[str, set[str]] = {}
        for i, loc in enumerate(locales):
            m = re.search(rf'"{re.escape(loc)}":\s*\{{(.*?)\n  \}}', txt, re.DOTALL)
            self.assertIsNotNone(m, f"Missing locale {loc}")
            keys = set(re.findall(r'^\s*"([^"]+)":', m.group(1), re.MULTILINE))
            key_sets[loc] = keys
        ref = key_sets["zh-CN"]
        for loc in locales[1:]:
            self.assertEqual(key_sets[loc], ref, f"Key mismatch in {loc}")
        for required in ("toast.copy_failed", "toast.pending_detected", "cap.status.limited", "observe.no_device", "log.gap_warning"):
            self.assertIn(required, ref)


class T08DigAndActionFramesTests(unittest.TestCase):
    def test_dig_distinguishes_true_false_and_missing_field(self) -> None:
        # Missing field -> RECOGNITION, NOT confirmed
        r_miss = run_dig(TaskContext(), [TaskFrame(1, page_tag="dig_panel", extra={})])
        self.assertEqual(r_miss.status, TaskStatus.RECOGNITION)
        self.assertEqual(r_miss.reason, "dig_normal_field_missing")
        self.assertFalse(r_miss.business_confirmed)

        # Explicit False -> SKIPPED, NOT confirmed
        r_skip = run_dig(TaskContext(), [TaskFrame(1, page_tag="dig_panel", extra={"normal_claimable": False})])
        self.assertEqual(r_skip.status, TaskStatus.SKIPPED)
        self.assertFalse(r_skip.business_confirmed)

        # Explicit True -> emits tap:dig_normal_claim with source frame_id
        r_ok = run_dig(
            TaskContext(),
            [
                TaskFrame(31, page_tag="home", templates=("home_dig_cart.png",)),
                TaskFrame(32, page_tag="dig_panel", extra={"normal_claimable": True}),
                TaskFrame(33, page_tag="dig_panel", extra={"normal_claimable": False}),
            ],
        )
        self.assertEqual(r_ok.status, TaskStatus.SUCCESS)
        self.assertTrue(r_ok.business_confirmed)
        self.assertIn(("tap:dig_normal_claim", 32), r_ok.action_frames)
        self.assertIn(("tap:dig_cart", 31), r_ok.action_frames)


class T09DraftSeparationAndObserveTests(unittest.TestCase):
    def test_save_rename_duplicate_reload_strips_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            br = StudioBridge(data_dir=Path(td), ledger_path=Path(td) / "l.sqlite3")
            try:
                confirmed_plan = {
                    "schema": 1,
                    "mode": "live",
                    "device": {"serial": "DEV-A", "adb_path": "", "label": ""},
                    "authorization": {
                        "confirmed": True,
                        "account_confirmed": True,
                        "allowed_tasks": ["rank"],
                        "allowed_capabilities": [],
                    },
                    "queue": [{"item_id": "r1", "task": "rank", "params": {}}],
                }
                s_res = br.save_profile("rank_draft", confirmed_plan)
                self.assertTrue(s_res["ok"], s_res)
                raw_saved = json.loads(Path(s_res["path"]).read_text(encoding="utf-8"))
                self.assertNotIn("authorization", raw_saved)

                dup = br.duplicate_profile("rank_draft", "rank_draft_copy")
                self.assertTrue(dup["ok"])
                ren = br.rename_profile("rank_draft_copy", "rank_draft_renamed")
                self.assertTrue(ren["ok"])
                loaded = br.list_profiles()
                self.assertTrue(all("authorization" not in p["plan"] for p in loaded))
            finally:
                br.shutdown()

    def test_observe_three_states_zero_writes(self) -> None:
        # 1) No device
        plan_no_dev = validate_and_freeze({"schema": 1, "mode": "observe", "case": "", "queue": [{"item_id": "o1", "task": "rank", "params": {}}]})
        s1 = RunSession("obs1", plan_no_dev)
        r1, _ = RuntimeExecutor().build_runner(s1)
        out1 = r1.run(s1)
        self.assertEqual(out1[0].writes, 0)
        self.assertEqual(out1[0].details["observe_state"], "no_device")

        # 2) Wrong foreground & 3) Valid game frame
        sess = _make_live_session()
        sess.capture_and_read = lambda **_kw: _make_frame(1, fg="com.other.app")  # type: ignore[method-assign]
        out_wf = sess.observe_once(QueueItem("o2", "rank", {}))
        self.assertEqual(out_wf.writes, 0)
        self.assertEqual(out_wf.details["observe_state"], "wrong_foreground")

        sess.capture_and_read = lambda **_kw: _make_home_frame(2)  # type: ignore[method-assign]
        out_ok = sess.observe_once(QueueItem("o3", "rank", {}))
        self.assertEqual(out_ok.writes, 0)
        self.assertEqual(out_ok.details["observe_state"], "valid_game_frame")


class T10LogDrainAndGapTests(unittest.TestCase):
    def test_bridge_poll_state_pagination_and_first_read_gap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            br = StudioBridge(data_dir=Path(td), ledger_path=Path(td) / "l.sqlite3", max_events=500)
            try:
                for total in (299, 300, 301, 600, 601):
                    with br._lock:
                        br._events.clear()
                        br._run_id = f"r_{total}"
                        br._status = "done"
                        for seq in range(1, total + 1):
                            br._events.append({
                                "v": 1,
                                "run_id": f"r_{total}",
                                "seq": seq,
                                "type": "run_done" if seq == total else "step",
                            })
                        br._total_events = total
                    collected: list[dict] = []
                    cursor = 0
                    pages = 0
                    while True:
                        pages += 1
                        snap = br.poll_state(cursor)
                        collected.extend(snap["events"])
                        cursor = snap["next_seq"]
                        if not snap["has_more"]:
                            break
                        self.assertLess(pages, 10)
                    expected = min(total, 500)
                    self.assertEqual(len(collected), expected)
                    self.assertEqual(collected[-1]["type"], "run_done")
                    if total > 500:
                        first_snap = br.poll_state(0)
                        self.assertTrue(first_snap["gap_detected"])
                        self.assertEqual(first_snap["gap_range"], [1, total - 500])
            finally:
                br.shutdown()

    def test_real_app_js_poller_drains_301_and_601_in_webview2(self) -> None:
        wv2 = detect_webview2()
        if not wv2["available"]:
            self.skipTest("WebView2 runtime not available")
        import subprocess

        script = rf"""
import json, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, {str(SRC)!r})
from standalone.studio.app import launch_studio
from standalone.studio.bridge import StudioBridge

probe_out = {{}}
def probe(window):
    js = '''
    (async () => {{
      const out = {{}};
      for (const total of [299, 300, 301, 600, 601]) {{
        window.__muvLogPoller.reset('run_' + total);
        const fakeApi = {{
          async poll_state(since) {{
            const start = since + 1;
            const end = Math.min(total, since + 300);
            const evs = [];
            for (let i = start; i <= end; i++) {{
              evs.push({{v:1, run_id:'run_' + total, seq:i, type: i === total ? 'run_done' : 'step'}});
            }}
            return {{status:'done', run_id:'run_' + total, elapsed_ms:10, total_events:total, events:evs, next_seq:end >= start ? end : since, has_more: end < total, gap_detected:false, results:{{}}}};
          }}
        }};
        await window.__muvLogPoller.pollUntilDrained(fakeApi, 'run_' + total);
        out[total] = window.__muvLogPoller.getState();
      }}
      window.__muvLogPoller.reset('run_stall');
      const stallApi = {{ async poll_state(s) {{ return {{status:'done', run_id:'run_stall', elapsed_ms:1, total_events:5, events:[], next_seq:s, has_more:true, gap_detected:false, results:{{}}}}; }} }};
      out.stall = await window.__muvLogPoller.pollUntilDrained(stallApi, 'run_stall');
      window.__muvLogPoller.reset('run_new');
      const staleInfo = window.__muvLogPoller.ingestPollSnapshot({{status:'done', run_id:'run_old', seq:1, events:[{{seq:1,type:'run_done'}}], next_seq:1, has_more:false}}, 'run_new');
      out.stale_ignored = Boolean(staleInfo.ignored);
      return out;
    }})()
    '''
    window.evaluate_js("window.__muvTestRes = null; (" + js + ").then(r => window.__muvTestRes = JSON.stringify(r));")
    for _ in range(60):
        val = window.evaluate_js("window.__muvTestRes")
        if val:
            probe_out["data"] = json.loads(val)
            break
        time.sleep(0.05)

with tempfile.TemporaryDirectory() as td:
    br = StudioBridge(data_dir=Path(td), ledger_path=Path(td) / "l.sqlite3")
    rc = launch_studio(hidden=True, bridge=br, on_loaded_probe=probe, timeout_s=15.0)
print(json.dumps({{"rc": rc, **probe_out}}))
"""
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=25,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(parsed["rc"], 0)
        self.assertIn("data", parsed, parsed)
        data = parsed["data"]
        for total in ("299", "300", "301", "600", "601"):
            self.assertEqual(data[total]["eventCount"], int(total), data[total])
            self.assertEqual(data[total]["lastEventType"], "run_done", data[total])
        self.assertTrue(data["stall"]["stalled"])
        self.assertTrue(data["stale_ignored"])


if __name__ == "__main__":
    unittest.main()
