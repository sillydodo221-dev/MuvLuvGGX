"""Zero-dependency runtime and WebView2 diagnostic probe."""

from __future__ import annotations

import hashlib
from importlib import metadata
import os
from pathlib import Path
import platform
import sys
from typing import Any

# Expected SHA-256 for local PP-OCRv4 zh_cn ONNX assets (sourced from MaaCommonAssets).
EXPECTED_OCR_SHA256: dict[str, str] = {
    "det.onnx": "767e663dded50813dca0abc9a49859e345e0f74a48b387661188f096a9211d74",
    "rec.onnx": "da4815ea386ee8083be319da8d20e70f4fdb0b6404ba0d2da7f675831e1b37fa",
    "keys.txt": "28b2362ad4ab2dc38769aa72feb535e3a9ddb3fd2a7585a05920e6393b1dc7f7",
}

OPTIONAL_DISTRIBUTIONS: tuple[str, ...] = (
    "numpy",
    "pillow",
    "opencv-python-headless",
    "rapidocr",
    "onnxruntime",
    "openvino",
    "pywebview",
)

WEBVIEW2_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
WEBVIEW2_GUIDANCE = (
    "未检测到 Microsoft Edge WebView2 Runtime。Studio 桌面窗口需要它；"
    "CLI 基础命令（catalog / validate / replay）仍可正常使用。"
    "请安装 Microsoft Edge WebView2 Runtime 后重试桌面窗口。"
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_webview2(*, _registry_reader=None) -> dict[str, Any]:
    if os.name != "nt" and _registry_reader is None:
        return {
            "available": False,
            "version": "",
            "scope": "",
            "guidance": "当前非 Windows 系统，不支持 WebView2 检测。",
        }

    if _registry_reader is not None:
        result = _registry_reader()
        if result:
            version, scope = result
            return {"available": True, "version": str(version), "scope": str(scope), "guidance": ""}
        return {"available": False, "version": "", "scope": "", "guidance": WEBVIEW2_GUIDANCE}

    import winreg

    locations = (
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}", "machine_wow64"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}", "machine"),
        (winreg.HKEY_CURRENT_USER, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}", "user"),
    )
    for hive, subkey, scope in locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                pv, _ = winreg.QueryValueEx(key, "pv")
                version = str(pv).strip()
                if version and version != "0.0.0.0":
                    return {"available": True, "version": version, "scope": scope, "guidance": ""}
        except OSError:
            continue

    return {"available": False, "version": "", "scope": "", "guidance": WEBVIEW2_GUIDANCE}


def probe_packages(dist_names: tuple[str, ...] = OPTIONAL_DISTRIBUTIONS) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for name in dist_names:
        try:
            ver = metadata.version(name)
            results[name] = {"installed": True, "version": ver}
        except metadata.PackageNotFoundError:
            results[name] = {"installed": False, "version": ""}
    return results


def verify_ocr_assets(resource_dir: Path) -> dict[str, Any]:
    ocr_dir = resource_dir / "model" / "ocr"
    files: dict[str, dict[str, Any]] = {}
    all_ok = True
    for name, expected_sha in EXPECTED_OCR_SHA256.items():
        path = ocr_dir / name
        if not path.is_file():
            files[name] = {"exists": False, "ok": False, "expected_sha256": expected_sha, "actual_sha256": ""}
            all_ok = False
            continue
        actual = _sha256_file(path)
        ok = actual == expected_sha
        if not ok:
            all_ok = False
        files[name] = {
            "exists": True,
            "ok": ok,
            "size": path.stat().st_size,
            "expected_sha256": expected_sha,
            "actual_sha256": actual,
        }
    return {"ok": all_ok, "resource_dir": str(resource_dir), "files": files}


def probe_environment(*, resource_dir: Path | None = None, _webview2_reader=None) -> dict[str, Any]:
    return {
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "executable": sys.executable,
            "machine": platform.machine(),
        },
        "webview2": detect_webview2(_registry_reader=_webview2_reader),
        "packages": probe_packages(),
        "ocr_assets": verify_ocr_assets(resource_dir) if resource_dir is not None else None,
    }
