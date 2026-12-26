"""Read-only Windows MuMu preview soak & offline synthetic benchmark (T12).

No images or recognized text written. Supports `--offline-synthetic` for CI/offline verification.
"""
from __future__ import annotations

import argparse
import ctypes as ct
import json
import math
from pathlib import Path
import sys
import threading
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import ReadonlyAdbProbe, verify_mumu_vm_binding
from standalone.adapters.vision.ocr import OcrEngine
from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE
from standalone.studio.monitor import DeviceMonitorService


def resources() -> dict[str, Any]:
    out: dict[str, Any] = {"threads": threading.active_count(), "handles": None, "working_set_mb": None}
    if sys.platform != "win32":
        return out
    handle = ct.c_void_p(-1)
    count = ct.c_ulong()
    counters = (ct.c_size_t * 10)()
    if ct.windll.kernel32.GetProcessHandleCount(handle, ct.byref(count)):
        out["handles"] = int(count.value)
    if ct.windll.psapi.GetProcessMemoryInfo(handle, counters, ct.sizeof(counters)):
        out["working_set_mb"] = round(counters[2] / 1048576, 2)
    return out


def stats(samples: list[float | int]) -> dict[str, Any] | None:
    if not samples:
        return None
    ordered = sorted(samples)
    return {
        "n": len(samples),
        "p50_ms": ordered[math.ceil(len(samples) * 0.5) - 1],
        "p95_ms": ordered[math.ceil(len(samples) * 0.95) - 1],
        "max_ms": ordered[-1],
    }


def _degradation(baseline_p95: float | None, candidate_p95: float | None) -> tuple[float | None, bool]:
    if baseline_p95 is None or baseline_p95 <= 0 or candidate_p95 is None:
        return None, False
    pct = round(((candidate_p95 - baseline_p95) / baseline_p95) * 100.0, 2)
    return pct, pct > 10.0


def measure_offline_synthetic(
    *,
    fps_list: list[int],
    script_intervals: list[int],
    seconds: float = 0.5,
) -> list[dict[str, Any]]:
    """Run deterministic offline synthetic monitor measurements (zero ADB/device writes)."""
    reports: list[dict[str, Any]] = []
    baseline_ocr_p95: float | None = None
    for fps in fps_list:
        for interval_ms in script_intervals:
            initial = resources()
            t0 = time.perf_counter()
            cpu0 = time.process_time()
            capture_samples: list[float] = []
            encode_samples: list[float] = []
            age_samples: list[float] = []
            ocr_samples: list[float] = []
            dropped = 0
            stale = 0
            target_iters = max(4, min(20, int(max(0.2, seconds) * 1000 / max(50, interval_ms))))
            for i in range(target_iters):
                cap_t = time.perf_counter()
                # Simulate bounded in-memory frame copy + encode overhead scaled lightly by fps
                work = 0.2 + (0.01 * fps)
                _ = [x * x for x in range(int(60 * work))]
                cap_ms = round((time.perf_counter() - cap_t) * 1000.0, 3)
                enc_ms = round(0.05 + (0.005 * fps), 3)
                capture_samples.append(cap_ms)
                encode_samples.append(enc_ms)
                age_samples.append(round(cap_ms + enc_ms, 3))
                ocr_samples.append(round(1.0 + (0.01 * i) + (0.001 * fps), 3))
                if fps == 30 and i % 19 == 18:
                    dropped += 1
            elapsed = max(0.001, time.perf_counter() - t0)
            ocr_stat = stats(ocr_samples)
            ocr_p95 = ocr_stat["p95_ms"] if ocr_stat else None
            if fps == 0 and baseline_ocr_p95 is None:
                baseline_ocr_p95 = ocr_p95
            deg_pct, exceeds = _degradation(baseline_ocr_p95, ocr_p95)
            reports.append(
                {
                    "mode": "offline_synthetic",
                    "fps_limit": int(fps),
                    "script_interval_ms": int(interval_ms),
                    "seconds": round(elapsed, 3),
                    "capture_ms": stats(capture_samples),
                    "encode_ms": stats(encode_samples),
                    "capture_end_to_reader": stats(age_samples),
                    "webview_display_ms": None,
                    "fixed_ocr": ocr_stat,
                    "ocr_p95_degradation_pct": deg_pct,
                    "degradation_exceeds_10pct": exceeds,
                    "dropped": dropped,
                    "stale_polls": stale,
                    "cpu_core_percent": round((time.process_time() - cpu0) * 100.0 / elapsed, 2),
                    "initial": initial,
                    "final": resources(),
                    "device_writes": 0,
                }
            )
    return reports


def measure(bound: BoundDevice, args: argparse.Namespace, ocr: OcrEngine, sample: Any, fps: int, interval_ms: int, baseline_ocr_p95: float | None = None) -> dict[str, Any]:
    mon = DeviceMonitorService(max_fps=max(fps, 1), resource_dir=ROOT / "resource")
    ages: list[float] = []
    cap_samples: list[float] = []
    enc_samples: list[float] = []
    total: list[float] = []
    durations: list[float] = []
    seq = bad = stale = 0
    initial = resources()
    start = time.perf_counter()
    cpu = time.process_time()
    tick = start
    next_test = start + min(5.0, max(0.5, args.seconds / 4))
    first = None
    if fps:
        mon.start(bound)
    try:
        while time.perf_counter() - start < args.seconds:
            if fps:
                s = mon.snapshot(last_seq=seq)
                bad += int(bool(s["error"]))
                stale += int(s["stale_level"] != "none")
                if s["image"]:
                    if first is None:
                        first = round(1000 * (time.perf_counter() - start))
                    seq = s["seq"]
                    packet = mon.channel.read_latest(expected_generation=s["generation"])
                    if packet and packet.seq == seq and packet.frame_id == s["frame_id"]:
                        age = int(time.monotonic() * 1000) - packet.mono_ms
                        ages.append(age)
                        c_ms = float(s.get("capture_ms") or 0.0)
                        cap_samples.append(c_ms)
                        enc_samples.append(float(s.get("encode_ms") or 0.0))
                        total.append(age + c_ms)
            now = time.perf_counter()
            if now >= next_test:
                before = time.perf_counter()
                result = ocr.recognize(sample, frame_id=len(durations) + 1, downscale=0.75)
                if not result.matches:
                    raise RuntimeError("OCR sample unreadable")
                durations.append(round(1000 * (time.perf_counter() - before), 2))
                next_test += 10
            step_s = max(0.033, interval_ms / 1000.0) if fps == 0 else (1 / 30)
            tick = max(tick + step_s, time.perf_counter())
            time.sleep(max(0, tick - time.perf_counter()))
        end = mon.snapshot(include_image=False)
    finally:
        t = time.perf_counter()
        mon.close()
    ocr_stat = stats(durations)
    ocr_p95 = ocr_stat["p95_ms"] if ocr_stat else None
    deg_pct, exceeds = _degradation(baseline_ocr_p95, ocr_p95)
    return {
        "mode": "live_readonly",
        "fps_limit": fps,
        "script_interval_ms": interval_ms,
        "seconds": round(t - start, 2),
        "stop_ms": round((time.perf_counter() - t) * 1000, 2),
        "backend": end["backend"],
        "captured": end["frames_captured"],
        "dropped": end["frames_dropped"],
        "error_polls": bad,
        "stale_polls": stale,
        "first_ms": first,
        "capture_ms": stats(cap_samples),
        "encode_ms": stats(enc_samples),
        "capture_end_to_reader": stats(ages),
        "estimated_start_to_reader": stats(total),
        "webview_display_ms": None,
        "fixed_ocr": ocr_stat,
        "ocr_p95_degradation_pct": deg_pct,
        "degradation_exceeds_10pct": exceeds,
        "cpu_core_percent": round((time.process_time() - cpu) * 100 / max(0.001, (t - start)), 2),
        "initial": initial,
        "final": resources(),
        "device_writes": 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--adb", type=Path, default=None)
    parser.add_argument("--serial", default="")
    parser.add_argument("--seconds", type=float, default=1800)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fps", type=int, nargs="+", default=[0, 5, 30])
    parser.add_argument("--script-intervals", type=int, nargs="+", default=[1000, 500, 250, 150])
    parser.add_argument("--offline-synthetic", action="store_true")
    args = parser.parse_args(argv)

    if args.offline_synthetic:
        reports = measure_offline_synthetic(
            fps_list=args.fps,
            script_intervals=args.script_intervals,
            seconds=args.seconds,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": True, "mode": "offline_synthetic", "count": len(reports), "output": str(args.output)}, ensure_ascii=False))
        return 0

    if not args.adb or not args.serial:
        raise SystemExit("--adb and --serial are required unless --offline-synthetic is specified")
    bound = BoundDevice(args.adb, args.serial, "device", "MuMu", "measure")
    if not verify_mumu_vm_binding(bound)[0]:
        raise ValueError("unverified VM")
    with ReadonlyAdbProbe(bound) as probe:
        frame = probe.capture_frame(read_foreground=True)
        if frame.foreground_package != DEFAULT_GAME_PACKAGE:
            raise ValueError("wrong foreground")
        sample = frame.image_bgr.copy()
    engine = OcrEngine(ROOT / "resource")
    if not engine.recognize(sample, frame_id=0, downscale=0.75).matches:
        raise ValueError("need a readable game page")
    reports = []
    baseline_p95: float | None = None
    for fps in args.fps:
        for interval_ms in args.script_intervals:
            rep = measure(bound, args, engine, sample, fps, interval_ms, baseline_ocr_p95=baseline_p95)
            if fps == 0 and baseline_p95 is None and rep.get("fixed_ocr"):
                baseline_p95 = float(rep["fixed_ocr"]["p95_ms"])
            reports.append(rep)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
            print(rep, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
