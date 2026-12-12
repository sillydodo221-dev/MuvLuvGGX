"""ADB / 模拟器自动探测。

ADB 和模拟器按以下顺序探测。

1. 先看 `config/settings.json` 的 `adb_path` / `serial`（用户显式指定优先）；
2. 再按环境变量（ANDROID_HOME / ANDROID_SDK_ROOT）与 `PATH` 找 adb；
3. 再扫注册表卸载表 + 各模拟器常见安装目录，认出 MuMu / 雷电 / 夜神 /
   BlueStacks / MEmu / 逍遥，并顺带找到它们的管理器和 adb；
4. 对常见 ADB 端口逐个 `adb connect`，连上就算发现；
5. 需要拉起模拟器时，用认到的管理器 exe 启动，然后等设备上线。

所有外部命令都带超时、隐藏窗口、容错解码，失败只会降级不会抛异常。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from .log import LOG

TAG = "Adb"

CREATE_NO_WINDOW = 0x08000000
_IS_WIN = os.name == "nt"


@dataclass(frozen=True)
class Emulator:
    """一个模拟器品牌的探测规则。"""

    key: str
    label: str
    # adb 可执行文件相对安装目录的候选路径
    adb_candidates: tuple[str, ...]
    # 管理器的相对路径候选（用于拉起模拟器）
    manager_candidates: tuple[str, ...] = ()
    # 默认 ADB 端口（本机 loopback）
    ports: tuple[int, ...] = ()
    # 注册表 DisplayName 关键字
    registry_hints: tuple[str, ...] = ()
    # 独立的 manager 命令行参数
    launch_args: tuple[str, ...] = ("launch",)


EMULATORS: tuple[Emulator, ...] = (
    Emulator(
        key="mumu",
        label="MuMu 模拟器（网易）",
        adb_candidates=(
            r"shell\adb.exe",
            r"nx_main\adb.exe",
            r"emulator\nemu\vmonitor\bin\adb_server.exe",
            r"adb.exe",
        ),
        manager_candidates=(r"nx_main\MuMuManager.exe", r"shell\MuMuManager.exe"),
        ports=(16384, 16416, 7555, 5555),
        registry_hints=("MuMu",),
        launch_args=("control", "-v", "0", "launch"),
    ),
    Emulator(
        key="ldplayer",
        label="雷电模拟器（LDPlayer）",
        adb_candidates=(r"adb.exe", r"shell\adb.exe"),
        manager_candidates=(r"dnplayer.exe", r"LDPlayer.exe"),
        ports=(5555, 5557, 5559, 5561),
        registry_hints=("LDPlayer", "雷电"),
        launch_args=(),
    ),
    Emulator(
        key="nox",
        label="夜神模拟器（Nox）",
        adb_candidates=(r"bin\nox_adb.exe", r"nox_adb.exe", r"bin\adb.exe"),
        manager_candidates=(r"bin\Nox.exe", r"Nox.exe"),
        ports=(62001, 62025, 62026, 62027),
        registry_hints=("Nox", "夜神"),
        launch_args=(),
    ),
    Emulator(
        key="bluestacks",
        label="BlueStacks 蓝叠",
        adb_candidates=(r"HD-Adb.exe", r"adb.exe"),
        manager_candidates=(r"HD-Player.exe", r"BlueStacks.exe"),
        ports=(5555, 5556, 5557, 5585),
        registry_hints=("BlueStacks",),
        launch_args=(),
    ),
    Emulator(
        key="memu",
        label="MEmu 逍遥模拟器",
        adb_candidates=(r"adb.exe", r"MEmuConsole\adb.exe"),
        manager_candidates=(r"MEmu.exe", r"MEmuConsole\Microvirt.exe"),
        ports=(21503, 21513),
        registry_hints=("MEmu", "Microvirt", "逍遥"),
        launch_args=(),
    ),
    Emulator(
        key="android",
        label="真机 / 其他 ADB 设备",
        adb_candidates=(),
        ports=(5555,),
        registry_hints=(),
    ),
)

# 常见安装根目录（盘符不写死，先枚举存在的盘）
_DRIVE_ROOTS = [Path(f"{d}:\\") for d in "CDEFGH"]
_SKIP_DIRS = {"windows", "windows.old", "$recycle.bin", "system volume information",
              "programdata", "users", "perflogs", "recovery", "boot"}


@dataclass
class Device:
    serial: str
    state: str = "device"
    model: str = ""
    emulator: str = ""

    def __str__(self) -> str:  # pragma: no cover - 展示用
        bits = [self.serial]
        if self.model:
            bits.append(self.model)
        if self.emulator:
            bits.append(self.emulator)
        return " · ".join(bits)


@dataclass
class AdbEnv:
    """一次探测的结果。"""

    adb: Optional[Path] = None
    devices: list[Device] = field(default_factory=list)
    emulators: dict[str, dict[str, Optional[Path]]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.adb is not None


def run(args: Iterable[str], timeout: float = 15.0) -> tuple[int, str]:
    """执行外部命令：隐藏窗口、带超时、容错解码。"""
    cmd = [str(a) for a in args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW if _IS_WIN else 0,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.dbg(TAG, f"命令失败 {cmd[0]}: {exc!r}")
        return -1, ""
    out = (proc.stdout or b"").decode("utf-8", "ignore")
    err = (proc.stderr or b"").decode("utf-8", "ignore")
    return proc.returncode, (out + err).strip()


# ---------------------------------------------------------------- 找 adb
def _from_env() -> list[Path]:
    out: list[Path] = []
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_SDK_HOME"):
        root = os.environ.get(var)
        if not root:
            continue
        out.append(Path(root) / "platform-tools" / ("adb.exe" if _IS_WIN else "adb"))
    found = shutil.which("adb") or shutil.which("adb.exe")
    if found:
        out.append(Path(found))
    return out


def _registry_installs() -> list[tuple[str, Path]]:
    """从卸载表里读「显示名 / 安装目录」，认出模拟器安装位置。"""
    if not _IS_WIN:
        return []
    try:
        import winreg
    except ImportError:  # pragma: no cover - 非 Windows
        return []
    out: list[tuple[str, Path]] = []
    keys = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    )
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for sub in keys:
            try:
                with winreg.OpenKey(root, sub) as handle:
                    count = winreg.QueryInfoKey(handle)[0]
                    for i in range(count):
                        try:
                            name = winreg.EnumKey(handle, i)
                            with winreg.OpenKey(handle, name) as item:
                                display = _reg_str(item, "DisplayName")
                                location = _reg_str(item, "InstallLocation") or _reg_str(item, "DisplayIcon")
                        except OSError:
                            continue
                        if not display or not location:
                            continue
                        path = Path(location.split(",")[0].strip('"'))
                        if path.suffix.lower() in (".exe", ".ico"):
                            path = path.parent
                        for emu in EMULATORS:
                            if any(h.lower() in display.lower() for h in emu.registry_hints):
                                out.append((display, path))
            except OSError:
                continue
    return out


def _reg_str(key, name: str) -> str:
    import winreg

    try:
        value, _ = winreg.QueryValueEx(key, name)
        return str(value or "")
    except OSError:
        return ""


def _scan_dirs() -> list[Path]:
    """在常见盘里浅扫一层目录名，找模拟器安装目录（不递归整个磁盘）。"""
    hits: list[Path] = []
    keywords = ("mumu", "ldplayer", "leidian", "nox", "bluestacks", "memu", "microvirt", "xiaoyao")
    bases: list[Path] = []
    for drive in _DRIVE_ROOTS:
        if not drive.exists():
            continue
        bases.append(drive)
        for sub in ("Program Files", "Program Files (x86)", "ProgramData"):
            p = drive / sub
            if p.exists():
                bases.append(p)
    for base in bases:
        try:
            children = list(base.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir():
                continue
            low = child.name.lower()
            if low in _SKIP_DIRS:
                continue
            if any(k in low for k in keywords):
                hits.append(child)
    return hits


def _candidate_dirs() -> list[Path]:
    dirs: list[Path] = []
    for _display, path in _registry_installs():
        dirs.append(path)
    dirs.extend(_scan_dirs())
    # 常见固定位置（存在才用）
    for drive in _DRIVE_ROOTS:
        for rel in (
            r"MuMuPlayer\nx_main",
            r"MuMuPlayer-12.0\shell",
            r"Program Files\Netease\MuMuPlayer-12.0\shell",
            r"Program Files\Netease\MuMuPlayer\shell",
            r"LDPlayer\LDPlayer9",
            r"LDPlayer\LDPlayer64",
            r"Program Files\Nox\bin",
            r"Program Files (x86)\Nox\bin",
            r"Program Files\BlueStacks_nxt",
            r"Program Files\BlueStacks",
            r"Program Files\Microvirt\MEmu",
        ):
            dirs.append(drive / rel)
    # 去重且只留存在的
    seen, out = set(), []
    for d in dirs:
        key = str(d).lower()
        if key in seen:
            continue
        seen.add(key)
        if d.is_dir():
            out.append(d)
    return out


def discover(adbd: Optional[str] = None, *, bound: bool = False) -> AdbEnv:
    """探测可用 adb 与所有模拟器安装。"""
    env = AdbEnv()
    explicit = (adbd or "").strip()
    if explicit:
        p = Path(explicit)
        if p.is_file():
            env.adb = p
            LOG.inf(TAG, f"使用配置指定的 ADB：{p}")
        elif bound:
            return env
    if env.adb is None:
        for p in _from_env():
            if p.is_file():
                env.adb = p
                LOG.inf(TAG, f"从环境变量 / PATH 找到 ADB：{p}")
                break
    had_adb = env.adb is not None
    for d in _candidate_dirs():
        for emu in EMULATORS:
            for rel in emu.adb_candidates:
                p = d / rel
                if p.is_file():
                    env.emulators.setdefault(emu.key, {"dir": d, "adb": None, "manager": None})
                    env.emulators[emu.key]["dir"] = d
                    env.emulators[emu.key]["adb"] = p
                    if env.adb is None:
                        env.adb = p
    if not had_adb and env.adb is not None:
        LOG.inf(TAG, f"从模拟器安装目录找到 ADB：{env.adb}")
    # 管理器
    for key, info in env.emulators.items():
        emu = next((e for e in EMULATORS if e.key == key), None)
        if emu is None or info.get("dir") is None:
            continue
        for rel in emu.manager_candidates:
            p = Path(info["dir"]) / rel
            if p.is_file():
                info["manager"] = p
                break
    if env.adb is None:
        LOG.wrn(TAG, "没有找到可用的 adb，请在设置里手动指定 adb 路径")
    if env.adb is not None:
        # 显式传入的 MuMu adb 通常就和管理器在同目录。
        mumu_manager = env.adb.parent / "MuMuManager.exe"
        if mumu_manager.is_file():
            env.emulators["mumu"] = {"dir": env.adb.parent, "adb": env.adb, "manager": mumu_manager}
        # 顺带把在线设备填进来（guard / Resume 都需要知道 serial）
        env.devices = list_devices(env.adb, autoconnect=False)
        if env.devices:
            LOG.inf(TAG, "在线设备：" + ", ".join(d.serial for d in env.devices))
    return env


# ---------------------------------------------------------------- 设备
def list_devices(adb: Optional[Path], autoconnect: bool = True,
                 ports: Optional[Iterable[int]] = None) -> list[Device]:
    if adb is None:
        return []
    code, out = run([adb, "devices", "-l"], timeout=20)
    devices = _parse_devices(out)
    if not devices and autoconnect:
        for port in (ports or _default_ports()):
            code, text = run([adb, "connect", f"127.0.0.1:{port}"], timeout=8)
            if "connected" in text.lower():
                LOG.inf(TAG, f"ADB 连接成功：127.0.0.1:{port}")
        code, out = run([adb, "devices", "-l"], timeout=20)
        devices = _parse_devices(out)
    return devices


def _default_ports() -> list[int]:
    ports: list[int] = []
    for emu in EMULATORS:
        for p in emu.ports:
            if p not in ports:
                ports.append(p)
    return ports


def _parse_devices(text: str) -> list[Device]:
    out: list[Device] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.lower().startswith("list of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = ""
        for token in parts[2:]:
            if token.startswith("model:"):
                model = token.split(":", 1)[1].replace("_", " ")
        emu = _guess_emulator(serial, model)
        out.append(Device(serial=serial, state=state, model=model, emulator=emu))
    return out


def _guess_emulator(serial: str, model: str) -> str:
    text = f"{serial} {model}".lower()
    if serial.startswith("emulator-"):
        return "Android 模拟器"
    port = serial.rsplit(":", 1)[-1] if ":" in serial else ""
    table = {
        "16384": "MuMu", "16416": "MuMu", "7555": "MuMu",
        "5555": "雷电 / BlueStacks", "5557": "雷电 / BlueStacks",
        "62001": "夜神", "62025": "夜神",
        "21503": "MEmu",
    }
    if port in table:
        return table[port]
    for hint, label in (("mumu", "MuMu"), ("nemu", "MuMu"), ("nox", "夜神"),
                        ("bluestacks", "BlueStacks"), ("memu", "MEmu"),
                        ("leidian", "雷电"), ("ldplayer", "雷电")):
        if hint in text:
            return label
    return ""


def connect(adb: Optional[Path], serial: str) -> bool:
    if adb is None or not serial:
        return False
    if serial.startswith("emulator-") or ":" not in serial:
        return True
    code, text = run([adb, "connect", serial], timeout=10)
    return code == 0 and text.lower().startswith(("connected to ", "already connected to "))


def controller_binding(controller) -> tuple[str, str]:
    """Return the ADB executable and exact serial reported by Maa."""
    try:
        info = controller.info or {}
    except (AttributeError, RuntimeError, NotImplementedError):
        return "", ""
    return str(info.get("adb_path") or ""), str(info.get("adb_serial") or "")


def device_online(adb: str, serial: str) -> bool:
    if not adb or not serial:
        return False
    code, out = run([adb, "-s", serial, "get-state"], timeout=8)
    return code == 0 and out.strip() == "device"


def start_emulator(env: AdbEnv, key: str = "", serial: str = "") -> bool:
    """发起模拟器启动。MuMu 根据原 ADB 地址选回同一个实例。"""
    if not env.emulators:
        LOG.wrn(TAG, "没有识别到任何模拟器安装，无法自动拉起")
        return False
    if serial:
        port = serial.removeprefix("127.0.0.1:")
        if (key not in ("", "mumu") or port == serial or not port.isdecimal()
                or int(port) < 16384 or (int(port) - 16384) % 32):
            LOG.wrn(TAG, "无法从绑定地址确定模拟器实例，请手动启动目标实例")
            return False
        key = "mumu"
    if not key:
        key = next((k for k, v in env.emulators.items() if v.get("manager")), "")
    chosen = env.emulators.get(key)
    if chosen is None or not chosen.get("manager"):
        LOG.wrn(TAG, "识别到模拟器目录，但没找到管理器 exe，请手动启动模拟器")
        return False
    if serial and env.adb != chosen.get("adb"):
        LOG.wrn(TAG, "绑定的 ADB 无法验证模拟器管理器，请手动启动目标实例")
        return False
    manager = str(chosen["manager"])
    emu = next((e for e in EMULATORS if e.key == key), None) or EMULATORS[0]
    args = [manager, *emu.launch_args] if emu.launch_args else [manager]
    if key == "mumu" and serial.startswith("127.0.0.1:"):
        port = serial.rsplit(":", 1)[-1]
        if port.isdecimal() and int(port) >= 16384 and (int(port) - 16384) % 32 == 0:
            args = [manager, "control", "-v", str((int(port) - 16384) // 32), "launch"]
    LOG.inf(TAG, f"拉起模拟器：{' '.join(args)}")
    try:
        subprocess.Popen(
            args,
            creationflags=CREATE_NO_WINDOW if _IS_WIN else 0,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        LOG.err(TAG, f"拉起模拟器失败：{exc!r}")
        return False
    return True


def describe(env: AdbEnv) -> str:
    """给前端日志用的一行摘要。"""
    if not env.ok:
        return "未找到 adb"
    if not env.devices:
        return f"adb={env.adb}，但没有在线设备"
    parts = [f"{d.serial}({d.emulator or '设备'}:{d.state})" for d in env.devices]
    return f"adb={env.adb}；设备 {', '.join(parts)}"
