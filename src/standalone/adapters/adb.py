"""Independent ADB discovery, listing, explicit connect, and strict device binding (H01)."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Callable, Iterable, Sequence
import uuid

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_IS_WIN = os.name == "nt"

_EMULATOR_ADB_CANDIDATES: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("mumu", (r"shell\adb.exe", r"nx_main\adb.exe", r"nx_device\15.0\shell\adb.exe", r"adb.exe"), ("MuMu",)),
    ("ldplayer", (r"adb.exe", r"shell\adb.exe"), ("LDPlayer", "雷电")),
    ("nox", (r"bin\nox_adb.exe", r"nox_adb.exe", r"bin\adb.exe"), ("Nox", "夜神")),
    ("bluestacks", (r"HD-Adb.exe", r"adb.exe"), ("BlueStacks",)),
    ("memu", (r"adb.exe", r"MEmuConsole\adb.exe"), ("MEmu", "Microvirt", "逍遥")),
)

_KEY_VAL_RE = re.compile(r"^([a-zA-Z0-9_]+):(.+)$")


class AdbError(Exception):
    """Base error for ADB discovery, listing, and binding failures."""


class AdbPathError(AdbError):
    """Raised when an explicit or discovered ADB executable path is invalid."""


class DeviceNotFoundError(AdbError):
    """Raised when the requested device (or any device) is not present."""


class DeviceStateError(AdbError):
    """Raised when a matched device is offline, unauthorized, or otherwise unusable."""


class AmbiguousDeviceError(AdbError):
    """Raised when multiple devices match and selection is not explicit/unique."""


class AdbCommandError(AdbError):
    """Raised when an ADB subprocess invocation fails or times out."""


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: str
    product: str = ""
    model: str = ""
    device: str = ""
    transport_id: str = ""

    @property
    def online(self) -> bool:
        return self.state == "device"


@dataclass(frozen=True)
class BoundDevice:
    adb_path: Path
    serial: str
    state: str
    model: str
    session_id: str

    def to_dict(self) -> dict[str, str]:
        return {
            "adb_path": str(self.adb_path),
            "serial": self.serial,
            "state": self.state,
            "model": self.model,
            "session_id": self.session_id,
        }


RunnerFn = Callable[[list[str], float], tuple[int, str, str]]


def default_text_runner(cmd: list[str], timeout_s: float) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_s,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdbCommandError(f"ADB 命令超时 ({timeout_s}s): {' '.join(cmd)}") from exc
    except OSError as exc:
        raise AdbCommandError(f"ADB 启动失败: {exc}") from exc
    stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
    stderr = (proc.stderr or b"").decode("utf-8", errors="replace")
    return proc.returncode, stdout, stderr


def parse_devices_output(text: str) -> list[AdbDevice]:
    devices: list[AdbDevice] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("* ") or line.lower().startswith("list of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial = parts[0]
        state = parts[1]
        meta: dict[str, str] = {}
        for token in parts[2:]:
            m = _KEY_VAL_RE.match(token)
            if m:
                meta[m.group(1)] = m.group(2)
        devices.append(
            AdbDevice(
                serial=serial,
                state=state,
                product=meta.get("product", ""),
                model=meta.get("model", ""),
                device=meta.get("device", ""),
                transport_id=meta.get("transport_id", ""),
            )
        )
    return devices


def _scan_windows_emulators() -> list[Path]:
    if not _IS_WIN:
        return []
    found: list[Path] = []
    try:
        import winreg
    except ImportError:
        return found

    roots = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    install_dirs: list[tuple[str, Path]] = []
    for hive, subkey in roots:
        try:
            with winreg.OpenKey(hive, subkey) as handle:
                count = winreg.QueryInfoKey(handle)[0]
                for i in range(count):
                    try:
                        name = winreg.EnumKey(handle, i)
                        with winreg.OpenKey(handle, name) as item:
                            display, _ = winreg.QueryValueEx(item, "DisplayName")
                            try:
                                loc, _ = winreg.QueryValueEx(item, "InstallLocation")
                            except OSError:
                                loc, _ = winreg.QueryValueEx(item, "DisplayIcon")
                            if not display or not loc:
                                continue
                            p = Path(str(loc).split(",")[0].strip('"'))
                            if p.suffix.lower() in (".exe", ".ico"):
                                p = p.parent
                            install_dirs.append((str(display), p))
                    except OSError:
                        continue
        except OSError:
            continue

    for _key, rel_candidates, hints in _EMULATOR_ADB_CANDIDATES:
        for display, base_dir in install_dirs:
            if any(h.lower() in display.lower() for h in hints):
                for rel in rel_candidates:
                    cand = base_dir / rel
                    if cand.is_file():
                        found.append(cand)
    return found


def _scan_common_windows_emulator_dirs() -> list[Path]:
    """Fallback scan of common emulator install folders on C:-F: when registry lookup misses portable installs."""
    if not _IS_WIN:
        return []
    found: list[Path] = []
    sub_templates: tuple[tuple[str, tuple[str, ...]], ...] = (
        (r"MuMuPlayer", (r"nx_main\adb.exe", r"nx_device\15.0\shell\adb.exe", r"shell\adb.exe")),
        (r"MuMuPlayer-12.0", (r"shell\adb.exe", r"nx_main\adb.exe")),
        (r"Netease\MuMuPlayer-12.0", (r"shell\adb.exe", r"nx_main\adb.exe")),
        (r"Program Files\Netease\MuMuPlayer-12.0", (r"shell\adb.exe", r"nx_main\adb.exe")),
        (r"Program Files\Netease\MuMuPlayerGlobal-12.0", (r"shell\adb.exe", r"nx_main\adb.exe")),
        (r"Program Files\Netease\MuMu Player 12", (r"shell\adb.exe", r"nx_main\adb.exe")),
        (r"LDPlayer\LDPlayer9", (r"adb.exe",)),
        (r"LDPlayer\LDPlayer4.0", (r"adb.exe",)),
        (r"Program Files\LDPlayer9", (r"adb.exe",)),
        (r"Nox\bin", (r"nox_adb.exe", r"adb.exe")),
        (r"Program Files (x86)\Nox\bin", (r"nox_adb.exe", r"adb.exe")),
        (r"Program Files\BlueStacks_nxt", (r"HD-Adb.exe", r"adb.exe")),
        (r"Program Files\Microvirt\MEmu", (r"adb.exe",)),
    )
    for drive in ("C:", "D:", "E:", "F:"):
        root = Path(drive + "\\")
        if not root.exists():
            continue
        for base_rel, exe_rels in sub_templates:
            base = root / base_rel
            if not base.is_dir():
                continue
            for rel in exe_rels:
                cand = base / rel
                if cand.is_file():
                    found.append(cand)
    return found


def discover_adb_paths(explicit_path: str = "") -> list[Path]:
    candidates: list[Path] = []
    cleaned_explicit = str(explicit_path or "").strip().strip('"').strip("'").strip()
    if cleaned_explicit:
        p = Path(cleaned_explicit)
        return [p] if p.is_file() else []

    exe_name = "adb.exe" if _IS_WIN else "adb"
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_SDK_HOME"):
        val = os.environ.get(var, "").strip()
        if val:
            cand = Path(val) / "platform-tools" / exe_name
            if cand.is_file():
                candidates.append(cand)

    which_adb = shutil.which("adb") or (shutil.which("adb.exe") if _IS_WIN else None)
    if which_adb:
        cand = Path(which_adb)
        if cand.is_file():
            candidates.append(cand)

    candidates.extend(_scan_windows_emulators())
    candidates.extend(_scan_common_windows_emulator_dirs())

    # Deduplicate while preserving order
    unique: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        norm = os.path.normcase(str(p.resolve()))
        if norm not in seen:
            seen.add(norm)
            unique.append(p.resolve())
    return unique


def list_devices(
    adb_path: Path,
    *,
    runner: RunnerFn | None = None,
    timeout_s: float = 10.0,
    check_exists: bool = True,
) -> list[AdbDevice]:
    """List devices using `adb devices -l` ONLY. Never auto-connects or starts emulators."""
    path = Path(adb_path)
    if check_exists and not path.is_file():
        raise AdbPathError(f"ADB 路径不存在或不是文件: {path}")
    exec_fn = default_text_runner if runner is None else runner
    rc, stdout, stderr = exec_fn([str(path), "devices", "-l"], timeout_s)
    if rc != 0:
        raise AdbCommandError(f"adb devices -l 失败 (rc={rc}): {stderr.strip() or stdout.strip()}")
    return parse_devices_output(stdout)


def connect_endpoint(
    adb_path: Path,
    endpoint: str,
    *,
    runner: RunnerFn | None = None,
    timeout_s: float = 10.0,
    check_exists: bool = True,
) -> tuple[bool, str]:
    """Explicit connection entry point. Never called implicitly by list_devices."""
    path = Path(adb_path)
    if check_exists and not path.is_file():
        raise AdbPathError(f"ADB 路径不存在或不是文件: {path}")
    ep = endpoint.strip()
    if not ep:
        raise ValueError("endpoint 不能为空")
    exec_fn = default_text_runner if runner is None else runner
    rc, stdout, stderr = exec_fn([str(path), "connect", ep], timeout_s)
    msg = (stdout + "\n" + stderr).strip()
    ok = (rc == 0) and any(k in msg.lower() for k in ("connected to", "already connected"))
    return ok, msg


def resolve_device(
    devices: Sequence[AdbDevice],
    *,
    adb_path: Path,
    serial: str = "",
    name: str = "",
    session_id: str = "",
    check_exists: bool = True,
) -> BoundDevice:
    """Strictly bind exactly one online device without ever falling back to the first item."""
    path = Path(adb_path)
    if check_exists and not path.is_file():
        raise AdbPathError(f"指定的 ADB 路径无效: {path}")
    resolved_adb = path.resolve() if path.exists() else path

    target_serial = serial.strip()
    target_name = name.strip()
    if target_serial and target_name:
        raise ValueError("serial 与 name 不能同时指定")

    if target_serial:
        exact = [d for d in devices if d.serial == target_serial]
        if not exact:
            raise DeviceNotFoundError(
                f"未找到指定设备 '{target_serial}'（当前可见 {len(devices)} 台；禁止回退到其他设备）"
            )
        if len(exact) > 1:
            raise AmbiguousDeviceError(f"检测到多条相同序列号 '{target_serial}'")
        dev = exact[0]
        if not dev.online:
            raise DeviceStateError(f"设备 '{dev.serial}' 当前状态不可用: {dev.state}")
        return BoundDevice(
            adb_path=resolved_adb,
            serial=dev.serial,
            state=dev.state,
            model=dev.model,
            session_id=session_id or uuid.uuid4().hex[:12],
        )

    if target_name:
        matches = [d for d in devices if d.model and d.model.lower() == target_name.lower()]
        if not matches:
            raise DeviceNotFoundError(f"未找到型号为 '{target_name}' 的设备")
        if len(matches) > 1:
            raise AmbiguousDeviceError(
                f"型号 '{target_name}' 匹配到 {len(matches)} 台设备: {[d.serial for d in matches]}，请改用完整序列号"
            )
        dev = matches[0]
        if not dev.online:
            raise DeviceStateError(f"设备 '{dev.serial}'（{target_name}）状态不可用: {dev.state}")
        return BoundDevice(
            adb_path=resolved_adb,
            serial=dev.serial,
            state=dev.state,
            model=dev.model,
            session_id=session_id or uuid.uuid4().hex[:12],
        )

    # No explicit target: only bind if exactly one online device exists (and no ambiguity)
    online = [d for d in devices if d.online]
    if not online:
        if devices:
            states = ", ".join(f"{d.serial}={d.state}" for d in devices)
            raise DeviceStateError(f"无可用在线设备（当前状态：{states}）")
        raise DeviceNotFoundError("未发现任何 ADB 设备")
    if len(online) > 1:
        raise AmbiguousDeviceError(
            f"检测到 {len(online)} 台在线设备，请明确指定序列号: {[d.serial for d in online]}"
        )
    dev = online[0]
    return BoundDevice(
        adb_path=resolved_adb,
        serial=dev.serial,
        state=dev.state,
        model=dev.model,
        session_id=session_id or uuid.uuid4().hex[:12],
    )
