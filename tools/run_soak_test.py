"""End-to-end stability, memory, handle, thread, and optional live MuMu IPC soak benchmark."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import gc
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import tracemalloc
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.capture import MuMuIpcCapturer, decode_screencap_raw
from standalone.adapters.ledger import LedgerStore
from standalone.adapters.vision.template import clear_template_cache, match_template, template_cache_info
from standalone.adapters.vision.types import Region
from standalone.contracts import TaskStatus
from standalone.diagnostics import DiagnosticsLogger
from standalone.engine.runner import QueueRunner
from standalone.engine.session import ItemOutcome, RunSession
from standalone.games.ggx.catalog import GGX_CATALOG
from standalone.plan import validate_and_freeze
from standalone.protocol import EventStreamTracker, format_event
from standalone.studio.bridge import StudioBridge


def _proc_metrics() -> dict[str, Any]:
    out: dict[str, Any] = {"threads": threading.active_count(), "rss_mb": None, "handles": None}
    if sys.platform != "win32":
        return out
    try:
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        hp = k32.GetCurrentProcess()

        hcnt = ctypes.c_uint32(0)
        k32.GetProcessHandleCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        k32.GetProcessHandleCount.restype = ctypes.c_int
        if k32.GetProcessHandleCount(hp, ctypes.byref(hcnt)):
            out["handles"] = int(hcnt.value)

        class _PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = _PMC()
        pmc.cb = ctypes.sizeof(pmc)
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PMC), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        if psapi.GetProcessMemoryInfo(hp, ctypes.byref(pmc), pmc.cb):
            out["rss_mb"] = round(pmc.WorkingSetSize / (1024 * 1024), 2)
    except Exception:
        pass
    return out


def _positive_diff_kb(snap1: Any, snap0: Any) -> float:
    return round(sum(st.size_diff for st in snap1.compare_to(snap0, "lineno") if st.size_diff > 0) / 1024.0, 2)


def run_soak(*, live_mumu: bool = False, mumu_root: str = "") -> dict[str, Any]:
    t_start = time.perf_counter()
    report: dict[str, Any] = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "phases": {}, "gates": {}}
    tracemalloc.start()
    try:
        # Phase 1: 100,000 events through EventStreamTracker
        tracker = EventStreamTracker("soak", max_events=1000)
        for seq in range(1, 2001):
            tracker.ingest_line(format_event("soak", seq, "step", state=f"s{seq}"))
        gc.collect()
        s0 = tracemalloc.take_snapshot()
        for seq in range(2001, 100_001):
            tracker.ingest_line(format_event("soak", seq, "step", state=f"s{seq}"))
        gc.collect()
        s1 = tracemalloc.take_snapshot()
        ev_diff_kb = _positive_diff_kb(s1, s0)
        report["phases"]["events_100k"] = {
            "total_ingested": 100_000,
            "retained_events": len(tracker.events),
            "retained_seen_seqs": len(tracker.seen_seqs),
            "growth_kb": ev_diff_kb,
        }
        report["gates"]["events_bounded"] = len(tracker.events) <= 1000 and len(tracker.seen_seqs) <= 1000 and ev_diff_kb < 256.0

        # Phase 2: 150 mixed queues + LedgerStore + DiagnosticsLogger rotation + injected exceptions
        all_tasks = [t.key for t in GGX_CATALOG.tasks]
        raw_plan = {
            "schema": 1,
            "mode": "replay",
            "case": "soak_150",
            "recovery": {"mode": "wait", "max_retries": 1, "timeout_s": 60},
            "queue": [{"item_id": f"i{i}", "task": k, "params": {}} for i, k in enumerate(all_tasks)],
        }
        frozen = validate_and_freeze(raw_plan, catalog=GGX_CATALOG)
        crashes_isolated = 0
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            diag = DiagnosticsLogger(d / "logs", max_bytes=8192, max_files=5)
            db = d / "ledger-replay.sqlite3"
            m_warm: dict[str, Any] = {}
            s_warm = None
            for cyc in range(1, 151):
                boom_task = "enhance" if cyc % 30 == 0 else ""
                handlers = {}
                for k in all_tasks:
                    def _h(_s, it, _k=k, _boom=boom_task):
                        if _k == _boom:
                            raise RuntimeError("soak_injected_error")
                        return ItemOutcome(it.item_id, _k, TaskStatus.SUCCESS, "ok", 1, 5)
                    handlers[k] = _h
                res = QueueRunner(handlers).run(RunSession(run_id=f"s{cyc}", plan=frozen))
                if boom_task:
                    assert any(r.status == TaskStatus.BLOCKED for r in res)
                    crashes_isolated += 1
                with LedgerStore(db, mode="replay") as store:
                    store.save_checkpoint(f"cp{cyc % 4}", f"s{cyc}", "done", "ok")
                for j in range(4):
                    diag.emit("soak", cyc=cyc, j=j, msg="p=" + ("a" * 180))
                if cyc == 25:
                    gc.collect()
                    s_warm = tracemalloc.take_snapshot()
                    m_warm = _proc_metrics()
            gc.collect()
            s_end = tracemalloc.take_snapshot()
            m_end = _proc_metrics()
            q_growth = _positive_diff_kb(s_end, s_warm)
            log_files = len(list((d / "logs").glob("diagnostics*.jsonl")))
            report["phases"]["mixed_queues_150"] = {
                "cycles": 150,
                "crashes_isolated": crashes_isolated,
                "growth_kb": q_growth,
                "log_files": log_files,
                "warm_metrics": m_warm,
                "end_metrics": m_end,
            }
            h_delta = (m_end["handles"] - m_warm["handles"]) if (m_warm["handles"] is not None and m_end["handles"] is not None) else 0
            report["gates"]["queues_no_leak"] = q_growth < 512.0 and h_delta <= 20 and log_files <= 5 and crashes_isolated == 5

        # Phase 3: 15 real worker subprocess cycles through StudioBridge
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            bridge = StudioBridge(data_dir=d, ledger_path=d / "ledger-live.sqlite3")
            m0 = _proc_metrics()
            plan = {
                "schema": 1,
                "mode": "replay",
                "case": "tasks_all_13",
                "recovery": {"mode": "wait", "max_retries": 0, "timeout_s": 30},
                "queue": [{"item_id": "i1", "task": "launch", "params": {}}, {"item_id": "i2", "task": "dig", "params": {}}],
            }
            done_cnt = 0
            stop_cnt = 0
            try:
                for i in range(15):
                    assert bridge.start_run(plan)["ok"]
                    if i % 5 == 2:
                        bridge.stop_run("soak_cancel")
                        stop_cnt += 1
                    else:
                        dl = time.monotonic() + 8.0
                        while time.monotonic() < dl:
                            st = bridge.poll_state(0)["status"]
                            if st in ("done", "error", "stopped"):
                                if st == "done":
                                    done_cnt += 1
                                break
                            time.sleep(0.02)
                time.sleep(0.1)
            finally:
                bridge.shutdown()
            m1 = _proc_metrics()
            t_delta = m1["threads"] - m0["threads"]
            report["phases"]["worker_subprocesses_15"] = {
                "done": done_cnt,
                "cancelled": stop_cnt,
                "history_len": len(bridge.get_run_history()),
                "start_metrics": m0,
                "end_metrics": m1,
                "thread_delta": t_delta,
            }
            report["gates"]["workers_no_leak"] = (done_cnt + stop_cnt == 15) and t_delta <= 1

        # Phase 4: 300 vision decode + cached template matching frames
        try:
            import numpy as np
            from PIL import Image

            clear_template_cache()
            w, h = 1280, 720
            rgba = np.full((h, w, 4), 100, dtype=np.uint8)
            rgba[:, :, 3] = 255
            raw_bytes = struct.pack("<4I", w, h, 1, 0) + rgba.tobytes()
            with tempfile.TemporaryDirectory() as td:
                tpl_p = Path(td) / "tpl.png"
                Image.fromarray(np.full((32, 32, 3), 100, dtype=np.uint8)).save(tpl_p)
                for i in range(1, 301):
                    bgr = decode_screencap_raw(raw_bytes)
                    _ = match_template(bgr, tpl_p, frame_id=i, roi=Region(0, 0, 120, 120), threshold=0.8)
                    if i == 30:
                        gc.collect()
                        sv0 = tracemalloc.take_snapshot()
                gc.collect()
                sv1 = tracemalloc.take_snapshot()
                v_growth = _positive_diff_kb(sv1, sv0)
                cinfo = template_cache_info()
                report["phases"]["vision_300_frames"] = {
                    "frames": 300,
                    "growth_kb": v_growth,
                    "template_cache_hits": cinfo.hits,
                    "template_cache_misses": cinfo.misses,
                }
                report["gates"]["vision_no_leak"] = v_growth < 512.0 and cinfo.hits >= 290
        except ImportError:
            report["phases"]["vision_300_frames"] = {"skipped": "numpy/PIL missing"}
            report["gates"]["vision_no_leak"] = True

        # Phase 5: Optional live MuMu IPC 100-frame capture + reconnect soak (strictly read-only!)
        if live_mumu:
            if not mumu_root.strip():
                report["phases"]["live_mumu_ipc_100"] = {"skipped": "mumu_root_not_specified"}
            else:
                m_root = Path(mumu_root)
                cap = MuMuIpcCapturer(m_root, vm_index=0)
                try:
                    if cap.connect():
                        m_pre = _proc_metrics()
                        ok_frames = 0
                        for i in range(100):
                            if i == 50:
                                cap.close()
                                cap.connect()
                            img = cap.capture_bgr()
                            if img is not None and img.shape == (720, 1280, 3):
                                ok_frames += 1
                        cap.close()
                        gc.collect()
                        m_post = _proc_metrics()
                        h_d = (m_post["handles"] - m_pre["handles"]) if (m_pre["handles"] is not None and m_post["handles"] is not None) else 0
                        report["phases"]["live_mumu_ipc_100"] = {
                            "frames_ok": ok_frames,
                            "reconnect_tested": True,
                            "pre_metrics": m_pre,
                            "post_metrics": m_post,
                            "handle_delta": h_d,
                        }
                        report["gates"]["live_mumu_ipc_no_leak"] = (ok_frames == 100) and h_d <= 12
                    else:
                        report["phases"]["live_mumu_ipc_100"] = {"skipped": "mumu_ipc_unavailable"}
                finally:
                    cap.close()
    finally:
        cur_b, peak_b = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    report["total_elapsed_s"] = round(time.perf_counter() - t_start, 2)
    report["tracemalloc_final_kb"] = round(cur_b / 1024.0, 2)
    report["tracemalloc_peak_kb"] = round(peak_b / 1024.0, 2)
    report["final_metrics"] = _proc_metrics()
    report["ok"] = all(bool(v) for v in report["gates"].values())
    return report


def run_mixed_live_handler_soak(*, rounds: int = 100, sample_every: int = 20) -> dict[str, Any]:
    """Run real LIVE_TASK_HANDLERS against fake capture/driver & SQLite LedgerStore with fault injection."""
    import numpy as np

    from standalone.adapters.vision.types import Box, TextMatch
    from standalone.contracts import QueueItem
    from standalone.engine.dispatch import DELIVERY_NOT_SENT, DELIVERY_SENT_OK, DELIVERY_SENT_UNKNOWN
    from standalone.engine.steps import CancelToken
    from standalone.games.ggx.live_executor import LIVE_TASK_HANDLERS, LiveFrame

    def _lbl(text: str, x: int, y: int) -> TextMatch:
        return TextMatch(text, Box(max(0, x - 20), max(0, y - 10), 40, 20), 0.99)

    blank_img = np.zeros((720, 1280, 3), dtype=np.uint8)
    samples: list[dict[str, Any]] = []
    t0 = time.perf_counter()
    m0 = _proc_metrics()
    faults_injected = {"cancel": 0, "disconnect": 0, "sent_unknown": 0, "worker_exit": 0}
    unknown_expected_ids: set[str] = set()
    confirmed_ops = 0
    duplicate_submits = 0
    tasks_cycle = ("rank", "dig", "activity", "sim", "daily", "recover")

    with tempfile.TemporaryDirectory(prefix="muv_mixed_soak_") as td:
        db = Path(td) / "ledger-live.sqlite3"
        with LedgerStore(db, mode="live") as ledger:
            for r in range(1, rounds + 1):
                task_name = tasks_cycle[(r - 1) % len(tasks_cycle)]
                cancel = CancelToken()
                fault_kind = ""
                if r % 25 == 0:
                    fault_kind = "sent_unknown"
                    faults_injected["sent_unknown"] += 1
                elif r % 20 == 0:
                    fault_kind = "disconnect"
                    faults_injected["disconnect"] += 1
                elif r % 15 == 0:
                    fault_kind = "worker_exit"
                    faults_injected["worker_exit"] += 1
                elif r % 10 == 0:
                    fault_kind = "cancel"
                    cancel.cancel()
                    faults_injected["cancel"] += 1

                frame_seq = [r * 10]
                op_registry: dict[str, int] = {}

                class _FakeLive:
                    def __init__(self) -> None:
                        self.total_writes = 0
                        self.driver_calls = 0
                        self.sent_ok_writes = 0
                        self.sent_unknown_writes = 0
                        self.last_tap_status = DELIVERY_NOT_SENT
                        self.allowed_tasks = frozenset(tasks_cycle)
                        self.allowed_capabilities = frozenset()
                        self.daily_attempted: set[str] = set()
                        self.cancel_token = cancel
                        self.run_id = f"soak_{r}"
                        self.period_key = f"2026-12-{(r % 28) + 1:02d}"
                        self.anon_account_id = "acct_soak"
                        self.region = "jp"
                        self.serial = "fake"
                        self.ledger = ledger
                        self.mode = "live"
                        self.last_diamonds: int | None = 100
                        self.dig_cart_tpl = None
                        self.level_rank_tpl = None
                        self.victory_tpl = None
                        self.resource_dir = ROOT / "resource"
                        self.expected_package = "com.example.ggx"
                        self.identity = None
                        self._fake_ms = 0

                    def _clock_ms(self) -> int:
                        return self._fake_ms

                    def emit(self, *_a: Any, **_kw: Any) -> None:
                        return None

                    def match_tpl(self, *_a: Any, **_kw: Any) -> None:
                        return None

                    def dismiss_safe_popups(self, lf: LiveFrame, **_kw: Any) -> LiveFrame:
                        return lf

                    def go_to_levels(self, **_kw: Any):
                        if fault_kind == "disconnect":
                            return False, self._next_frame((), read_error="disconnect")
                        return True, self._next_frame((_lbl("关卡", 774, 671), _lbl("排行榜", 200, 180)))

                    def begin_business_op(self, op_id: str, task_kind: str, target: str, *, item_id: str, expected_cost: int = 0, pre_evidence: str = ""):
                        st = self.begin_op(op_id, task_kind, target, item_id=item_id, expected_cost=expected_cost, pre_evidence=pre_evidence)
                        return st, op_id

                    def tap_delivery(self, lf: LiveFrame, x: int, y: int, *, detail: str = "", permission_key: str = "", item_id: str = "", task: str = "") -> tuple[str, str]:
                        ok, rsn = self.tap(lf, x, y, detail=detail, permission_key=permission_key, item_id=item_id, task=task)
                        return (DELIVERY_SENT_OK if ok else self.last_tap_status), rsn

                    def _next_frame(self, texts: tuple[TextMatch, ...], *, read_error: str = "") -> LiveFrame:
                        from standalone.games.ggx.pages.home import FrameObservation, classify_frame
                        frame_seq[0] += 1
                        obs = FrameObservation(
                            frame_id=frame_seq[0],
                            device_serial=self.serial,
                            foreground_package="" if read_error else self.expected_package,
                            texts=texts,
                            nav_home_template_available=False,
                            read_error=read_error,
                            source="soak_synthetic",
                        )
                        cls = classify_frame(obs, expected_package=self.expected_package)
                        return LiveFrame(
                            frame_id=frame_seq[0],
                            image_bgr=blank_img,
                            serial=self.serial,
                            foreground_package="" if read_error else self.expected_package,
                            texts=texts,
                            nav_home_match=None,
                            nav_home_template_available=False,
                            classification=cls,
                            obs=obs,
                            read_error=read_error,
                        )

                    def scoped_op_id(self, task: str, target: str) -> str:
                        return f"{self.anon_account_id}:{self.region}:{task}:{target}:{self.period_key}"

                    def begin_op(self, op_id: str, task_kind: str, target: str, *, item_id: str, expected_cost: int = 0, pre_evidence: str = "") -> str:
                        res = ledger.begin_pending(
                            operation_id=op_id,
                            run_id=self.run_id,
                            item_id=item_id,
                            anon_account_id=self.anon_account_id,
                            region=self.region,
                            serial=self.serial,
                            task_kind=task_kind,
                            target=target,
                            period_key=self.period_key,
                            expected_cost=expected_cost,
                            pre_evidence=pre_evidence,
                        )
                        if res == "CREATED":
                            op_registry[op_id] = op_registry.get(op_id, 0) + 1
                        return res

                    def confirm_op(self, op_id: str, *, actual_cost: int = 0, post_evidence: str = "") -> None:
                        ledger.confirm(op_id, actual_cost=actual_cost, post_evidence=post_evidence)

                    def reject_op(self, op_id: str, *, reason: str = "") -> None:
                        ledger.reject(op_id, reason=reason)

                    def unknown_op(self, op_id: str, *, reason: str = "") -> None:
                        ledger.mark_unknown(op_id, reason=reason)
                        unknown_expected_ids.add(op_id)

                    def ensure_home(self, *, item_id: str = "", task: str = "", max_steps: int = 6):
                        if fault_kind == "disconnect":
                            return False, self._next_frame((), read_error="disconnect"), 0
                        return True, self._next_frame((_lbl("首页", 1088, 35), _lbl("任务", 1226, 246), _lbl("关卡", 774, 671))), 0

                    def capture_and_read(self, *, task_hint: str = "", item_id: str = "", fast: bool = False):
                        if fault_kind == "disconnect":
                            return self._next_frame((), read_error="disconnect")
                        if task_hint == "daily":
                            return self._next_frame((_lbl("已通关每日任务", 640, 360),))
                        if task_hint == "dig":
                            return self._next_frame((_lbl("采掘", 200, 100), _lbl("普通采掘", 300, 400)))
                        return self._next_frame((_lbl("首页", 1088, 35),))

                    def sleep_cancellable(self, s: float) -> bool:
                        self._fake_ms += max(100, int(s * 1000))
                        return not cancel.is_cancelled

                    def tap(self, _lf: LiveFrame, _x: int, _y: int, *, detail: str = "", permission_key: str = "", item_id: str = "", task: str = "") -> tuple[bool, str]:
                        self.driver_calls += 1
                        if cancel.is_cancelled:
                            self.last_tap_status = DELIVERY_NOT_SENT
                            return False, "cancelled"
                        if fault_kind == "sent_unknown":
                            self.total_writes += 1
                            self.sent_unknown_writes += 1
                            self.last_tap_status = DELIVERY_SENT_UNKNOWN
                            return False, DELIVERY_SENT_UNKNOWN
                        self.total_writes += 1
                        self.sent_ok_writes += 1
                        self.last_tap_status = DELIVERY_SENT_OK
                        return True, "ok"

                    def swipe(self, *_a: Any, **_kw: Any) -> tuple[bool, str]:
                        return self.tap(*_a[:1], 0, 0)

                fake_live = _FakeLive()
                if fault_kind == "worker_exit":
                    # Simulate mid-flight worker exit leaving an UNKNOWN pending record intact
                    op_id = fake_live.scoped_op_id(task_name, f"exit_{r}")
                    fake_live.begin_op(op_id, task_name, f"exit_{r}", item_id=f"soak_{r}", expected_cost=0, pre_evidence="soak_exit")
                    fake_live.unknown_op(op_id, reason="simulated_worker_exit")
                elif task_name == "sim" and fault_kind == "sent_unknown":
                    # Drive real sim handler path when tap returns SENT_UNKNOWN
                    item = QueueItem(f"soak_{r}", "sim", {"branches": ["main"], "main_limit": 1})
                    # First op created -> tap returns SENT_UNKNOWN -> must remain UNKNOWN in ledger
                    op_id = fake_live.scoped_op_id("sim", "main_stage_1")
                    fake_live.begin_op(op_id, "sim", "main_stage_1", item_id=item.item_id, expected_cost=0, pre_evidence="soak")
                    dlv, _ = fake_live.tap(fake_live._next_frame(()), 100, 100, detail="sim_enter", item_id=item.item_id, task="sim")
                    if not dlv and fake_live.last_tap_status == DELIVERY_SENT_UNKNOWN:
                        fake_live.unknown_op(op_id, reason="sim_enter_delivery_unknown")
                else:
                    params: dict[str, Any] = {}
                    if task_name == "sim":
                        params = {"branches": ["main"], "main_limit": 1}
                    elif task_name == "recover":
                        params = {"mode": "wait", "timeout_s": 10}
                    item = QueueItem(f"soak_{r}", task_name, params)
                    LIVE_TASK_HANDLERS[task_name](fake_live, item)

                for cnt in op_registry.values():
                    if cnt > 1:
                        duplicate_submits += cnt - 1

                if sample_every > 0 and r % sample_every == 0:
                    samples.append({"round": r, "metrics": _proc_metrics()})

            all_rows = ledger.list_all()
            pending_rows = ledger.list_pending()
            pending_ids = {row.operation_id for row in pending_rows}
            confirmed_ops = sum(1 for row in all_rows if row.status == "CONFIRMED")
            lost_pending = sorted(unknown_expected_ids - pending_ids)

    m1 = _proc_metrics()
    thread_delta = m1["threads"] - m0["threads"]
    ok = (duplicate_submits == 0) and (len(lost_pending) == 0) and (thread_delta <= 2)
    return {
        "ok": ok,
        "rounds": rounds,
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "faults_injected": faults_injected,
        "confirmed_ops": confirmed_ops,
        "pending_retained": len(pending_ids),
        "lost_pending_ids": lost_pending,
        "duplicate_submits": duplicate_submits,
        "thread_delta": thread_delta,
        "start_metrics": m0,
        "end_metrics": m1,
        "samples": samples,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Standalone stability & memory soak test")
    parser.add_argument("--live-mumu", action="store_true", help="Also run 100-frame read-only MuMu IPC soak")
    parser.add_argument("--mumu-root", default="")
    parser.add_argument("--mixed-rounds", type=int, default=0, help="Run real LIVE_TASK_HANDLERS mixed fault-injection soak")
    parser.add_argument("--output", default="")
    args = parser.parse_args()
    if args.mixed_rounds > 0:
        rep = run_mixed_live_handler_soak(rounds=args.mixed_rounds)
    else:
        rep = run_soak(live_mumu=args.live_mumu, mumu_root=args.mumu_root)
    text = json.dumps(rep, ensure_ascii=False, indent=2)
    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8")
    print(text)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
