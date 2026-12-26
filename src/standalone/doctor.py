"""Offline and read-only device doctor checks plus acceptance grant gate (G02/G03)."""

from __future__ import annotations

from dataclasses import dataclass, field
from importlib import resources
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from .adapters.adb import AdbError, discover_adb_paths, list_devices
from .adapters.ledger import CorruptLedgerError, LedgerError, LedgerStore, default_ledger_path
from .adapters.replay import load_case, run_replay_case
from .env_probe import probe_environment, verify_ocr_assets
from .games.ggx.capabilities import assess_capabilities
from .games.ggx.pages.return_home import run_builtin_home_case
from .protocol import PROTOCOL_VERSION, EventStreamTracker

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class AcceptanceDeniedError(PermissionError):
    """Raised when an acceptance run violates its explicit AcceptanceGrant."""


@dataclass(frozen=True)
class AcceptanceGrant:
    """Explicit operator grant required before any live acceptance action (G03)."""

    serial: str
    task: str
    session_id: str
    expires_at_ms: int
    allowed_subactions: frozenset[str] = field(default_factory=frozenset)
    migrated: bool = True

    def check(
        self,
        *,
        serial: str,
        task: str,
        session_id: str,
        subaction: str = "",
        now_ms: int | None = None,
    ) -> None:
        current_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        if not self.migrated:
            raise AcceptanceDeniedError(f"任务 '{task}' 尚未完成迁移登记，拒绝实机授权")
        if current_ms > self.expires_at_ms:
            raise AcceptanceDeniedError("验收授权已过期，拒绝执行")
        if serial != self.serial:
            raise AcceptanceDeniedError(f"设备不匹配：授权={self.serial}，当前={serial}")
        if task != self.task:
            raise AcceptanceDeniedError(f"任务不匹配：授权={self.task}，当前={task}")
        if session_id != self.session_id:
            raise AcceptanceDeniedError(f"会话不匹配：授权={self.session_id}，当前={session_id}")
        if subaction and subaction not in self.allowed_subactions:
            raise AcceptanceDeniedError(f"子动作未授权：{subaction}")


def _resolve_default_resource_dir() -> Path:
    cwd_res = Path.cwd() / "resource"
    if (cwd_res / "model" / "ocr").is_dir():
        return cwd_res
    # Check relative to executable (portable package layout: <root>/python/python.exe -> <root>/resource)
    exe_res = Path(sys.executable).resolve().parent.parent / "resource"
    if (exe_res / "model" / "ocr").is_dir():
        return exe_res
    # Check relative to source tree (<repo>/src/standalone/doctor.py -> <repo>/resource)
    src_res = Path(__file__).resolve().parents[2] / "resource"
    if (src_res / "model" / "ocr").is_dir():
        return src_res
    return cwd_res


def _check_builtin_replays() -> dict[str, Any]:
    failures: list[str] = []
    details: dict[str, Any] = {}

    # 1. normal_two_step bundled case
    try:
        case_res = resources.files("standalone").joinpath("builtin_cases").joinpath("normal_two_step.json")
        case_path = Path(str(case_res))
        case = load_case(case_path)
        res = run_replay_case(case, base_dir=case_path.parent)
        details["normal_two_step"] = {"ok": res.ok, "status": res.status.value, "reason": res.reason}
        if not res.ok:
            failures.append(f"normal_two_step: {res.reason}")
    except Exception as exc:
        details["normal_two_step"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        failures.append(f"normal_two_step: {type(exc).__name__}: {exc}")

    # 2. HOME-02 return_home state-machine replay
    try:
        home_res = run_builtin_home_case("HOME-02")
        details["HOME-02"] = {
            "ok": bool(home_res.get("ok")),
            "status": home_res.get("status", ""),
            "reason": home_res.get("reason", ""),
        }
        if not home_res.get("ok"):
            failures.append(f"HOME-02: {home_res.get('reason', 'failed')}")
    except Exception as exc:
        details["HOME-02"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        failures.append(f"HOME-02: {type(exc).__name__}: {exc}")

    return {"ok": len(failures) == 0, "cases": details, "failures": failures}


def _check_worker_roundtrip(timeout_s: float = 10.0) -> dict[str, Any]:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    ping_line = json.dumps({"v": PROTOCOL_VERSION, "cmd": "ping", "run_id": "doctor"}) + "\n"
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-m", "standalone", "worker"],
            input=ping_line,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "elapsed_ms": int((time.monotonic() - t0) * 1000)}

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    if proc.returncode != 0:
        return {
            "ok": False,
            "error": f"worker_exit:{proc.returncode}: {proc.stderr.strip()}",
            "elapsed_ms": elapsed_ms,
        }

    tracker = EventStreamTracker("doctor")
    for line in (proc.stdout or "").splitlines():
        if not line.strip():
            continue
        res = tracker.ingest_line(line)
        if not res.accepted or res.event is None:
            return {"ok": False, "error": f"invalid_worker_event: {res.reason}", "elapsed_ms": elapsed_ms}
        if res.event.get("type") == "pong":
            return {"ok": True, "event": "pong", "elapsed_ms": elapsed_ms}

    return {"ok": False, "error": "missing_pong_response", "elapsed_ms": elapsed_ms}


def _check_ledger_rw(ledger_path: Path | None) -> dict[str, Any]:
    target = default_ledger_path("live") if ledger_path is None else Path(ledger_path)
    # Reject explicit directory paths immediately
    if target.exists() and target.is_dir():
        return {"ok": False, "path": str(target), "error": "ledger_path_is_directory"}

    probe_key = "__doctor_probe__"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # First verify the target DB itself opens and passes quick_check if present
        if target.is_file():
            with LedgerStore(target, mode="live", read_only=True) as existing:
                _ = existing.list_pending()
        # Verify writable directory + full schema/checkpoint write via a temp sqlite inside target.parent
        # (never mutates live operations table in an existing production ledger)
        with tempfile.TemporaryDirectory(prefix="muv_doctor_", dir=str(target.parent)) as tmpdir:
            probe_db = Path(tmpdir) / "doctor-probe.sqlite3"
            with LedgerStore(probe_db, mode="live") as store:
                store.save_checkpoint(probe_key, "doctor", "init", "ok")
                cp = store.get_checkpoint(probe_key)
                if cp is None or cp.get("next_safe_state") != "ok":
                    return {"ok": False, "path": str(target), "error": "checkpoint_readback_mismatch"}
        return {"ok": True, "path": str(target), "existing": target.is_file()}
    except (CorruptLedgerError, LedgerError, OSError) as exc:
        return {"ok": False, "path": str(target), "error": str(exc)}


def run_doctor_offline(
    *,
    resource_dir: Path | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Run all offline self-checks (no ADB calls, no device writes)."""
    res_dir = _resolve_default_resource_dir() if resource_dir is None else Path(resource_dir)
    env_report = probe_environment(resource_dir=None)
    ocr_report = verify_ocr_assets(res_dir)
    replay_report = _check_builtin_replays()
    worker_report = _check_worker_roundtrip()
    ledger_report = _check_ledger_rw(ledger_path)

    checks = {
        "python_webview2": {
            "ok": True,  # Missing WebView2 degrades Studio only; CLI remains functional
            "python_version": env_report["python"]["version"],
            "webview2": env_report["webview2"],
        },
        "packages": {
            "ok": True,
            "items": env_report["packages"],
        },
        "ocr_assets": ocr_report,
        "replays": replay_report,
        "worker_ipc": worker_report,
        "ledger": ledger_report,
    }

    blocking_failures: list[str] = []
    if not ocr_report["ok"]:
        blocking_failures.append("ocr_assets")
    if not replay_report["ok"]:
        blocking_failures.append("replays")
    if not worker_report["ok"]:
        blocking_failures.append("worker_ipc")
    if not ledger_report["ok"]:
        blocking_failures.append("ledger")

    return {
        "ok": len(blocking_failures) == 0,
        "mode": "offline",
        "blocking_failures": blocking_failures,
        "capabilities": assess_capabilities(res_dir, mode="live"),
        "checks": checks,
    }


def run_doctor_observe(
    *,
    resource_dir: Path | None = None,
    ledger_path: Path | None = None,
    adb_path: str = "",
    serial: str = "",
) -> dict[str, Any]:
    """Run offline checks plus read-only `adb devices -l` observation.

    Never auto-connects, never starts emulators, and never writes to any device.
    Absence of attached devices is reported cleanly without failing the offline layer.
    """
    offline = run_doctor_offline(resource_dir=resource_dir, ledger_path=ledger_path)
    paths = discover_adb_paths(adb_path)
    observe: dict[str, Any] = {
        "adb_found": bool(paths),
        "adb_path": str(paths[0]) if paths else "",
        "devices": [],
        "device_count": 0,
        "online_count": 0,
        "requested_serial": serial,
        "target_online": False,
        "error": "",
    }
    if paths:
        try:
            devs = list_devices(paths[0])
            observe["devices"] = [
                {
                    "serial": d.serial,
                    "state": d.state,
                    "model": d.model,
                    "online": d.online,
                }
                for d in devs
            ]
            observe["device_count"] = len(devs)
            observe["online_count"] = sum(1 for d in devs if d.online)
            if serial:
                observe["target_online"] = any(d.serial == serial and d.online for d in devs)
            else:
                observe["target_online"] = observe["online_count"] > 0
        except AdbError as exc:
            observe["error"] = str(exc)
    else:
        observe["error"] = "no_adb_found"

    return {
        **offline,
        "mode": "observe",
        "offline_ok": offline["ok"],
        "observe": observe,
    }
