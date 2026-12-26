"""Allowlisted Studio JS-Python bridge managing the local JSONL worker (U06)."""

from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

from .. import PACKAGE_NAME, __version__
from ..adapters.adb import (
    AdbError,
    DeviceNotFoundError,
    DeviceStateError,
    connect_endpoint,
    discover_adb_paths,
    list_devices,
    resolve_device,
)
from ..adapters.device_lock import WriterLockError
from ..adapters.ledger import CorruptLedgerError, LedgerConflictError, LedgerError, LedgerStore, validate_manual_disposition
from ..business_log import BusinessLogStore
from ..contracts import PlanValidationError
from ..diagnostics import DiagnosticsLogger, export_redacted_bundle
from ..doctor import run_doctor_observe, run_doctor_offline
from ..engine.cadence import (
    ALLOWED_CAPTURE_INTERVALS_MS,
    DEFAULT_PREVIEW_MAX_FPS,
    DEFAULT_SCRIPT_CAPTURE_INTERVAL_MS,
    DEFAULT_UI_EVENT_POLL_MS,
    MAX_PREVIEW_FPS,
    normalize_capture_interval_ms,
)
from ..engine.reconcile import ReconciliationService
from ..env_probe import probe_environment
from ..games.ggx.capabilities import assess_capabilities, check_plan_live_compatibility
from ..games.ggx.catalog import DAILY_CHILD_TASKS, GGX_CATALOG
from ..games.ggx.live_executor import resolve_resource_dir
from ..plan import validate_and_freeze
from ..protocol import PROTOCOL_VERSION, EventStreamTracker
from .importer import import_legacy_instance
from .monitor import DeviceMonitorService

MAX_EVENT_BUFFER = 2000
MAX_RUN_HISTORY = 50
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_FORBIDDEN_SETTING_TOKENS = ("password", "passwd", "token", "secret", "api_key", "credential")

DEFAULT_SETTINGS: dict[str, Any] = {
    "lang": "system",
    "theme": "light",
    "ui_scale": 100,
    "reduced_motion": False,
    "adb_path": "",
    "default_device_serial": "",
    "capture_mode": "auto",
    "mumu_vm_index": 0,
    "ocr_fast_mode": True,
    "ocr_threads": 0,
    "script_capture_interval_ms": DEFAULT_SCRIPT_CAPTURE_INTERVAL_MS,
    "preview_max_fps": DEFAULT_PREVIEW_MAX_FPS,
    "ui_event_poll_ms": DEFAULT_UI_EVENT_POLL_MS,
    "poll_interval_ms": DEFAULT_UI_EVENT_POLL_MS,
    "recovery_mode": "wait",
    "recovery_max_retries": 2,
    "recovery_timeout_s": 180,
    "auto_insert_launch": False,
    "zero_diamond_guard": True,
    "log_max_kb": 256,
    "log_max_files": 5,
    "max_events": MAX_EVENT_BUFFER,
    "screenshots_enabled": False,
}

_ALLOWED_LANGS = ("system", "zh-CN", "zh-TW", "en-US", "ja-JP", "ko-KR")
_ALLOWED_THEMES = ("system", "light", "dark")
_ALLOWED_SCALES = (90, 100, 110, 125)
_ALLOWED_CAPTURE_MODES = ("auto", "mumu_ipc", "adb_raw", "adb_png")
_ALLOWED_OCR_THREADS = (0, 2, 4, 8)
_ALLOWED_RECOVERY_MODES = ("wait", "restart")


def _clamp_int(value: Any, lo: int, hi: int, fallback: int) -> int:
    if isinstance(value, bool):
        return fallback
    try:
        n = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(lo, min(hi, n))


def _sanitize_settings(raw: Any, base: dict[str, Any] | None = None) -> tuple[dict[str, Any], str]:
    if not isinstance(raw, dict):
        return dict(DEFAULT_SETTINGS if base is None else base), "invalid_settings_object"
    for key in raw:
        k_low = str(key).lower()
        if any(tok in k_low for tok in _FORBIDDEN_SETTING_TOKENS):
            return dict(DEFAULT_SETTINGS if base is None else base), f"forbidden_setting_key:{key}"

    out = dict(DEFAULT_SETTINGS if base is None else base)
    if "lang" in raw and raw["lang"] in _ALLOWED_LANGS:
        out["lang"] = str(raw["lang"])
    if "theme" in raw and raw["theme"] in _ALLOWED_THEMES:
        out["theme"] = str(raw["theme"])
    if "ui_scale" in raw and not isinstance(raw["ui_scale"], bool):
        try:
            sc = int(raw["ui_scale"])
            if sc in _ALLOWED_SCALES:
                out["ui_scale"] = sc
        except (TypeError, ValueError):
            pass
    if "reduced_motion" in raw:
        out["reduced_motion"] = bool(raw["reduced_motion"])
    if "adb_path" in raw and isinstance(raw["adb_path"], str):
        out["adb_path"] = raw["adb_path"].strip().strip('"').strip("'").strip()
    if "default_device_serial" in raw and isinstance(raw["default_device_serial"], str):
        out["default_device_serial"] = raw["default_device_serial"].strip()[:128]
    if "capture_mode" in raw and raw["capture_mode"] in _ALLOWED_CAPTURE_MODES:
        out["capture_mode"] = str(raw["capture_mode"])
    if "mumu_vm_index" in raw:
        out["mumu_vm_index"] = _clamp_int(raw["mumu_vm_index"], 0, 15, out["mumu_vm_index"])
    if "ocr_fast_mode" in raw:
        out["ocr_fast_mode"] = bool(raw["ocr_fast_mode"])
    if "ocr_threads" in raw and not isinstance(raw["ocr_threads"], bool):
        try:
            th = int(raw["ocr_threads"])
            if th in _ALLOWED_OCR_THREADS:
                out["ocr_threads"] = th
        except (TypeError, ValueError):
            pass
    if "script_capture_interval_ms" in raw:
        out["script_capture_interval_ms"] = normalize_capture_interval_ms(
            raw["script_capture_interval_ms"], fallback=out["script_capture_interval_ms"]
        )
    elif "poll_interval_ms" in raw and base is None:
        # One-time migration from legacy single poll_interval_ms field
        out["script_capture_interval_ms"] = normalize_capture_interval_ms(
            raw["poll_interval_ms"], fallback=DEFAULT_SCRIPT_CAPTURE_INTERVAL_MS
        )
    if "preview_max_fps" in raw:
        out["preview_max_fps"] = _clamp_int(raw["preview_max_fps"], 1, MAX_PREVIEW_FPS, out["preview_max_fps"])
    if "ui_event_poll_ms" in raw:
        out["ui_event_poll_ms"] = _clamp_int(raw["ui_event_poll_ms"], 80, 2000, out["ui_event_poll_ms"])
        out["poll_interval_ms"] = out["ui_event_poll_ms"]
    elif "poll_interval_ms" in raw:
        clamped_poll = _clamp_int(raw["poll_interval_ms"], 80, 2000, out["poll_interval_ms"])
        out["poll_interval_ms"] = clamped_poll
        out["ui_event_poll_ms"] = clamped_poll
    if "recovery_mode" in raw and raw["recovery_mode"] in _ALLOWED_RECOVERY_MODES:
        out["recovery_mode"] = str(raw["recovery_mode"])
    if "recovery_max_retries" in raw:
        out["recovery_max_retries"] = _clamp_int(raw["recovery_max_retries"], 0, 10, out["recovery_max_retries"])
    if "recovery_timeout_s" in raw:
        out["recovery_timeout_s"] = _clamp_int(raw["recovery_timeout_s"], 30, 1800, out["recovery_timeout_s"])
    if "auto_insert_launch" in raw:
        out["auto_insert_launch"] = bool(raw["auto_insert_launch"])
    if "zero_diamond_guard" in raw:
        out["zero_diamond_guard"] = bool(raw["zero_diamond_guard"])
    if "log_max_kb" in raw:
        out["log_max_kb"] = _clamp_int(raw["log_max_kb"], 64, 2048, out["log_max_kb"])
    if "log_max_files" in raw:
        out["log_max_files"] = _clamp_int(raw["log_max_files"], 1, 20, out["log_max_files"])
    if "max_events" in raw:
        out["max_events"] = _clamp_int(raw["max_events"], 500, 5000, out["max_events"])
    if "screenshots_enabled" in raw:
        out["screenshots_enabled"] = bool(raw["screenshots_enabled"])
    return out, ""


def _strip_frozen_meta(plan: dict[str, Any]) -> dict[str, Any]:
    """Strip derived validation metadata (`digest`, `auto_inserted`) so saved profiles stay re-validatable."""
    clean: dict[str, Any] = {k: v for k, v in plan.items() if k != "digest"}
    if isinstance(clean.get("queue"), list):
        clean_queue = []
        for it in clean["queue"]:
            if isinstance(it, dict):
                clean_queue.append({k: v for k, v in it.items() if k != "auto_inserted"})
            else:
                clean_queue.append(it)
        clean["queue"] = clean_queue
    return clean


def _strip_authorization(plan: dict[str, Any]) -> dict[str, Any]:
    """T09: Remove single-run authorization fields so saved drafts never persist reusable grants."""
    clean = _strip_frozen_meta(plan)
    clean.pop("authorization", None)
    return clean


def _safe_profile_name(name: str) -> str:
    return "".join(ch for ch in str(name).strip() if ch.isalnum() or ch in ("-", "_", " "))[:48].strip()


def default_data_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "muv-standalone"


class StudioBridge:
    """Strict allowlisted bridge exposed to the local Studio WebView2 page.

    Accepts NO arbitrary shell commands or CLI strings.
    """

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        ledger_path: Path | None = None,
        resource_dir: Path | None = None,
        max_events: int = MAX_EVENT_BUFFER,
        lock_path: Path | None = None,
    ) -> None:
        self.data_dir = default_data_dir() if data_dir is None else Path(data_dir)
        self.profiles_dir = self.data_dir / "profiles"
        self.settings_path = self.data_dir / "settings.json"
        self.ledger_path = (self.data_dir / "ledger-live.sqlite3") if ledger_path is None else Path(ledger_path)
        self.lock_path = Path(lock_path) if lock_path is not None else None
        self.resource_dir = Path(resource_dir) if resource_dir is not None else resolve_resource_dir()
        self._settings: dict[str, Any] = self._load_settings_from_disk()
        eff_max_events = int(max_events) if max_events != MAX_EVENT_BUFFER else int(self._settings["max_events"])
        self.diag = DiagnosticsLogger(
            self.data_dir / "logs",
            max_bytes=int(self._settings["log_max_kb"]) * 1024,
            max_files=int(self._settings["log_max_files"]),
            screenshots_enabled=bool(self._settings["screenshots_enabled"]),
        )
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=50)
        self._status = "idle"  # idle | running | stopping | done | error | stopped
        self._run_id = ""
        self._mode = ""
        self._device_serial = ""
        self._started_at: float | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=eff_max_events)
        self._history: deque[dict[str, Any]] = deque(maxlen=MAX_RUN_HISTORY)
        self._recorded_run_ids: deque[str] = deque(maxlen=MAX_RUN_HISTORY)
        self._total_events = 0
        self._results: dict[str, dict[str, Any]] = {}
        self._summary: dict[str, int] = {}
        self._last_error = ""
        self._tracker = EventStreamTracker(max_events=eff_max_events)
        self._preview_paused = True
        self._cadence_version = 0
        self._active_interval_ms = int(self._settings["script_capture_interval_ms"])
        self._current_page: dict[str, Any] = {"page": "", "state": "idle", "frame_id": None, "overlay": None, "tab": None, "fields": {}, "missing_signals": [], "conflict_signals": [], "evidence": []}
        self._popout_opener: Any = None
        self._popout_closer: Any = None
        self.business_log = BusinessLogStore(self.data_dir / "business_logs")
        self.monitor = DeviceMonitorService(
            resource_dir=self.resource_dir,
            max_fps=int(self._settings["preview_max_fps"]),
        )
        self.monitor.configure_ocr(threads=self._settings["ocr_threads"], fast=self._settings["ocr_fast_mode"])

    def _load_settings_from_disk(self) -> dict[str, Any]:
        if not self.settings_path.is_file():
            return dict(DEFAULT_SETTINGS)
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
            clean, err = _sanitize_settings(raw, DEFAULT_SETTINGS)
            if err:
                return dict(DEFAULT_SETTINGS)
            return clean
        except (OSError, json.JSONDecodeError):
            return dict(DEFAULT_SETTINGS)

    def _apply_settings_runtime(self, cfg: dict[str, Any]) -> None:
        self.diag.max_bytes = max(1024, int(cfg["log_max_kb"]) * 1024)
        self.diag.max_files = max(1, int(cfg["log_max_files"]))
        self.diag.screenshots_enabled = bool(cfg["screenshots_enabled"])
        new_max = int(cfg["max_events"])
        with self._lock:
            if self._events.maxlen != new_max:
                self._events = deque(self._events, maxlen=new_max)
            self._tracker.set_max_events(new_max)
        self.monitor.set_max_fps(int(cfg["preview_max_fps"]))
        self.monitor.configure_ocr(threads=cfg["ocr_threads"], fast=cfg["ocr_fast_mode"])

    def _write_settings_atomic(self, cfg: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.settings_path)

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._settings)

    def save_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            base = dict(self._settings)
        clean, err = _sanitize_settings(patch, base)
        if err:
            return {"ok": False, "error": err, "settings": base}
        try:
            self._write_settings_atomic(clean)
        except OSError as exc:
            return {"ok": False, "error": str(exc), "settings": base}
        with self._lock:
            self._settings = clean
        self._apply_settings_runtime(clean)
        self.diag.emit("settings_saved", lang=clean["lang"], theme=clean["theme"], capture_mode=clean["capture_mode"])
        return {"ok": True, "settings": dict(clean)}

    def reset_settings(self) -> dict[str, Any]:
        clean = dict(DEFAULT_SETTINGS)
        try:
            self._write_settings_atomic(clean)
        except OSError as exc:
            return {"ok": False, "error": str(exc), "settings": self.get_settings()}
        with self._lock:
            self._settings = clean
        self._apply_settings_runtime(clean)
        self.diag.emit("settings_reset")
        return {"ok": True, "settings": dict(clean)}

    def set_release_seen(self, seen: bool) -> bool:
        """Remember release notes separately from user settings and profiles."""
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            marker = self.data_dir / "release-seen.txt"
            marker.write_text(__version__ if seen else "", encoding="utf-8")
            return True
        except OSError:
            return False

    def get_bootstrap(self) -> dict[str, Any]:
        try:
            seen = (self.data_dir / "release-seen.txt").read_text(encoding="utf-8") == __version__
        except (OSError, UnicodeError):
            seen = False
        return {
            "release_seen": seen,
            "package": PACKAGE_NAME,
            "version": __version__,
            "catalog": GGX_CATALOG.to_dict(),
            "profiles": self.list_profiles(),
            "pending": self.get_pending(),
            "settings": self.get_settings(),
            "history": self.get_run_history(),
            "paths": {
                "data_dir": str(self.data_dir),
                "ledger_path": str(self.ledger_path),
            },
            "default_preset": "launch_replay",
            "default_mode": "replay",
            "environment": self.check_environment(),
        }

    def get_run_history(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._history)

    def run_doctor(self, mode: str = "offline", adb_path: str = "", serial: str = "") -> dict[str, Any]:
        res_path = self.resource_dir
        if mode == "observe":
            chosen_adb = adb_path or self.get_settings().get("adb_path", "")
            return run_doctor_observe(
                resource_dir=res_path,
                ledger_path=self.ledger_path,
                adb_path=chosen_adb,
                serial=serial,
            )
        return run_doctor_offline(resource_dir=res_path, ledger_path=self.ledger_path)

    def check_environment(self, resource_dir: str = "") -> dict[str, Any]:
        res_path = Path(resource_dir) if resource_dir else self.resource_dir
        return probe_environment(resource_dir=res_path)

    def connect_local_device(self, endpoint: str, adb_path: str = "") -> dict[str, Any]:
        """Explicit loopback connection. Never restart ADB or disconnect other devices."""
        with self._lock:
            if self._status in ("running", "stopping"):
                return {"ok": False, "error": "任务运行中，请在结束后连接设备"}
        host, _, port = str(endpoint).strip().rpartition(":")
        if (host not in ("localhost", "127.0.0.1") or not port.isascii() or not port.isdigit()
                or len(port) > 5 or not 1 <= int(port) <= 65535):
            return {"ok": False, "error": "请输入本地模拟器地址，例如 127.0.0.1:16384"}
        explicit_adb = str(adb_path or "").strip().strip('"').strip("'").strip()
        saved_adb = str(self.get_settings().get("adb_path", "") or "").strip().strip('"').strip("'").strip()
        if explicit_adb:
            paths = discover_adb_paths(explicit_adb)
        elif saved_adb and Path(saved_adb).is_file():
            paths = [Path(saved_adb)]
        else:
            paths = discover_adb_paths("")
        if not paths:
            return {"ok": False, "error": "未找到 ADB，请检查 adb.exe 路径"}
        serial = f"127.0.0.1:{int(port)}"
        try:
            ok, message = connect_endpoint(paths[0], serial)
            if ok:
                last_exc: AdbError | None = None
                for attempt in range(4):
                    try:
                        resolve_device(list_devices(paths[0]), adb_path=paths[0], serial=serial)
                        last_exc = None
                        break
                    except (DeviceNotFoundError, DeviceStateError) as exc:
                        last_exc = exc
                        if attempt < 3:
                            time.sleep(0.35)
                if last_exc is not None:
                    return {"ok": False, "serial": serial, "error": str(last_exc)}
        except (AdbError, OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": ok, "serial": serial, "error": "" if ok else message}

    def list_devices(self, adb_path: str = "") -> dict[str, Any]:
        paths = discover_adb_paths(str(adb_path or "").strip().strip('"').strip("'").strip())
        if not paths:
            return {
                "ok": False,
                "adb_path": "",
                "devices": [],
                "error": "未找到 ADB 可执行文件；请在设备面板中指定 adb.exe 路径或检查模拟器安装。",
            }
        chosen = paths[0]
        try:
            devs = list_devices(chosen)
            return {
                "ok": True,
                "adb_path": str(chosen),
                "adb_candidates": [str(p) for p in paths],
                "devices": [
                    {
                        "serial": d.serial,
                        "state": d.state,
                        "model": d.model,
                        "online": d.online,
                    }
                    for d in devs
                ],
                "error": "",
            }
        except (AdbError, OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "adb_path": str(chosen), "devices": [], "error": str(exc)}

    def get_capabilities(self) -> dict[str, Any]:
        return assess_capabilities(self.resource_dir, mode="live")

    def list_profiles(self) -> list[dict[str, Any]]:
        if not self.profiles_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for p in sorted(self.profiles_dir.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    sanitized = _strip_authorization(data)
                    diffs = check_plan_live_compatibility(sanitized, resource_dir=self.resource_dir)
                    out.append({"name": p.stem, "plan": sanitized, "compatibility_diffs": diffs})
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def save_profile(self, name: str, raw_plan: dict[str, Any]) -> dict[str, Any]:
        safe_name = _safe_profile_name(name)
        if not safe_name:
            return {"ok": False, "error": "方案名称不能为空"}
        clean_input = _strip_authorization(raw_plan) if isinstance(raw_plan, dict) else raw_plan
        is_live_draft = isinstance(clean_input, dict) and clean_input.get("mode") == "live"
        val = self.validate_plan(clean_input, draft=is_live_draft)
        if not val["ok"]:
            return {"ok": False, "error": "方案校验失败，未保存", "issues": val["issues"]}
        storable = _strip_authorization(val["plan"])
        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        path = self.profiles_dir / f"{safe_name}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(storable, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
        return {"ok": True, "name": safe_name, "path": str(path)}

    def rename_profile(self, old_name: str, new_name: str) -> dict[str, Any]:
        src_name = Path(str(old_name)).name
        dst_name = _safe_profile_name(new_name)
        if not dst_name:
            return {"ok": False, "error": "新名称不能为空"}
        src = self.profiles_dir / f"{src_name}.json"
        dst = self.profiles_dir / f"{dst_name}.json"
        if not src.is_file():
            return {"ok": False, "error": "原方案不存在"}
        if dst.exists() and dst.resolve() != src.resolve():
            return {"ok": False, "error": "目标方案名称已存在"}
        src.rename(dst)
        return {"ok": True, "old_name": src_name, "name": dst_name}

    def duplicate_profile(self, name: str, new_name: str = "") -> dict[str, Any]:
        src_name = Path(str(name)).name
        src = self.profiles_dir / f"{src_name}.json"
        if not src.is_file():
            return {"ok": False, "error": "原方案不存在"}
        dst_name = _safe_profile_name(new_name) or _safe_profile_name(f"{src_name}_copy")
        if not dst_name:
            return {"ok": False, "error": "副本名称无效"}
        dst = self.profiles_dir / f"{dst_name}.json"
        if dst.exists():
            idx = 2
            while (self.profiles_dir / f"{dst_name}_{idx}.json").exists():
                idx += 1
            dst_name = f"{dst_name}_{idx}"
            dst = self.profiles_dir / f"{dst_name}.json"
        try:
            raw = json.loads(src.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": str(exc)}
        return self.save_profile(dst_name, raw)

    def delete_profile(self, name: str) -> dict[str, Any]:
        safe_name = Path(str(name)).name
        path = self.profiles_dir / f"{safe_name}.json"
        if path.is_file():
            path.unlink()
            return {"ok": True}
        return {"ok": False, "error": "方案不存在"}

    def validate_plan(self, raw_plan: dict[str, Any], insert_launch: bool = False, draft: bool = False) -> dict[str, Any]:
        plan_input = raw_plan
        if draft and isinstance(raw_plan, dict) and raw_plan.get("mode") == "live":
            raw_auth = raw_plan.get("authorization")
            if not isinstance(raw_auth, dict) or not raw_auth.get("confirmed"):
                queue_tasks = sorted({
                    str(it.get("task", ""))
                    for it in (raw_plan.get("queue") or [])
                    if isinstance(it, dict) and it.get("task")
                })
                if insert_launch and "launch" not in queue_tasks:
                    queue_tasks.append("launch")
                caps = []
                for row in raw_plan.get("queue") or []:
                    if not isinstance(row, dict) or row.get("task") != "daily":
                        continue
                    params = row.get("params")
                    choices = params.get("allow_children") if isinstance(params, dict) else None
                    if isinstance(choices, list) and choices:
                        caps = ["daily.allow_children"]
                        for key, target in DAILY_CHILD_TASKS.items():
                            if key in choices and target not in queue_tasks:
                                queue_tasks.append(target)
                plan_input = {
                    **raw_plan,
                    "authorization": {
                        "confirmed": True,
                        "account_confirmed": True,
                        "allowed_tasks": queue_tasks,
                        "allowed_capabilities": caps,
                    },
                }
        try:
            frozen = validate_and_freeze(plan_input, catalog=GGX_CATALOG, insert_launch=bool(insert_launch))
            auth = frozen.authorization
            dev = frozen.device
            limited_notes: list[str] = []
            quest_max_cap: int | None = None
            caps_report = assess_capabilities(self.resource_dir, mode=frozen.mode)
            for it in frozen.queue:
                t_info = (caps_report.get("tasks") or {}).get(it.task) or {}
                if t_info.get("status") == "limited" and t_info.get("limitations"):
                    limited_notes.append(f"{it.task}: {t_info['limitations'][0]}")
                if it.task == "quest" and it.params_dict().get("times") == -1:
                    quest_max_cap = 20
            summary = {
                "mode": frozen.mode,
                "anon_account_id": auth.anon_account_id if auth is not None else "",
                "region": auth.region if auth is not None else "",
                "device_serial": dev.serial if dev is not None else "",
                "tasks": [it.task for it in frozen.queue],
                "capabilities": list(auth.allowed_capabilities) if auth is not None else [],
                "quest_max_cap": quest_max_cap,
                "limited_tasks": limited_notes,
            }
            return {
                "ok": True,
                "digest": frozen.digest,
                "plan": frozen.to_dict(),
                "confirmation_summary": summary,
                "issues": [],
            }
        except PlanValidationError as exc:
            return {
                "ok": False,
                "digest": "",
                "plan": None,
                "issues": [i.to_dict() for i in exc.issues],
            }

    def get_pending(self) -> dict[str, Any]:
        if not self.ledger_path.is_file():
            return {"ok": True, "count": 0, "items": [], "error": ""}
        try:
            with LedgerStore(self.ledger_path, mode="live", read_only=True) as store:
                items = [r.to_dict() for r in store.list_pending()]
                return {"ok": True, "count": len(items), "items": items, "error": ""}
        except (CorruptLedgerError, LedgerError) as exc:
            return {"ok": False, "count": 0, "items": [], "error": str(exc)}

    def resolve_pending(
        self,
        operation_id: str,
        disposition: str,
        reason: str,
        evidence: str = "",
        expected_version: int | None = None,
        operator: str = "studio_manual",
    ) -> dict[str, Any]:
        with self._lock:
            if self._status in ("running", "stopping"):
                return {"ok": False, "error": "任务运行或停止中，禁止人工处置账本"}
        try:
            cleaned_reason, cleaned_evidence = validate_manual_disposition(reason, evidence)
            with LedgerStore(self.ledger_path, mode="live") as store:
                out = ReconciliationService(store, lock_path=self.lock_path).resolve_manual(
                    operation_id,
                    disposition=disposition,
                    reason=cleaned_reason,
                    evidence=cleaned_evidence,
                    expected_version=expected_version,
                    operator=operator,
                )
            self.diag.emit("pending_resolved", operation_id=operation_id, disposition=disposition, reason=cleaned_reason)
            return {"ok": True, **out}
        except WriterLockError as exc:
            return {"ok": False, "code": "writer_lock_held", "error": str(exc)}
        except LedgerConflictError as exc:
            return {"ok": False, "code": "version_conflict", "error": str(exc)}
        except (CorruptLedgerError, LedgerError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    def _record_history_locked(self, run_id: str) -> None:
        if not run_id or run_id in self._recorded_run_ids:
            return
        self._recorded_run_ids.append(run_id)
        elapsed_ms = int((time.monotonic() - self._started_at) * 1000) if self._started_at is not None else 0
        self._history.appendleft(
            {
                "run_id": run_id,
                "mode": self._mode,
                "device_serial": self._device_serial,
                "status": self._status,
                "elapsed_ms": elapsed_ms,
                "total_events": self._total_events,
                "summary": dict(self._summary),
                "error": self._last_error,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
        )

    def _ingest_event_line(self, line: str) -> None:
        with self._lock:
            res = self._tracker.ingest_line(line)
            if not res.accepted or res.event is None:
                return
            ev = res.event
            self._events.append(ev)
            self._total_events += 1
            ev_type = ev.get("type")
            if ev_type == "cadence_ack":
                if (ev.get("applied") and ev.get("version") == self._cadence_version
                        and ev.get("interval_ms") in ALLOWED_CAPTURE_INTERVALS_MS and self._status == "running"):
                    self._active_interval_ms = int(ev["interval_ms"])
            elif ev_type == "page_changed":
                self._current_page = {
                    "page": str(ev.get("page") or ""),
                    "subpage": str(ev.get("subpage") or ""),
                    "overlay": ev.get("overlay"),
                    "tab": ev.get("tab"),
                    "state": str(ev.get("state") or "confirmed"),
                    "frame_id": ev.get("frame_id"),
                    "missing_signals": list(ev.get("missing_signals") or []),
                    "conflict_signals": list(ev.get("conflict_signals") or []),
                    "evidence": list(ev.get("evidence") or []),
                    "fields": dict(self._current_page.get("fields") or {}) if ev.get("page") == self._current_page.get("page") else {},
                }
            elif ev_type == "field_changed":
                fk = str(ev.get("field") or "")
                if fk:
                    cur_fields = dict(self._current_page.get("fields") or {})
                    cur_fields[fk] = {
                        "field": fk,
                        "label": str(ev.get("label") or fk),
                        "value": ev.get("value"),
                        "unit": str(ev.get("unit") or ""),
                        "available": ev.get("available", True),
                        "enabled": ev.get("enabled"),
                        "source": str(ev.get("source") or ""),
                        "box": ev.get("box"),
                        "score": ev.get("score"),
                        "frame_id": ev.get("frame_id"),
                    }
                    self._current_page["fields"] = cur_fields
            elif ev_type == "item_done":
                item_id = str(ev.get("item_id", ""))
                if item_id:
                    self._results[item_id] = ev
            elif ev_type == "stop_ack":
                # Keep "stopping" until worker actually exits or emits run_done (A06)
                pass
            elif ev_type == "run_done":
                self._summary = dict(ev.get("summary") or {})
                if ev.get("cancelled"):
                    self._status = "stopped"
                elif ev.get("ok"):
                    self._status = "done"
                else:
                    self._status = "error"
                    self._last_error = str(ev.get("error", ""))
                self._record_history_locked(self._run_id)
                # Close worker stdin immediately on terminal event so worker exits cleanly (no idle zombie process)
                if self._proc and self._proc.stdin and not self._proc.stdin.closed:
                    try:
                        self._proc.stdin.close()
                    except (OSError, ValueError):
                        pass
            need_snap = res.need_snapshot and self._proc and self._proc.stdin and not self._proc.stdin.closed
            proc_for_snap = self._proc if need_snap else None
            snap_run_id = self._run_id
        # Persist business log OUTSIDE self._lock and surface IO errors visibly (M04)
        if ev_type in ("page_changed", "field_changed", "decision", "action_simulated", "action_dispatched", "verified", "item_done", "run_done"):
            try:
                self.business_log.append(ev)
            except OSError as exc:
                self._last_error = f"log_io_error:{exc}"
                self.diag.emit("business_log_io_error", error=str(exc))
        if proc_for_snap is not None and proc_for_snap.stdin and not proc_for_snap.stdin.closed:
            try:
                proc_for_snap.stdin.write(json.dumps({"v": PROTOCOL_VERSION, "cmd": "snapshot", "run_id": snap_run_id}) + "\n")
                proc_for_snap.stdin.flush()
            except (OSError, ValueError):
                pass

    def _drain_stderr(self, proc: subprocess.Popen[str]) -> None:
        if not proc.stderr:
            return
        try:
            with proc.stderr:
                for line in proc.stderr:
                    txt = line.strip()
                    if txt:
                        with self._lock:
                            self._stderr_tail.append(txt[:300])
        except Exception:
            pass

    def _read_worker(self, proc: subprocess.Popen[str], run_id: str, stderr_thread: threading.Thread | None) -> None:
        try:
            if proc.stdout:
                with proc.stdout:
                    for line in proc.stdout:
                        if line.strip():
                            self._ingest_event_line(line)
        finally:
            if proc.stdin and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            if stderr_thread is not None:
                stderr_thread.join(timeout=1.5)
            rc = proc.wait()
            with self._lock:
                self._proc = None
                if self._status == "running":
                    # P02/P06: rc == 0 WITHOUT run_done MUST be treated as error: missing_terminal_event!
                    self._status = "error"
                    if rc != 0:
                        if not self._last_error:
                            tail = self._stderr_tail[-1] if self._stderr_tail else f"worker_exited:{rc}"
                            self._last_error = tail
                    else:
                        self._last_error = "missing_terminal_event"
                elif self._status == "stopping":
                    self._status = "stopped"
                self._record_history_locked(run_id)
                self._stdout_thread = None
                self._stderr_thread = None

    def start_run(self, raw_plan: dict[str, Any], confirmation_digest: str = "", insert_launch: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._status in ("running", "stopping"):
                return {"ok": False, "error": "已有运行中或停止中的任务，禁止重复启动"}
            old_proc = self._proc
            old_out = self._stdout_thread
            old_err = self._stderr_thread

        # If a previous worker already emitted run_done and is finishing pipe teardown, reap it cleanly first
        if old_proc is not None or old_out is not None or old_err is not None:
            if old_proc is not None and old_proc.stdin and not old_proc.stdin.closed:
                try:
                    old_proc.stdin.close()
                except Exception:
                    pass
            if old_out is not None and old_out.is_alive() and old_out is not threading.current_thread():
                old_out.join(timeout=2.0)
            if old_err is not None and old_err.is_alive() and old_err is not threading.current_thread():
                old_err.join(timeout=1.5)
            if old_proc is not None and old_proc.poll() is None:
                try:
                    old_proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    return {"ok": False, "error": "上一工作进程仍在退出，请稍候重试"}

        with self._lock:
            if self._proc is not None or self._status in ("running", "stopping"):
                return {"ok": False, "error": "已有运行中或停止中的任务，禁止重复启动"}

        val = self.validate_plan(raw_plan, insert_launch=bool(insert_launch))
        if not val["ok"]:
            return {"ok": False, "error": "计划校验未通过", "issues": val["issues"]}

        frozen_dict = val["plan"]
        worker_plan = _strip_frozen_meta(frozen_dict)
        digest = val["digest"]
        mode = frozen_dict["mode"]

        if mode == "live":
            pending = self.get_pending()
            if not pending["ok"] or pending["count"] > 0:
                return {"ok": False, "error": "存在待核实账本记录或账本异常，已阻断实跑"}
            if confirmation_digest != digest:
                return {"ok": False, "error": "确认摘要与当前计划不一致，请重新确认"}

        run_id = f"r_{uuid.uuid4().hex[:8]}"
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        src_root = Path(__file__).resolve().parents[2]
        dev_cli = src_root / "standalone" / "cli.py"
        if dev_cli.is_file():
            bootstrap = (
                f"import sys; sys.path.insert(0, {str(src_root)!r}); "
                "from standalone.worker import WorkerServer; raise SystemExit(WorkerServer().serve())"
            )
            worker_cmd = [sys.executable, "-c", bootstrap]
        else:
            worker_cmd = [sys.executable, "-I", "-m", "standalone", "worker"]

        try:
            proc = subprocess.Popen(
                worker_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
        except OSError as exc:
            return {"ok": False, "error": f"无法启动工作进程: {exc}"}

        with self._lock:
            self._proc = proc
            self._run_id = run_id
            self._mode = mode
            self._device_serial = (frozen_dict.get("device") or {}).get("serial", "")
            self._status = "running"
            self._started_at = time.monotonic()
            self._events.clear()
            self._stderr_tail.clear()
            self._total_events = 0
            self._results.clear()
            self._summary = {}
            self._last_error = ""
            self._current_page = {"page": "", "state": "running", "frame_id": None, "overlay": None, "tab": None, "fields": {}, "missing_signals": [], "conflict_signals": [], "evidence": []}
            self._tracker.reset(run_id)
            cur_interval = int(self._settings["script_capture_interval_ms"])
            self._active_interval_ms = cur_interval
            cfg_snapshot = dict(self._settings)

        res_dir = self.resource_dir if self.resource_dir is not None else resolve_resource_dir()
        dev_adb = (frozen_dict.get("device") or {}).get("adb_path", "") or str(cfg_snapshot.get("adb_path", ""))
        auth_dict = frozen_dict.get("authorization") or {}
        runtime_config = {
            "adb_path": dev_adb,
            "resource_dir": str(res_dir),
            "ledger_path": str(self.ledger_path),
            "capture_mode": str(cfg_snapshot.get("capture_mode", "auto")),
            "mumu_vm_index": int(cfg_snapshot.get("mumu_vm_index", 0)),
            "ocr_fast_mode": bool(cfg_snapshot.get("ocr_fast_mode", True)),
            "ocr_threads": int(cfg_snapshot.get("ocr_threads", 0)),
            "anon_account_id": str(auth_dict.get("anon_account_id") or ""),
            "region": str(auth_dict.get("region") or ""),
        }
        start_cmd = json.dumps(
            {
                "v": PROTOCOL_VERSION,
                "cmd": "start",
                "run_id": run_id,
                "plan": worker_plan,
                "interval_ms": cur_interval,
                "runtime_config": runtime_config,
            },
            ensure_ascii=False,
        )
        assert proc.stdin is not None
        try:
            proc.stdin.write(start_cmd + "\n")
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self.stop_run("start_write_failed")
            return {"ok": False, "error": f"发送启动命令失败: {exc}"}

        stderr_t = threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True, name=f"muv-err-{run_id}")
        stdout_t = threading.Thread(target=self._read_worker, args=(proc, run_id, stderr_t), daemon=True, name=f"muv-out-{run_id}")
        with self._lock:
            self._stderr_thread = stderr_t
            self._stdout_thread = stdout_t
        stderr_t.start()
        stdout_t.start()
        self.diag.emit("run_started", run_id=run_id, mode=mode, digest=digest)
        return {"ok": True, "run_id": run_id, "digest": digest, "status": "running"}

    def stop_run(self, reason: str = "ui_stop") -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            run_id = self._run_id
            out_t = self._stdout_thread
            err_t = self._stderr_thread
            if proc is None:
                if out_t is not None and out_t.is_alive() and out_t is not threading.current_thread():
                    out_t.join(timeout=1.5)
                if err_t is not None and err_t.is_alive() and err_t is not threading.current_thread():
                    err_t.join(timeout=1.5)
                return {"ok": True, "status": self._status, "already_stopped": True}
            self._status = "stopping"

        if proc.stdin and not proc.stdin.closed:
            try:
                cancel_cmd = json.dumps({"v": PROTOCOL_VERSION, "cmd": "cancel", "run_id": run_id, "reason": reason})
                proc.stdin.write(cancel_cmd + "\n")
                proc.stdin.flush()
                proc.stdin.close()
            except (OSError, ValueError):
                pass

        forced_stop = False
        try:
            proc.wait(timeout=2.5)
        except subprocess.TimeoutExpired:
            forced_stop = True
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

        if out_t is not None and out_t is not threading.current_thread():
            out_t.join(timeout=2.0)
        if err_t is not None and err_t is not threading.current_thread():
            err_t.join(timeout=1.5)

        with self._lock:
            if self._status == "stopping":
                self._status = "stopped"
            if forced_stop:
                self._last_error = self._last_error or "forced_stop_incomplete"
        self.diag.emit("run_stopped", run_id=run_id, reason=reason, forced_stop=forced_stop)
        return {"ok": True, "status": "stopped", "forced_stop": forced_stop, "incomplete": forced_stop}

    def poll_state(self, since_seq: int = 0) -> dict[str, Any]:
        with self._lock:
            elapsed_ms = int((time.monotonic() - self._started_at) * 1000) if self._started_at is not None else 0
            want_after = int(since_seq)
            oldest_seq = int(self._events[0].get("seq", 0)) if self._events else 0
            gap_detected = bool(
                self._events
                and ((want_after == 0 and oldest_seq > 1) or (want_after > 0 and oldest_seq > want_after + 1))
            )
            gap_range = [want_after + 1, oldest_seq - 1] if gap_detected else None
            inc = [e for e in self._events if int(e.get("seq", 0)) > want_after]
            # M04/T10: return earliest unread page so intermediate events are NEVER silently skipped!
            page = inc[:300]
            next_seq = int(page[-1].get("seq", want_after)) if page else want_after
            has_more = len(inc) > 300
            s_interval = self._active_interval_ms if self._status == "running" else int(self._settings["script_capture_interval_ms"])
            p_fps = int(self._settings["preview_max_fps"])
            return {
                "status": self._status,
                "run_id": self._run_id,
                "mode": self._mode,
                "device_serial": self._device_serial,
                "elapsed_ms": elapsed_ms,
                "total_events": self._total_events,
                "buffered_events": len(self._events),
                "events": page,
                "next_seq": next_seq,
                "oldest_seq": oldest_seq,
                "has_more": has_more,
                "gap_detected": gap_detected,
                "gap_range": gap_range,
                "results": dict(self._results),
                "summary": dict(self._summary),
                "error": self._last_error,
                "preview_paused": self._preview_paused,
                "current_page": dict(self._current_page),
                "script_capture_interval_ms": s_interval,
                "preview_max_fps": p_fps,
                "effective_preview_fps": float(p_fps),
            }

    def set_preview_paused(self, paused: bool) -> dict[str, Any]:
        with self._lock:
            self._preview_paused = bool(paused)
        self.monitor.set_paused(bool(paused))
        return {"ok": True, "preview_paused": bool(paused)}

    def start_monitor(self, serial: str, adb_path: str = "", max_fps: int | None = None) -> dict[str, Any]:
        dev_serial = str(serial or "").strip() or str(self._settings.get("default_device_serial", "")).strip()
        if not dev_serial:
            return {"ok": False, "error": "未指定设备序列号"}
        chosen_adb = str(adb_path or "").strip().strip('"').strip("'").strip() or self._settings.get("adb_path", "")
        if not chosen_adb:
            found = discover_adb_paths()
            if not found:
                return {"ok": False, "error": "未找到 adb.exe，请在设置中配置路径"}
            chosen_adb = str(found[0])
        if not Path(chosen_adb).is_file():
            return {"ok": False, "error": f"adb.exe 不存在: {chosen_adb}"}
        try:
            path = Path(chosen_adb)
            bound = resolve_device(list_devices(path), adb_path=path, serial=dev_serial,
                                   session_id=f"mon_{uuid.uuid4().hex[:8]}")
        except (AdbError, OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": str(exc)}
        cfg = self.get_settings()
        fps = int(max_fps) if max_fps is not None else int(cfg["preview_max_fps"])
        snap = self.monitor.start(bound, max_fps=fps, capture_mode=cfg["capture_mode"],
                                  mumu_vm_index=cfg["mumu_vm_index"])
        with self._lock:
            self._preview_paused = False
        self.diag.emit("monitor_started", serial=dev_serial, max_fps=fps)
        return {"ok": True, **snap}

    def stop_monitor(self) -> dict[str, Any]:
        self.monitor.stop()
        with self._lock:
            self._preview_paused = True
        self.diag.emit("monitor_stopped")
        return {"ok": True, "active": False}

    def set_monitor_paused(self, paused: bool) -> dict[str, Any]:
        p = self.monitor.set_paused(bool(paused))
        with self._lock:
            self._preview_paused = p
        return {"ok": True, "paused": p}

    def poll_monitor(self, last_seq: int = 0) -> dict[str, Any]:
        snap = self.monitor.snapshot(include_image=True, last_seq=int(last_seq), wait_ms=16)
        with self._lock:
            s_interval = self._active_interval_ms if self._status == "running" else int(self._settings["script_capture_interval_ms"])
            p_fps = int(self._settings["preview_max_fps"])
            snap["script_capture_interval_ms"] = s_interval
            snap["effective_preview_fps"] = float(snap.get("max_fps", p_fps))
            snap["script_running"] = self._status == "running"
        return snap

    def parse_monitor_frame(self) -> dict[str, Any]:
        return self.monitor.parse_current_frame()

    def register_popout_hooks(self, opener: Any, closer: Any) -> None:
        self._popout_opener = opener
        self._popout_closer = closer

    def open_popout_monitor(self) -> dict[str, Any]:
        if callable(self._popout_opener):
            try:
                return dict(self._popout_opener() or {"ok": True})
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": False, "error": "popout_not_available"}

    def close_popout_monitor(self) -> dict[str, Any]:
        if callable(self._popout_closer):
            try:
                return dict(self._popout_closer() or {"ok": True})
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True}

    def set_live_cadence(self, interval_ms: int) -> dict[str, Any]:
        clamped = normalize_capture_interval_ms(interval_ms, fallback=DEFAULT_SCRIPT_CAPTURE_INTERVAL_MS)
        saved = self.save_settings({"script_capture_interval_ms": clamped})
        if not saved["ok"]:
            return saved
        with self._lock:
            self._cadence_version += 1
            ver = self._cadence_version
            proc = self._proc
            run_id = self._run_id
        forwarded = False
        if proc is not None and proc.stdin and not proc.stdin.closed:
            try:
                cmd = json.dumps({"v": PROTOCOL_VERSION, "cmd": "set_cadence", "run_id": run_id, "interval_ms": clamped, "version": ver})
                proc.stdin.write(cmd + "\n")
                proc.stdin.flush()
                forwarded = True
            except (OSError, ValueError):
                forwarded = False
        return {
            "ok": bool(saved.get("ok")),
            "interval_ms": clamped,
            "version": ver,
            "forwarded": forwarded,
            "allowed": list(ALLOWED_CAPTURE_INTERVALS_MS),
        }

    def query_business_log(
        self,
        run_id: str = "",
        item_id: str = "",
        task: str = "",
        event_type: str = "",
        keyword: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        return self.business_log.query(
            run_id=str(run_id or ""),
            item_id=str(item_id or ""),
            task=str(task or ""),
            event_type=str(event_type or ""),
            keyword=str(keyword or ""),
            limit=int(limit),
            offset=int(offset),
        )

    def import_legacy_preview(self, file_path: str) -> dict[str, Any]:
        return import_legacy_instance(file_path).to_dict()

    def import_legacy_save(self, name: str, file_path: str) -> dict[str, Any]:
        preview = import_legacy_instance(file_path)
        if not preview.ok or preview.plan is None:
            return {"ok": False, "errors": preview.errors, "diff_report": preview.diff_report}
        saved = self.save_profile(name, preview.plan)
        return {**saved, "diff_report": preview.diff_report, "pending_selection": preview.pending_selection}

    def export_diagnostics(self, out_zip: str = "", preview_only: bool = True) -> dict[str, Any]:
        log_file = self.data_dir / "logs" / "diagnostics.jsonl"
        target = Path(out_zip) if out_zip else (self.data_dir / "diagnostics-export.zip")
        return export_redacted_bundle(target, files=[log_file], preview_only=bool(preview_only))

    def shutdown(self) -> None:
        try:
            self.close_popout_monitor()
        except Exception:
            pass
        try:
            self.monitor.close()
        except Exception:
            pass
        self.stop_run("window_closed")
