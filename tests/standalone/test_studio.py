"""Tests for U01-U10 standalone Liquid Glass Studio, bridge, importer, and i18n."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.ledger import LedgerStore
from standalone.protocol import format_event
from standalone.studio.bridge import StudioBridge
from standalone.studio.importer import import_legacy_instance


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class StudioTests(unittest.TestCase):
    def test_u01_u02_design_spec_and_offline_assets(self) -> None:
        self.assertTrue((ROOT / "docs" / "studio-design-spec.md").is_file())
        web = ROOT / "src" / "standalone" / "studio" / "web"
        for name in ("index.html", "styles.css", "app.js", "i18n.js"):
            p = web / name
            self.assertTrue(p.is_file(), f"Missing {p}")
            text = p.read_text(encoding="utf-8")
            self.assertNotIn("http://", text, f"External URL in {name}")
            self.assertNotIn("https://", text, f"External URL in {name}")
            self.assertNotIn("desktop.html", text)

    def test_u10_five_languages_have_identical_key_sets(self) -> None:
        from standalone.games.ggx.catalog import GGX_CATALOG

        raw = (ROOT / "src" / "standalone" / "studio" / "web" / "i18n.js").read_text(encoding="utf-8")
        # Extract object literal assigned to window.STUDIO_I18N
        m = re.search(r"window\.STUDIO_I18N\s*=\s*(\{.*\});", raw, flags=re.S)
        self.assertIsNotNone(m)
        data = json.loads(m.group(1))
        self.assertEqual(set(data.keys()), {"zh-CN", "zh-TW", "en-US", "ja-JP", "ko-KR"})
        base_keys = set(data["zh-CN"].keys())
        for lang, table in data.items():
            self.assertEqual(set(table.keys()), base_keys, f"Key mismatch in {lang}")
        # Every GGX catalog string key MUST be translated across all 5 languages
        missing_cat = set(GGX_CATALOG.strings.keys()) - base_keys
        self.assertEqual(missing_cat, set(), f"Missing catalog i18n keys: {sorted(missing_cat)}")

    def test_settings_profiles_history_and_doctor_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ledger_db = d / "ledger-live.sqlite3"
            bridge = StudioBridge(data_dir=d, ledger_path=ledger_db, resource_dir=ROOT / "resource")
            try:
                boot = bridge.get_bootstrap()
                self.assertIn("settings", boot)
                self.assertIn("history", boot)
                self.assertIn("paths", boot)
                self.assertEqual(boot["settings"]["lang"], "system")
                self.assertEqual(boot["settings"]["poll_interval_ms"], 150)

                # Reject credential keys
                bad = bridge.save_settings({"password": "evil"})
                self.assertFalse(bad["ok"])
                self.assertIn("forbidden", bad["error"])

                # Save sanitized settings & verify persistence across fresh bridge instance
                saved = bridge.save_settings({
                    "lang": "en-US",
                    "theme": "dark",
                    "ui_scale": 110,
                    "poll_interval_ms": 99999,  # clamped to 2000
                    "log_max_kb": 128,
                    "log_max_files": 4,
                    "max_events": 800,
                    "screenshots_enabled": True,
                })
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["settings"]["lang"], "en-US")
                self.assertEqual(saved["settings"]["poll_interval_ms"], 2000)
                self.assertEqual(bridge.diag.max_bytes, 128 * 1024)
                self.assertEqual(bridge.diag.max_files, 4)
                self.assertTrue(bridge.diag.screenshots_enabled)
                self.assertEqual(bridge._events.maxlen, 800)

                bridge2 = StudioBridge(data_dir=d, ledger_path=ledger_db, resource_dir=ROOT / "resource")
                self.assertEqual(bridge2.get_settings()["lang"], "en-US")
                self.assertEqual(bridge2.get_settings()["theme"], "dark")
                reset = bridge2.reset_settings()
                self.assertTrue(reset["ok"])
                self.assertEqual(reset["settings"]["lang"], "system")
                bridge2.shutdown()

                # Profile rename & duplicate
                raw_plan = {
                    "schema": 1,
                    "mode": "replay",
                    "case": "pm_test",
                    "recovery": {"mode": "wait", "max_retries": 2, "timeout_s": 180},
                    "queue": [{"item_id": "i1", "task": "launch", "params": {}}],
                }
                self.assertTrue(bridge.save_profile("alpha", raw_plan)["ok"])
                dup = bridge.duplicate_profile("alpha", "")
                self.assertTrue(dup["ok"])
                self.assertEqual(dup["name"], "alpha_copy")
                ren = bridge.rename_profile("alpha_copy", "beta")
                self.assertTrue(ren["ok"])
                self.assertEqual([p["name"] for p in bridge.list_profiles()], ["alpha", "beta"])
                self.assertTrue(bridge.delete_profile("beta")["ok"])

                # Offline doctor through bridge
                if (ROOT / "resource" / "model" / "ocr" / "det.onnx").is_file():
                    doc = bridge.run_doctor("offline")
                    self.assertTrue(doc["ok"], doc)
            finally:
                bridge.shutdown()

    def test_u09_legacy_importer_matrix_and_readonly_guarantee(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            inst_a = d / "inst_a.jsonc"
            inst_b = d / "inst_b.jsonc"
            content_a = """{
                // comment and trailing comma
                "version": "0.1.7",
                "adb_path": "C:/evil/adb.exe",
                "password": "secret",
                "pipeline_override": {"Hack": {}},
                "dry_run": true,
                "CurrentTasks": ["迷宫探索<|||>Maze_Task", "模拟战<|||>Sim_Run", "学园约会<|||>Date_Task", "采掘领取<|||>Dig_Claim"],
                "TaskItems": [
                    {
                        "name": "模拟战",
                        "entry": "Sim_Run",
                        "is_checked": true,
                        "option": [{"name": "模拟战分支", "selected_cases": []}]
                    },
                    {
                        "name": "迷宫探索",
                        "entry": "Maze_Task",
                        "is_checked": true,
                        "option": [
                            {"name": "探索次数", "selected_case": "1 次"},
                            {"name": "每日兑换·技能报告I", "selected_case": "不兑换（跳过）"},
                            {"name": "每日兑换·磁盘（未开放）", "selected_case": "勇猛"},
                            {"name": "迷宫一键编队", "selected_case": "enabled", "sub_options": [{"name": "迷宫配队方式", "selected_case": "defense"}]}
                        ]
                    },
                    {
                        "name": "学园约会",
                        "entry": "Date_Task",
                        "is_checked": true,
                        "option": [
                            {"name": "约会角色", "selected_case": "鉴纯夏"},
                            {"name": "约会校区", "selected_case": "旧校区"}
                        ]
                    },
                    {
                        "name": "采掘领取",
                        "entry": "Dig_Claim",
                        "is_checked": true,
                        "option": [{"name": "领取钻石采掘", "selected_case": "是"}]
                    }
                ],
            }"""
            inst_a.write_text(content_a, encoding="utf-8")
            inst_b.write_text('{"version":"0.1.7","TaskItems":[{"entry":"Maze_Task","is_checked":true,"option":[{"name":"探索次数","selected_case":"无限循环"}]}]}', encoding="utf-8")
            sha_before = _sha256(inst_a)

            prev1 = import_legacy_instance(inst_a)
            prev2 = import_legacy_instance(inst_a)
            self.assertTrue(prev1.ok, prev1.errors)
            self.assertEqual(prev1.plan, prev2.plan)  # idempotent
            self.assertEqual(_sha256(inst_a), sha_before)  # strictly read-only

            assert prev1.plan is not None
            self.assertEqual(prev1.plan["mode"], "replay")
            order = [q["task"] for q in prev1.plan["queue"]]
            self.assertEqual(order, ["maze", "sim", "date", "dig"])

            by_task = {q["task"]: q["params"] for q in prev1.plan["queue"]}
            self.assertEqual(by_task["maze"]["loop"], 1)
            self.assertEqual(by_task["maze"]["team"], "defense")
            self.assertFalse(by_task["maze"]["auto_upgrade"])
            self.assertEqual(by_task["sim"]["branches"], [])  # explicit empty preserved!
            self.assertEqual(by_task["date"]["characters"][0], "鉴纯夏")
            self.assertEqual(by_task["dig"]["max_diamonds"], 0)  # missing budget -> 0

            diff_fields = {item["field"] for item in prev1.diff_report}
            self.assertIn("adb_path", diff_fields)
            self.assertIn("password", diff_fields)
            self.assertIn("pipeline_override", diff_fields)
            self.assertIn("每日兑换·磁盘（未开放）", diff_fields)
            self.assertIn("date.campus", diff_fields)

            # Corrupt JSONC fails cleanly with error field
            bad = d / "corrupt.jsonc"
            bad.write_text("{broken jsonc", encoding="utf-8")
            prev_bad = import_legacy_instance(bad)
            self.assertFalse(prev_bad.ok)
            self.assertEqual(prev_bad.errors[0]["field"], "jsonc")

    def test_u04_u06_u07_u08_bridge_profiles_worker_pending_and_10k_events(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ledger_db = d / "ledger-live.sqlite3"
            bridge = StudioBridge(data_dir=d, ledger_path=ledger_db)
            try:
                boot = bridge.get_bootstrap()
                self.assertEqual(boot["default_mode"], "replay")
                self.assertEqual(boot["default_preset"], "launch_replay")
                self.assertEqual(len(boot["catalog"]["tasks"]), 14)

                # Save & reload profile
                raw_plan = {
                    "schema": 1,
                    "mode": "replay",
                    "case": "tasks_all_13",
                    "recovery": {"mode": "wait", "max_retries": 2, "timeout_s": 180},
                    "queue": [
                        {"item_id": "i1", "task": "dig", "params": {"rapid": False, "max_diamonds": 0}},
                        {"item_id": "i2", "task": "daily", "params": {"allow_children": []}},
                    ],
                }
                self.assertTrue(bridge.save_profile("my_daily", raw_plan)["ok"])
                self.assertEqual([p["name"] for p in bridge.list_profiles()], ["my_daily"])

                # Validate digest matches standalone.plan.validate_and_freeze
                from standalone.plan import validate_and_freeze
                val = bridge.validate_plan(raw_plan)
                self.assertEqual(val["digest"], validate_and_freeze(raw_plan).digest)

                # Real worker replay execution & double-start guard
                started = bridge.start_run(raw_plan)
                self.assertTrue(started["ok"], started)
                dup = bridge.start_run(raw_plan)
                self.assertFalse(dup["ok"])

                for _ in range(40):
                    snap = bridge.poll_state(0)
                    if snap["status"] in ("done", "error", "stopped"):
                        break
                    time.sleep(0.05)
                self.assertEqual(snap["status"], "done")
                self.assertEqual(snap["summary"].get("SUCCESS"), 2)

                # Bounded event buffer under 10,000 simulated events
                bridge._tracker.reset("stress")
                bridge._events.clear()
                bridge._total_events = 0
                for seq in range(1, 10_001):
                    bridge._ingest_event_line(format_event("stress", seq, "step", state=f"s{seq}"))
                self.assertEqual(bridge._total_events, 10_000)
                self.assertLessEqual(len(bridge._events), 2000)

                # Pending record blocks live start & resolve does not auto-resume
                with LedgerStore(ledger_db, mode="live") as store:
                    store.begin_pending(
                        operation_id="op-ui-1",
                        run_id="r0",
                        item_id="i1",
                        anon_account_id="acct_x",
                        region="server:Asia",
                        serial="DEV-A",
                        task_kind="dig",
                        target="rapid:1",
                        period_key="2026-12-19",
                        expected_cost=50,
                    )
                self.assertEqual(bridge.get_pending()["count"], 1)
                resolved = bridge.resolve_pending("op-ui-1", "REJECTED", "manual_check", "img_ref")
                self.assertTrue(resolved["ok"])
                self.assertFalse(resolved["auto_resume"])
                self.assertEqual(bridge.get_pending()["count"], 0)
            finally:
                bridge.shutdown()

    def test_real_webview2_renders_liquid_glass_studio(self) -> None:
        import importlib.util
        import os
        import subprocess

        if importlib.util.find_spec("webview") is None:
            self.skipTest("pywebview not installed")
        from standalone.env_probe import detect_webview2

        if not detect_webview2()["available"]:
            self.skipTest("WebView2 runtime not available")

        # Run inside a standalone script subprocess so pywebview's base_uri() sees a real .py path
        # instead of `python312.zip\unittest` when embedded CPython runs `-m unittest`.
        probe_script = f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r})\n" + r'''
import json, pathlib, tempfile, time
from standalone.studio.app import launch_studio
from standalone.studio.bridge import StudioBridge

with tempfile.TemporaryDirectory() as td:
    bridge = StudioBridge(data_dir=pathlib.Path(td), ledger_path=pathlib.Path(td) / "ledger-live.sqlite3")
    bridge.save_settings({"default_device_serial": "127.0.0.1:16384", "preview_max_fps": 12})
    out = {}
    def _probe(window):
        time.sleep(0.7)
        st = window.evaluate_js("window.__STUDIO_DEBUG__.getState()")
        out["initial"] = st
        before = json.dumps(st["queueSnapshot"], sort_keys=True)
        samples = {}
        for lang in ("system", "zh-TW", "en-US", "ja-JP", "ko-KR", "zh-CN"):
            window.evaluate_js(f"window.__STUDIO_DEBUG__.setLang({lang!r})")
            samples[lang] = window.evaluate_js("window.__STUDIO_DEBUG__.getLocalizedSample()")
        out["samples"] = samples
        window.evaluate_js("window.__STUDIO_DEBUG__.setTheme('dark')")
        # Exercise all standard configuration modals and settings tabs
        modals_ok = {}
        for mid in ("settingsModal", "profilesModal", "devicesModal", "exportModal", "historyModal"):
            window.evaluate_js(f"window.__STUDIO_DEBUG__.openModal({mid!r})")
            vis = window.evaluate_js(f"!document.getElementById({mid!r}).classList.contains('hidden')")
            modals_ok[mid] = bool(vis)
            if mid == "settingsModal":
                out["preview_fps"] = window.evaluate_js("document.getElementById('setPreviewMaxFps').value")
                tabs_ok = {}
                for tb in ("general", "engine", "safety", "diagnostics", "capabilities"):
                    window.evaluate_js(f"window.__STUDIO_DEBUG__.switchSettingsTab({tb!r})")
                    tabs_ok[tb] = bool(window.evaluate_js(f"!document.querySelector('[data-spane=\"{tb}\"]').classList.contains('hidden')"))
                out["settings_tabs_ok"] = tabs_ok
            window.evaluate_js("window.__STUDIO_DEBUG__.closeModals()")
        out["modals_ok"] = modals_ok
        after = window.evaluate_js("window.__STUDIO_DEBUG__.getState()")
        out["after"] = after
        out["queue_unchanged"] = (before == json.dumps(after["queueSnapshot"], sort_keys=True))
        out["stop_rect"] = window.evaluate_js("(() => { const r = document.getElementById('btnStop').getBoundingClientRect(); return {right: r.right, bottom: r.bottom, w: window.innerWidth, h: window.innerHeight}; })()")
        # A selected physical device must never override fixture identities.
        window.evaluate_js("document.getElementById('btnStart').click()")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not bridge.get_run_history():
            time.sleep(0.1)
        out["history"] = bridge.get_run_history()
    rc = launch_studio(width=850, height=620, hidden=True, bridge=bridge, on_loaded_probe=_probe, timeout_s=25.0)
    out["rc"] = rc
    print(json.dumps(out, ensure_ascii=True))
'''
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "wv2_studio_probe.py"
            sp.write_text(probe_script, encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                [sys.executable, "-I", str(sp)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=45,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        results = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(results["rc"], 0)
        self.assertEqual(results["preview_fps"], "12")
        self.assertEqual(results["history"][0]["summary"], {"SUCCESS": 1})
        self.assertEqual(results["history"][0]["device_serial"], "")
        init = results["initial"]
        self.assertEqual(init["taskCount"], 14)
        self.assertEqual(init["mode"], "replay")
        self.assertEqual(init["caseName"], "launch_replay")
        self.assertTrue(results["queue_unchanged"])
        en = results["samples"]["en-US"]
        self.assertEqual(en["btnSettings"], "Settings")
        self.assertEqual(en["firstTaskTitle"], "Game Launch")
        self.assertEqual(en["firstPresetTitle"], "Launch Replay Only")
        ja = results["samples"]["ja-JP"]
        self.assertEqual(ja["btnSettings"], "設定")
        self.assertEqual(ja["firstTaskTitle"], "ゲーム起動")
        ko = results["samples"]["ko-KR"]
        self.assertEqual(ko["btnSettings"], "설정")
        self.assertEqual(ko["firstTaskTitle"], "게임 실행")
        self.assertTrue(all(results["modals_ok"].values()), results["modals_ok"])
        self.assertTrue(all(results["settings_tabs_ok"].values()), results["settings_tabs_ok"])
        sr = results["stop_rect"]
        self.assertLessEqual(sr["right"], sr["w"] + 2)
        self.assertLessEqual(sr["bottom"], sr["h"] + 2)


    def test_connect_local_device_validation_saved_adb_and_insert_launch_digest(self) -> None:
        from unittest.mock import patch
        from standalone.adapters.adb import AdbDevice

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            fake_adb = d / "adb.exe"
            fake_adb.write_bytes(b"stub")
            bridge = StudioBridge(data_dir=d, ledger_path=d / "ledger-live.sqlite3")
            try:
                # Reject non-loopback or bad ports
                for bad in ("192.168.1.5:16384", "localhost:0", "localhost:65536", "localhost:abc"):
                    self.assertFalse(bridge.connect_local_device(bad, str(fake_adb))["ok"])

                # Quote stripping on save_settings (both " and ')
                saved = bridge.save_settings({"adb_path": f"'{fake_adb}'"})
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["settings"]["adb_path"], str(fake_adb))

                # Falls back to saved adb_path and retries transient offline -> device
                states = iter([
                    [AdbDevice("127.0.0.1:16384", "offline")],
                    [AdbDevice("127.0.0.1:16384", "device", model="MuMu")],
                ])
                with patch("standalone.studio.bridge.connect_endpoint", return_value=(True, "connected to 127.0.0.1:16384")) as m_conn, \
                     patch("standalone.studio.bridge.list_devices", side_effect=lambda *_a, **_k: next(states)):
                    res = bridge.connect_local_device("localhost:16384", "")
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["serial"], "127.0.0.1:16384")
                m_conn.assert_called_once()

                # start_run(..., insert_launch=True) matches validate_plan(..., insert_launch=True) digest
                raw_plan = {
                    "schema": 1,
                    "mode": "replay",
                    "case": "tasks_all_13",
                    "recovery": {"mode": "wait", "max_retries": 2, "timeout_s": 180},
                    "queue": [{"item_id": "i1", "task": "dig", "params": {"rapid": False, "max_diamonds": 0}}],
                }
                val = bridge.validate_plan(raw_plan, insert_launch=True)
                self.assertTrue(val["ok"])
                self.assertEqual([it["task"] for it in val["plan"]["queue"]], ["launch", "dig"])
                started = bridge.start_run(raw_plan, val["digest"], insert_launch=True)
                self.assertTrue(started["ok"], started)
                self.assertEqual(started["digest"], val["digest"])
                for _ in range(40):
                    snap = bridge.poll_state(0)
                    if snap["status"] in ("done", "error", "stopped"):
                        break
                    time.sleep(0.05)
                self.assertEqual(snap["status"], "done")
                self.assertEqual(snap["summary"].get("SUCCESS"), 2)
            finally:
                bridge.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
