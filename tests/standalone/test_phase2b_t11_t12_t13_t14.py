"""Phase 2B tests covering T11 (daily separation), T12 (ROI/monitor), T13 (build/CI/acceptance), T14 (updater/soak)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
TOOLS = ROOT / "tools"
for _p in (str(SRC), str(TOOLS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import numpy as np

from standalone.adapters.device_lock import UserWriterLock
from standalone.adapters.ledger import LedgerStore, default_ledger_path
from standalone.adapters.vision.types import Box, TextMatch, VisionResult, VisionStatus
from standalone.contracts import QueueItem, TaskStatus
from standalone.engine.dispatch import DELIVERY_SENT_OK, DELIVERY_SENT_UNKNOWN
from standalone.engine.session import ItemOutcome
from standalone.games.ggx import live_executor as le
from standalone.updater import UpdateError, UpdateRejectedError, recover_interrupted_switch, stage_and_apply_update
import build_standalone as bs
import run_soak_test
import verify_package_acceptance as vpa


def _lbl(text: str, x: int, y: int) -> TextMatch:
    return TextMatch(text, Box(max(0, x - 25), max(0, y - 12), 50, 24), 0.99)


def _daily_img(*, active_daily: bool = True, active_weekly: bool = False, active_ach: bool = False, btn_enabled: bool = False) -> np.ndarray:
    img = np.zeros((720, 1280, 3), dtype=np.uint8)
    if active_daily:
        img[240:310, 15:150] = (255, 155, 12)
    if active_weekly:
        img[310:380, 15:150] = (255, 155, 12)
    if active_ach:
        img[380:450, 15:150] = (255, 155, 12)
    if btn_enabled:
        img[640:690, 1040:1250] = (130, 45, 255)
    else:
        img[640:690, 1040:1250] = (95, 37, 156)
    return img


def _make_stub_zip(path: Path, *, marker: str = "v2", extra: dict[str, bytes] | None = None) -> str:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("MuvStudio/python/python.exe", b"stub")
        zf.writestr("MuvStudio/MuvStudio.bat", b"@echo off\n")
        zf.writestr("MuvStudio/manifest.json", json.dumps({"version": marker}).encode("utf-8"))
        for k, v in (extra or {}).items():
            zf.writestr(k, v)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestT11DailySeparation(unittest.TestCase):
    def test_pending_detail_states_and_cross_row_guards(self) -> None:
        # Inactive tab
        f_inactive = le.LiveFrame(1, _daily_img(active_daily=False), "fake", "game", (_lbl("每日", 80, 275), _lbl("模拟战", 320, 263), _lbl("0/1", 500, 326)), None, False, None, None)
        self.assertEqual(le._daily_pending_detail(f_inactive, "sim_main"), (False, None, "tab_not_active"))

        # Completed banner
        f_done = le.LiveFrame(2, _daily_img(), "fake", "game", (_lbl("每日", 80, 275), _lbl("已通关每日任务", 640, 360)), None, False, None, None)
        self.assertEqual(le._daily_pending_detail(f_done, "sim_main"), (False, None, "completed"))

        # Real 720p same-card layout (dy = +63, x = 500)
        f_def = le.LiveFrame(3, _daily_img(), "fake", "game", (_lbl("每日", 80, 275), _lbl("模拟战", 320, 263), _lbl("0/1", 500, 326)), None, False, None, None)
        self.assertEqual(le._daily_pending_detail(f_def, "sim_main"), (True, (0, 1), "deficit"))

        # Cross-row bleed blocked by intervening card title
        f_cross = le.LiveFrame(
            4,
            _daily_img(),
            "fake",
            "game",
            (
                _lbl("每日", 80, 275),
                _lbl("模拟战", 320, 263),
                _lbl("进行普通采掘任务", 320, 305),
                _lbl("0/1", 500, 326),
            ),
            None,
            False,
            None,
            None,
        )
        self.assertEqual(le._daily_pending_detail(f_cross, "sim_main"), (False, None, "recognition_insufficient"))

        # Multiple progress fractions in band -> ambiguous
        f_multi = le.LiveFrame(
            5,
            _daily_img(),
            "fake",
            "game",
            (_lbl("每日", 80, 275), _lbl("模拟战", 320, 263), _lbl("1/1", 430, 326), _lbl("0/1", 560, 326)),
            None,
            False,
            None,
            None,
        )
        self.assertEqual(le._daily_pending_detail(f_multi, "sim_main"), (False, None, "recognition_insufficient"))

        # Paid row excluded
        f_paid = le.LiveFrame(
            6,
            _daily_img(),
            "fake",
            "game",
            (_lbl("每日", 80, 275), _lbl("快速采掘 钻石", 320, 263), _lbl("0/1", 500, 326)),
            None,
            False,
            None,
            None,
        )
        self.assertEqual(le._daily_pending_detail(f_paid, "dig_normal"), (False, None, "completed"))

    def test_daily_two_frame_checks_and_summary(self) -> None:
        img = _daily_img(active_daily=True)
        f1 = le.LiveFrame(10, img, "fake", "game", (_lbl("每日", 80, 275), _lbl("每周", 80, 345), _lbl("成就", 80, 415), _lbl("模拟战", 320, 263), _lbl("0/1", 500, 326)), None, False, None, None)
        f2_same_id = le.LiveFrame(10, img, "fake", "game", f1.texts, None, False, None, None)
        f2_changed = le.LiveFrame(11, img, "fake", "game", (_lbl("每日", 80, 275), _lbl("每周", 80, 345), _lbl("成就", 80, 415), _lbl("模拟战", 320, 263), _lbl("1/1", 500, 326)), None, False, None, None)
        f_weekly = le.LiveFrame(12, _daily_img(active_daily=False, active_weekly=True, btn_enabled=False), "fake", "game", (_lbl("每日", 80, 275), _lbl("每周", 80, 345), _lbl("成就", 80, 415), _lbl("已通关", 600, 300)), None, False, None, None)
        f_ach = le.LiveFrame(13, _daily_img(active_daily=False, active_ach=True, btn_enabled=False), "fake", "game", (_lbl("每日", 80, 275), _lbl("每周", 80, 345), _lbl("成就", 80, 415), _lbl("已通关", 600, 300)), None, False, None, None)

        def _make_live(frames):
            it = iter(frames)
            live = Mock(total_writes=0, allowed_tasks={"daily", "sim"}, allowed_capabilities={"daily.allow_children"}, daily_attempted=set())
            live.cancel_token.is_cancelled = False
            live.ensure_home.return_value = (True, f1, 0)
            live.tap.return_value = (True, "ok")
            live.capture_and_read.side_effect = lambda **_kw: next(it)
            live.sleep_cancellable.return_value = True
            return live

        # Case 1: non-incrementing frame_id -> recognition_insufficient, claim missing without completion -> claim_button_unrecognized
        item = QueueItem("d1", "daily", {"allow_children": ["sim_main"]})
        live1 = _make_live([f1, f2_same_id, f_weekly, f_weekly, f_ach, f_ach])
        res1 = le._run_live_daily(live1, item)
        self.assertEqual(res1.status, TaskStatus.RECOGNITION)
        self.assertEqual(res1.details["children"]["sim_main"], "recognition_insufficient")
        self.assertEqual(res1.details["children"]["dig_normal"], "unauthorized")
        self.assertEqual(res1.details["tabs"]["daily"], "claim_button_unrecognized")
        self.assertIn("summary_breakdown", res1.details)
        self.assertIn("未授权", res1.details["summary_text"])

        # Case 2: progress changed between frame 10 and frame 11 -> progress_changed
        live2 = _make_live([f1, f2_changed, f_weekly, f_weekly, f_ach, f_ach])
        res2 = le._run_live_daily(live2, item)
        self.assertEqual(res2.details["children"]["sim_main"], "progress_changed")
        self.assertIn("进度变化", res2.details["summary_text"])

    def test_daily_claim_sent_unknown_preserves_pending(self) -> None:
        img = _daily_img(active_daily=True, btn_enabled=True)
        f_daily = le.LiveFrame(1, img, "fake", "game", (_lbl("每日", 80, 275), _lbl("批量领取", 1148, 664)), None, False, None, None)
        live = Mock(total_writes=0, allowed_tasks={"daily"}, allowed_capabilities=set(), daily_attempted=set())
        live.cancel_token.is_cancelled = False
        live.ensure_home.return_value = (True, f_daily, 0)
        live.tap.return_value = (True, "ok")
        live.capture_and_read.return_value = f_daily
        live.scoped_op_id.return_value = "acct:jp:daily:tab_daily:2026-12-27"
        live.begin_op.return_value = "CREATED"
        live.sleep_cancellable.return_value = True
        live.tap_delivery.return_value = (DELIVERY_SENT_UNKNOWN, DELIVERY_SENT_UNKNOWN)
        res = le._run_live_daily(live, QueueItem("d2", "daily", {}))
        self.assertEqual(res.status, TaskStatus.UNKNOWN)
        self.assertEqual(res.pending_operation_id, "acct:jp:daily:tab_daily:2026-12-27")
        self.assertFalse(res.cleanup_ok)
        self.assertTrue(res.details.get("halt_queue"))
        live.unknown_op.assert_called_once()

    def test_daily_reopen_requires_active_tab(self) -> None:
        img_act = _daily_img(active_daily=True)
        img_inact = _daily_img(active_daily=False)
        f1 = le.LiveFrame(1, img_act, "fake", "game", (_lbl("每日", 80, 275), _lbl("模拟战", 320, 263), _lbl("0/1", 500, 326)), None, False, None, None)
        f2 = le.LiveFrame(2, img_act, "fake", "game", f1.texts, None, False, None, None)
        f_reopen_inactive = le.LiveFrame(3, img_inact, "fake", "game", (_lbl("每日", 80, 275),), None, False, None, None)
        live = Mock(total_writes=0, allowed_tasks={"daily", "sim"}, allowed_capabilities={"daily.allow_children"}, daily_attempted=set())
        live.cancel_token.is_cancelled = False
        live.ensure_home.return_value = (True, f1, 0)
        live.tap.return_value = (True, "ok")
        seq = iter([f1, f2] + [f_reopen_inactive] * 20)
        live.capture_and_read.side_effect = lambda **_kw: next(seq)
        live.sleep_cancellable.return_value = True
        child_ok = Mock(return_value=ItemOutcome("d3:sim_main", "sim", TaskStatus.SUCCESS, "ok", 1, 1, cleanup_ok=True))
        with patch.dict(le.LIVE_TASK_HANDLERS, {"sim": child_ok}):
            res = le._run_live_daily(live, QueueItem("d3", "daily", {"allow_children": ["sim_main"]}))
        self.assertEqual(res.status, TaskStatus.RECOGNITION)
        self.assertEqual(res.reason, "daily_tab_lost")


class TestT12RoiAndMonitorMeasure(unittest.TestCase):
    def test_probe_daily_rois_readonly(self) -> None:
        img = np.zeros((720, 1280, 3), dtype=np.uint8)
        fake_ocr = Mock()
        fake_ocr.recognize_regions.return_value = VisionResult(
            frame_id=7,
            status=VisionStatus.HIT,
            matches=(_lbl("每日", 80, 275), _lbl("批量领取", 1148, 664)),
            score=0.99,
        )
        out = le.probe_daily_rois_readonly(fake_ocr, img, frame_id=7)
        self.assertTrue(out["ok"])
        self.assertTrue(out["should_full_recheck"])
        self.assertEqual(out["tab_texts"], ["每日"])
        self.assertEqual(out["claim_texts"], ["批量领取"])
        self.assertEqual(out["device_writes"], 0)
        fake_ocr.recognize_regions.assert_called_once()
        # No OCR -> safe fallback requiring full recheck
        no_ocr = le.probe_daily_rois_readonly(None, img, frame_id=8)
        self.assertFalse(no_ocr["ok"])
        self.assertTrue(no_ocr["should_full_recheck"])

    def test_measure_monitor_offline_synthetic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "measure.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(TOOLS / "measure_monitor.py"),
                    "--offline-synthetic",
                    "--fps",
                    "0",
                    "5",
                    "30",
                    "--script-intervals",
                    "1000",
                    "250",
                    "--seconds",
                    "0.2",
                    "--output",
                    str(out_json),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rows = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(rows), 6)
            for row in rows:
                for key in (
                    "capture_ms",
                    "encode_ms",
                    "capture_end_to_reader",
                    "webview_display_ms",
                    "fixed_ocr",
                    "ocr_p95_degradation_pct",
                    "degradation_exceeds_10pct",
                    "dropped",
                    "stale_polls",
                    "cpu_core_percent",
                    "initial",
                    "final",
                    "device_writes",
                ):
                    self.assertIn(key, row)
                self.assertEqual(row["device_writes"], 0)
                self.assertIsNone(row["webview_display_ms"])


class TestT13ProvenanceAcceptanceAndDocs(unittest.TestCase):
    def test_build_provenance_and_source_manifest(self) -> None:
        self.assertIn("tools/build_public.py", bs.SOURCE_FILES)
        self.assertIn("tools/verify_package_acceptance.py", bs.SOURCE_FILES)
        self.assertIn("tools/public", bs.SOURCE_DIRS)
        prov = bs._collect_git_provenance(ROOT)
        for key in ("source_commit", "source_dirty", "source_diff_sha256", "lockfile_sha256", "build_id"):
            self.assertIn(key, prov)
        self.assertTrue(prov["build_id"])

    def test_verify_package_acceptance_mismatch_and_purity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_zip = root / "MuvStudio-v0.2.0a3-win-x64.zip"
            sha = _make_stub_zip(good_zip)
            with self.assertRaises(ValueError):
                vpa.verify_package(good_zip, expected_sha256="0" * 64, run_runtime_checks=False)

            bad_zip = root / "MuvStudio-dirty.zip"
            bad_sha = _make_stub_zip(bad_zip, extra={"MuvStudio/resource/image/foo.png": b"png", "MuvStudio/logs/a.log": b"log"})
            rep_bad = vpa.verify_package(bad_zip, expected_sha256=bad_sha, run_runtime_checks=False)
            self.assertFalse(rep_bad["ok"])
            self.assertTrue(len(rep_bad["purity_violations"]) >= 2)

            rep_ok = vpa.verify_package(good_zip, expected_sha256=sha, run_runtime_checks=False)
            self.assertTrue(rep_ok["ok"])
            self.assertEqual(rep_ok["purity_violations"], [])

    def test_ci_workflow_and_docs_updated(self) -> None:
        wf = ROOT / ".github" / "workflows" / "standalone-offline-ci.yml"
        self.assertTrue(wf.is_file())
        wf_text = wf.read_text(encoding="utf-8")
        self.assertIn("windows-latest", wf_text)
        self.assertIn("check_standalone.py", wf_text)
        matrix_doc = (ROOT / "docs" / "standalone-coverage-matrix.md").read_text(encoding="utf-8")
        self.assertIn("test_matrix_56.py", matrix_doc)
        self.assertIn("game_images=false", matrix_doc)


class TestT14UpdaterSafetyAndMixedSoak(unittest.TestCase):
    def test_updater_five_safety_gates_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zpath = root / "MuvStudio-v0.2.0-win-x64.zip"
            sha = _make_stub_zip(zpath, marker="v2")
            current = root / "MuvStudio"
            current.mkdir()
            (current / "manifest.json").write_text('{"version":"v1"}', encoding="utf-8")
            fake_local = root / "localappdata"
            fake_local.mkdir()
            lock_p = root / "writer.lock"

            with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_local)}):
                # 1. Default ledger with pending op (ledger_path=None)
                def_db = default_ledger_path("live")
                with LedgerStore(def_db, mode="live") as st:
                    st.begin_pending(
                        operation_id="def_pending",
                        run_id="r1",
                        item_id="i1",
                        anon_account_id="a",
                        region="jp",
                        serial="s",
                        task_kind="dig",
                        target="t",
                        period_key="2026-12-27",
                    )
                with self.assertRaises(UpdateRejectedError):
                    stage_and_apply_update(zpath, expected_sha256=sha, install_parent=root, current_dir=current, lock_path=lock_p)

                # 2. Explicit ledger with pending op
                exp_db = root / "explicit.sqlite3"
                with LedgerStore(exp_db, mode="live") as st:
                    st.begin_pending(
                        operation_id="exp_pending",
                        run_id="r1",
                        item_id="i1",
                        anon_account_id="a",
                        region="jp",
                        serial="s",
                        task_kind="dig",
                        target="t",
                        period_key="2026-12-27",
                    )
                with self.assertRaises(UpdateRejectedError):
                    stage_and_apply_update(zpath, expected_sha256=sha, install_parent=root, current_dir=current, ledger_path=exp_db, lock_path=lock_p)

                # 3. Corrupt ledger
                bad_db = root / "corrupt.sqlite3"
                bad_db.write_bytes(b"not-a-sqlite-db")
                with self.assertRaises(UpdateRejectedError):
                    stage_and_apply_update(zpath, expected_sha256=sha, install_parent=root, current_dir=current, ledger_path=bad_db, lock_path=lock_p)

                # 4. Running check True
                clean_db = root / "clean.sqlite3"
                with self.assertRaises(UpdateRejectedError):
                    stage_and_apply_update(
                        zpath,
                        expected_sha256=sha,
                        install_parent=root,
                        current_dir=current,
                        ledger_path=clean_db,
                        lock_path=lock_p,
                        is_running_check=lambda: True,
                    )

                # 5. Global writer lock held
                holder = UserWriterLock(lock_p)
                holder.acquire(session_id="busy", generation=1, serial="s", adb_path="adb")
                try:
                    with self.assertRaises(UpdateRejectedError):
                        stage_and_apply_update(zpath, expected_sha256=sha, install_parent=root, current_dir=current, ledger_path=clean_db, lock_path=lock_p)
                finally:
                    holder.release()

                # SHA-256 mismatch
                with self.assertRaises(UpdateRejectedError):
                    stage_and_apply_update(zpath, expected_sha256="f" * 64, install_parent=root, current_dir=current, ledger_path=clean_db, lock_path=lock_p)

                # Mid-switch failure rollback
                def _boom(_cur: Path, _stage: Path, _bak: Path) -> None:
                    raise OSError("interrupted")

                with self.assertRaises(UpdateError):
                    stage_and_apply_update(zpath, expected_sha256=sha, install_parent=root, current_dir=current, ledger_path=clean_db, lock_path=lock_p, switcher=_boom)
                self.assertEqual((current / "manifest.json").read_text(encoding="utf-8"), '{"version":"v1"}')

            # recover_interrupted_switch restores newest backup when current is missing
            bak = root / "MuvStudio.bak-20261227000001"
            current.rename(bak)
            rec = recover_interrupted_switch(root, "MuvStudio")
            self.assertTrue(rec["recovered"])
            self.assertEqual((current / "manifest.json").read_text(encoding="utf-8"), '{"version":"v1"}')

    def test_mixed_live_handler_soak_100_rounds(self) -> None:
        rep = run_soak_test.run_mixed_live_handler_soak(rounds=100, sample_every=25)
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["duplicate_submits"], 0)
        self.assertEqual(rep["lost_pending_ids"], [])
        self.assertGreater(rep["pending_retained"], 0)
        self.assertLessEqual(rep["thread_delta"], 2)


if __name__ == "__main__":
    unittest.main()
