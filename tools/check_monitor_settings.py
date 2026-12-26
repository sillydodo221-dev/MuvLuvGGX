"""Read-only settings sweep against a running GGX device using an isolated Studio profile."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import ReadonlyAdbProbe
from standalone.engine.cadence import CadenceScheduler
from standalone.engine.steps import StepConfig, StepDecision, StepExecutor
from standalone.games.ggx.pages.home import DEFAULT_GAME_PACKAGE
from standalone.studio.bridge import StudioBridge


def check_intervals(bridge, args):
    """Time fresh device frames including the package check. No worker or device input."""
    cadence = CadenceScheduler()
    bound = BoundDevice(args.adb, args.serial, "device", "MuMu", "interval_check")
    with ReadonlyAdbProbe(bound, mumu_vm_index=args.vm_index) as probe:
        def refuse_write(*_):
            raise RuntimeError("unexpected write intent")

        def observe():
            starts.append(time.perf_counter_ns())
            return probe.capture_frame(read_foreground=True)

        def decide(frame, _):
            if frame.serial != args.serial or frame.foreground_package != DEFAULT_GAME_PACKAGE:
                return StepDecision("BLOCKED", "unexpected_device_or_package")
            return StepDecision("DONE", "frame_ok")

        for rate, deadline in ((1000, 30000), (500, 30000), (250, 30000), (150, 30000), (1000, 350)):
            ack = bridge.set_live_cadence(rate)
            if not ack["ok"] or not cadence.set_interval_ms(ack["interval_ms"], version=ack["version"])[0]:
                raise RuntimeError("cadence not accepted")
            starts = []
            result = StepExecutor().run(observe_fn=observe, frame_id_fn=lambda f: f.frame_id,
                                        decide_fn=decide, act_fn=refuse_write, cadence=cadence,
                                        config=StepConfig(confirm_frames=21, deadline_ms=deadline))
            gaps = [round((b-a)/1e6, 3) for a, b in zip(starts, starts[1:])]
            yield dict(target_ms=rate, deadline_ms=deadline, reason=result.reason, elapsed_ms=result.elapsed_ms,
                       gaps_ms=gaps, device_writes=result.actions_sent)
            if result.reason != ("deadline_exceeded" if deadline == 350 else "frame_ok"):
                raise RuntimeError(result.reason)


def sample(bridge, seconds):
    captures, encodes, times = [], [], []
    previous = bridge.monitor.snapshot(include_image=False)["frame_id"]
    start = time.perf_counter()
    end = start + seconds
    while time.perf_counter() < end:
        snap = bridge.monitor.snapshot(include_image=False)
        if snap["error"]:
            raise RuntimeError(snap["error"])
        if snap["frame_id"] and snap["frame_id"] != previous:
            if snap["foreground_state"] != "game":
                raise RuntimeError("wrong foreground")
            previous = snap["frame_id"]
            times.append(time.perf_counter())
            captures.append(snap["capture_ms"])
            encodes.append(snap["encode_ms"])
        time.sleep(.01)
    if len(captures) < 2:
        raise RuntimeError("insufficient fresh frames")
    return dict(backend=snap["backend"], frames=len(captures), fps=round((len(times)-1)/(times[-1]-times[0]), 2),
                capture_ms=statistics.median(captures), encode_ms=statistics.median(encodes))


def sweep(bridge, args):
    for mode in ("auto", "adb_raw", "adb_png", "mumu_ipc"):
        settings = dict(capture_mode=mode, mumu_vm_index=args.vm_index, preview_max_fps=30)
        if not bridge.save_settings(settings)["ok"]:
            raise RuntimeError("settings rejected")
        if not bridge.start_monitor(args.serial, str(args.adb))["ok"]:
            raise RuntimeError("cannot start monitor")
        time.sleep(.6)
        row = sample(bridge, 3)
        yield dict(requested=mode, **row)
        if mode != "auto" and row["backend"] != mode:
            raise RuntimeError("wrong capture backend")

    for fps, poll in ((30, 150), (24, 150), (15, 80), (10, 150), (5, 150), (2, 150), (1, 2000), (5, 500)):
        settings = dict(preview_max_fps=fps, ui_event_poll_ms=poll)
        saved = bridge.save_settings(settings)
        if not saved["ok"] or any(saved["settings"][k] != v for k, v in settings.items()):
            raise RuntimeError("settings mismatch")
        time.sleep(1.1)
        yield dict(requested_fps=fps, saved_poll_ms=poll, **sample(bridge, 4))
    bridge.set_monitor_paused(True)
    time.sleep(.5)
    paused_at = bridge.poll_monitor()["frame_id"]
    time.sleep(.7)
    if bridge.poll_monitor()["frame_id"] != paused_at:
        raise RuntimeError("new frame during pause")
    bridge.set_monitor_paused(False)
    time.sleep(.7)
    if bridge.poll_monitor()["frame_id"] <= paused_at:
        raise RuntimeError("monitor did not resume")
    yield dict(pause_resume=True)

    if not bridge.save_settings({"preview_max_fps": 30})["ok"]:
        raise RuntimeError("cannot restore idle preview")
    for interval in (1000, 500, 250, 150, None):
        bridge.monitor.follow_script(interval)
        time.sleep(1.1)
        yield dict(follow_ms=interval, **sample(bridge, 5))
    bridge.save_settings({"preview_max_fps": 5})
    for threads in (0, 2, 4, 8):
        for fast in (True, False):
            if not bridge.save_settings(dict(ocr_threads=threads, ocr_fast_mode=fast))["ok"]:
                raise RuntimeError("OCR settings rejected")
            times, counts = [], []
            last_id = -1
            for _ in range(4):
                if bridge.poll_monitor()["foreground_state"] != "game":
                    raise RuntimeError("wrong foreground")
                start = time.perf_counter()
                out = bridge.parse_monitor_frame()
                times.append(round(1000*(time.perf_counter()-start), 2))
                if (not out["ok"] or out["device_writes"] or out["frame_id"] <= last_id
                        or out["ocr_fast_mode"] != fast or (threads and out["ocr_threads"] != threads)):
                    raise RuntimeError("invalid live OCR result")
                counts.append(out["text_count"])
                last_id = out["frame_id"]
                time.sleep(.25)
            yield dict(requested_threads=threads, actual_threads=out["ocr_threads"], fast=fast,
                       first_ms=times[0], warm_ms=statistics.median(times[1:]), counts=counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adb", type=Path, required=True)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--vm-index", type=int, default=0)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cadence-only", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as td:
        studio = StudioBridge(data_dir=Path(td), resource_dir=ROOT / "resource")
        results = []
        try:
            check = check_intervals if args.cadence_only else sweep
            for row in check(studio, args):
                results.append(row)
                print(row, flush=True)
                args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
        finally:
            studio.monitor.close()
