"""Offline cold-start runtime verification script for A06.

Runs inside a freshly created empty temp working directory with network blocked:
1. PNG decode via Pillow + NumPy -> (720, 1280, 3) BGR uint8
2. OpenCV matchTemplate localization at known coordinates (1048, 22)
3. Local PP-OCRv4 zh_cn ONNX inference (Chinese + digits) via rapidocr (onnxruntime or openvino)
4. pywebview EdgeChromium (WebView2) local HTML window render + evaluate_js + auto-destroy
5. Missing-WebView2 diagnostic check + isolated CLI subcommands without optional deps
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

EXPECTED_OCR_SHA256 = {
    "det.onnx": "767e663dded50813dca0abc9a49859e345e0f74a48b387661188f096a9211d74",
    "rec.onnx": "da4815ea386ee8083be319da8d20e70f4fdb0b6404ba0d2da7f675831e1b37fa",
    "keys.txt": "28b2362ad4ab2dc38769aa72feb535e3a9ddb3fd2a7585a05920e6393b1dc7f7",
}

EXPECTED_OCR_TOKENS = ("总战力", "123456", "主线关卡", "4-19", "剩余次数", "3/3")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _install_network_guard(blocked_attempts: list[str]) -> tuple[Any, Any]:
    orig_connect = socket.socket.connect
    orig_getaddrinfo = socket.getaddrinfo

    def _guarded_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else address
        if host in ("127.0.0.1", "localhost", "::1"):
            return orig_connect(self, address)
        blocked_attempts.append(f"connect:{address!r}")
        raise OSError(f"Network blocked by A06 offline test: {address!r}")

    def _guarded_getaddrinfo(host, port, *args, **kwargs):
        if host in ("127.0.0.1", "localhost", "::1", None, ""):
            return orig_getaddrinfo(host, port, *args, **kwargs)
        blocked_attempts.append(f"dns:{host!r}")
        raise OSError(f"DNS blocked by A06 offline test: {host!r}")

    socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
    socket.getaddrinfo = _guarded_getaddrinfo  # type: ignore[assignment]
    return orig_connect, orig_getaddrinfo


def _restore_network_guard(orig_connect: Any, orig_getaddrinfo: Any) -> None:
    socket.socket.connect = orig_connect  # type: ignore[method-assign]
    socket.getaddrinfo = orig_getaddrinfo  # type: ignore[assignment]


def _pick_font(size: int):
    from PIL import ImageFont

    for candidate in (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path(r"C:\Windows\Fonts\simsun.ttc"),
    ):
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size)
            except OSError:
                continue
    return ImageFont.load_default()


def _build_synthetic_png_bytes() -> tuple[bytes, bytes, tuple[int, int]]:
    import numpy as np
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (1280, 720), (24, 30, 44))
    draw = ImageDraw.Draw(img)

    # Render Chinese + numeric text lines for OCR
    draw.text((80, 60), "总战力 123456", fill=(245, 248, 252), font=_pick_font(40))
    draw.text((80, 180), "主线关卡 4-19", fill=(245, 248, 252), font=_pick_font(40))
    draw.text((80, 300), "剩余次数 3/3", fill=(245, 248, 252), font=_pick_font(40))

    # Draw a unique non-repeating template patch at known (1048, 22), size 64x48
    target_xy = (1048, 22)
    tpl = Image.new("RGB", (64, 48), (15, 20, 30))
    td = ImageDraw.Draw(tpl)
    td.rectangle([2, 2, 61, 45], outline=(240, 110, 170), width=3)
    td.polygon([(32, 8), (52, 24), (42, 24), (42, 40), (22, 40), (22, 24), (12, 24)], fill=(90, 220, 255))
    td.rectangle([8, 8, 16, 16], fill=(255, 220, 80))
    img.paste(tpl, target_xy)

    buf_full = io.BytesIO()
    img.save(buf_full, format="PNG")
    buf_tpl = io.BytesIO()
    tpl.save(buf_tpl, format="PNG")
    # Also sanity-check numpy conversion
    _ = np.asarray(img, dtype=np.uint8)
    return buf_full.getvalue(), buf_tpl.getvalue(), target_xy


def _check_png_and_template(full_png: bytes, tpl_png: bytes, target_xy: tuple[int, int]) -> dict[str, Any]:
    import cv2
    import numpy as np
    from PIL import Image

    t0 = time.perf_counter()
    pil_full = Image.open(io.BytesIO(full_png)).convert("RGB")
    bgr_full = np.asarray(pil_full, dtype=np.uint8)[:, :, ::-1].copy()
    png_ms = (time.perf_counter() - t0) * 1000.0
    png_ok = bgr_full.shape == (720, 1280, 3) and bgr_full.dtype == np.uint8

    t1 = time.perf_counter()
    pil_tpl = Image.open(io.BytesIO(tpl_png)).convert("RGB")
    bgr_tpl = np.asarray(pil_tpl, dtype=np.uint8)[:, :, ::-1].copy()
    res = cv2.matchTemplate(bgr_full, bgr_tpl, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    tpl_ms = (time.perf_counter() - t1) * 1000.0
    err_x = abs(max_loc[0] - target_xy[0])
    err_y = abs(max_loc[1] - target_xy[1])
    tpl_ok = (max_val >= 0.99) and (err_x == 0) and (err_y == 0)

    return {
        "png_decode": {
            "ok": bool(png_ok),
            "shape": list(bgr_full.shape),
            "dtype": str(bgr_full.dtype),
            "elapsed_ms": round(png_ms, 2),
        },
        "template_match": {
            "ok": bool(tpl_ok),
            "expected_xy": list(target_xy),
            "actual_xy": list(max_loc),
            "error_xy": [err_x, err_y],
            "score": round(float(max_val), 6),
            "elapsed_ms": round(tpl_ms, 2),
        },
        "_bgr_full": bgr_full,
    }


def _check_ocr(bgr_full: Any, resource_dir: Path, engine_backend: str) -> dict[str, Any]:
    ocr_dir = resource_dir / "model" / "ocr"
    det_path = ocr_dir / "det.onnx"
    rec_path = ocr_dir / "rec.onnx"
    keys_path = ocr_dir / "keys.txt"

    asset_checks: dict[str, dict[str, Any]] = {}
    for name, expected in EXPECTED_OCR_SHA256.items():
        p = ocr_dir / name
        if not p.is_file():
            return {"ok": False, "error": f"missing_asset:{p}", "backend": engine_backend}
        actual = _sha256_file(p)
        asset_checks[name] = {"ok": actual == expected, "sha256": actual}
        if actual != expected:
            return {"ok": False, "error": f"sha256_mismatch:{name}", "assets": asset_checks, "backend": engine_backend}

    from rapidocr import EngineType, RapidOCR

    engine_enum = EngineType.ONNXRUNTIME if engine_backend == "onnxruntime" else EngineType.OPENVINO
    params = {
        "Global.use_cls": False,
        "Det.engine_type": engine_enum,
        "Rec.engine_type": engine_enum,
        "Det.model_path": str(det_path),
        "Rec.model_path": str(rec_path),
        "Rec.rec_keys_path": str(keys_path),
    }

    t0 = time.perf_counter()
    ocr = RapidOCR(params=params)
    init_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    out = ocr(bgr_full, use_cls=False)
    infer_ms = (time.perf_counter() - t1) * 1000.0

    txts = list(out.txts) if getattr(out, "txts", None) else []
    scores = [round(float(s), 4) for s in (out.scores if getattr(out, "scores", None) else [])]
    joined = "".join(txts).replace(" ", "")
    missing = [tok for tok in EXPECTED_OCR_TOKENS if tok.replace(" ", "") not in joined]

    return {
        "ok": len(missing) == 0,
        "backend": engine_backend,
        "init_ms": round(init_ms, 2),
        "infer_ms": round(infer_ms, 2),
        "texts": txts,
        "scores": scores,
        "missing_tokens": missing,
        "assets": asset_checks,
    }


def _check_webview2_window() -> dict[str, Any]:
    import webview

    expected_title = "A06-Offline-Probe-OK"
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>{expected_title}</title></head>
<body style="font-family:sans-serif;padding:24px"><h1>{expected_title}</h1></body></html>"""

    state: dict[str, Any] = {"ok": False, "title": "", "error": "", "elapsed_ms": 0.0}
    t0 = time.perf_counter()
    window = webview.create_window(expected_title, html=html, width=420, height=260, hidden=True)

    def _on_loaded() -> None:
        try:
            title = window.evaluate_js("document.title")
            state["title"] = str(title)
            state["ok"] = (str(title) == expected_title)
        except Exception as exc:
            state["error"] = repr(exc)
        finally:
            state["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            try:
                window.destroy()
            except Exception:
                pass

    def _watchdog() -> None:
        if not state["elapsed_ms"]:
            state["error"] = "timeout_15s"
            try:
                window.destroy()
            except Exception:
                pass

    window.events.loaded += _on_loaded
    timer = threading.Timer(15.0, _watchdog)
    timer.daemon = True
    timer.start()
    try:
        webview.start(gui="edgechromium", private_mode=True)
    except Exception as exc:
        state["error"] = repr(exc)
        state["ok"] = False
    finally:
        timer.cancel()
        if not state["elapsed_ms"]:
            state["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
    return state


def _check_cli_and_missing_webview2(empty_cwd: Path, plan_path: Path) -> dict[str, Any]:
    from standalone import env_probe

    # Simulate missing WebView2
    missing_report = env_probe.probe_environment(_webview2_reader=lambda: None)
    wv2_diag_ok = (not missing_report["webview2"]["available"]) and bool(missing_report["webview2"]["guidance"])

    real_report = env_probe.probe_environment()

    env = dict(os.environ)
    env["HTTP_PROXY"] = "http://127.0.0.1:9"
    env["HTTPS_PROXY"] = "http://127.0.0.1:9"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    commands = [
        [sys.executable, "-I", "-m", "standalone", "--version"],
        [sys.executable, "-I", "-m", "standalone", "--help"],
        [sys.executable, "-I", "-m", "standalone", "catalog", "--json"],
        [sys.executable, "-I", "-m", "standalone", "validate", "--plan", str(plan_path)],
        [sys.executable, "-I", "-m", "standalone", "replay", "--case", str(plan_path.parent / "normal_two_step.json")],
        [sys.executable, "-I", "-m", "standalone", "env-check", "--json"],
    ]
    cmd_results: list[dict[str, Any]] = []
    all_ok = wv2_diag_ok
    for cmd in commands:
        proc = subprocess.run(
            cmd,
            cwd=str(empty_cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        ok = proc.returncode == 0
        if not ok:
            all_ok = False
        cmd_results.append(
            {
                "cmd": " ".join(cmd[1:]),
                "returncode": proc.returncode,
                "ok": ok,
                "stdout_head": proc.stdout.strip()[:160],
                "stderr_head": proc.stderr.strip()[:160],
            }
        )
    return {
        "ok": all_ok,
        "webview2_real": real_report["webview2"],
        "webview2_missing_diag_ok": wv2_diag_ok,
        "webview2_missing_guidance": missing_report["webview2"]["guidance"],
        "cli_commands": cmd_results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify A06 offline cold-start dependencies")
    parser.add_argument("--resource-dir", required=True, help="Path to resource directory containing model/ocr/")
    parser.add_argument("--plan-path", required=True, help="Path to dig_then_daily.json for CLI validation")
    parser.add_argument("--backend", choices=("onnxruntime", "openvino"), required=True)
    parser.add_argument("--skip-webview", action="store_true")
    parser.add_argument("--json-out", default="", help="Optional path to write JSON report")
    args = parser.parse_args()

    resource_dir = Path(args.resource_dir).resolve()
    plan_path = Path(args.plan_path).resolve()

    blocked_attempts: list[str] = []
    empty_cwd = Path(tempfile.mkdtemp(prefix="a06_empty_cwd_"))
    old_cwd = os.getcwd()
    os.chdir(empty_cwd)
    orig_connect, orig_getaddrinfo = _install_network_guard(blocked_attempts)

    report: dict[str, Any] = {
        "python": sys.version,
        "executable": sys.executable,
        "backend": args.backend,
        "cwd": str(empty_cwd),
    }

    try:
        full_png, tpl_png, target_xy = _build_synthetic_png_bytes()
        img_res = _check_png_and_template(full_png, tpl_png, target_xy)
        bgr_full = img_res.pop("_bgr_full")
        report["png_decode"] = img_res["png_decode"]
        report["template_match"] = img_res["template_match"]

        try:
            report["ocr"] = _check_ocr(bgr_full, resource_dir, args.backend)
        except Exception as exc:
            report["ocr"] = {"ok": False, "backend": args.backend, "error": f"{type(exc).__name__}: {exc}"}

        if args.skip_webview:
            report["webview2_window"] = {"ok": True, "skipped": True}
        else:
            report["webview2_window"] = _check_webview2_window()

        report["cli_and_diag"] = _check_cli_and_missing_webview2(empty_cwd, plan_path)
        report["network_blocked_attempts"] = list(blocked_attempts)

        overall = (
            report["png_decode"]["ok"]
            and report["template_match"]["ok"]
            and report["ocr"]["ok"]
            and report["webview2_window"]["ok"]
            and report["cli_and_diag"]["ok"]
            and len(blocked_attempts) == 0
        )
        report["overall_ok"] = overall
    finally:
        _restore_network_guard(orig_connect, orig_getaddrinfo)
        os.chdir(old_cwd)
        import shutil
        shutil.rmtree(empty_cwd, ignore_errors=True)

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    print(text)
    return 0 if report.get("overall_ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
