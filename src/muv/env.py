"""路径 / 常量 / 本地配置。

这一层把「本机环境」全部收敛成可配置项：
* 默认不再写死 `D:\\MuMuPlayer\\nx_main\\adb.exe`，ADB 由 :mod:`muv.adb` 自动探测；
* 游戏包名、活动、模拟器型号都可以在 `config/settings.json` 覆盖；
* 所有路径相对项目根，拷到别的机器上直接能跑。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


def configure_stdio_utf8() -> None:
    """统一入口输出编码，避免嵌入式 Python 在管道和重定向时回退到系统代码页。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


# ---------------------------------------------------------------- 路径
def _project_root() -> Path:
    """源码运行 → 仓库根；PyInstaller 打包 → 解包目录。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    # src/muv/env.py → 上三级
    return Path(__file__).resolve().parents[2]


ROOT = _project_root()
RESOURCE_DIR = ROOT / "resource"
PIPELINE_DIR = RESOURCE_DIR / "pipeline"
IMAGE_DIR = RESOURCE_DIR / "image"
CONFIG_DIR = ROOT / "config"
INSTANCES_DIR = CONFIG_DIR / "instances"
LOG_DIR = ROOT / "logs"
SCREEN_DIR = ROOT / "screen"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
AGENT_ENTRY = ROOT / "agent" / "main.py"

# ---------------------------------------------------------------- 游戏
DEFAULT_PACKAGE = "com.erolabs.kms.muvluvgg"
DEFAULT_ACTIVITY = f"{DEFAULT_PACKAGE}/com.kms.muvluv.UnityPlayerActivityOverride"

# 游戏界面按 1280x720 设计
SCREEN_W, SCREEN_H = 1280, 720

# 主界面底部导航（判断用词）
MAIN_TABS = ("首页", "社团", "剧情", "关卡", "学员", "道具", "招募", "商店")
CLOSE_X_POS = (1235, 42)


# 预演模式适用范围说明
SHOP_DRY_RUN_SCOPE = (
    "MAA_MUV_DRY_RUN（或 settings.dry_run）是局部预演开关，仅阻止迷宫商店的购买与基建升级点击，"
    "不会阻止启动、采掘、导航或其他任务操作；如需完整全局零操作预演，请使用 CLI 参数 --dry-run"
    "（命令行设置 MAA_MUV_GLOBAL_DRY_RUN=1 等效；在 GUI 中仅设该环境变量只拦截 Agent 写入与后台守护）。"
)


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def global_dry_run() -> bool:
    """是否处于全局预演模式（隔离 Pipeline、Agent 与后台守护的所有真实设备操作）。"""
    return env_flag("MAA_MUV_GLOBAL_DRY_RUN")


@dataclass
class Settings:
    """`config/settings.json` 的用户配置（全部可选）。"""

    adb_path: str = ""
    serial: str = ""
    emulator: str = ""
    log_level: str = "INF"
    package: str = DEFAULT_PACKAGE
    activity: str = DEFAULT_ACTIVITY
    # 局部预演开关：仅阻止迷宫商店（MazeShop）中的购买与基建升级点击，不阻止其他任务。
    # 全局零操作预演请使用 CLI --dry-run 或环境变量 MAA_MUV_GLOBAL_DRY_RUN=1。
    dry_run: bool = False
    step_shots: bool = False
    # 一键配队类型：default（不配队）/ power（火力）/ defense（防御）/ balance（平衡）
    team_type: str = "default"
    # 学园约会目标角色（可写单个或用逗号分隔最多 5 个，空 = 自动检测地图头像，粉心优先）
    date_character: str = ""
    # 任务运行中画面静止超过该秒数自动重启游戏（0 = 关闭）
    freeze_timeout: float = 60.0
    # 启动时后台检查 GitHub 源库新版本（仅提示，不强制更新）
    check_update: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path = SETTINGS_FILE) -> "Settings":
        data: dict[str, Any] = {}
        if path.is_file():
            try:
                data = json.loads(_strip_jsonc(path.read_text(encoding="utf-8-sig")))
            except Exception:
                data = {}
        if not isinstance(data, dict):
            data = {}
        known = {f for f in cls.__dataclass_fields__ if f != "extra"}
        kwargs = {k: v for k, v in data.items() if k in known}
        extra = {k: v for k, v in data.items() if k not in known}
        settings = cls(**kwargs) if kwargs else cls()
        settings.extra = extra
        if env_flag("MAA_MUV_DRY_RUN"):
            settings.dry_run = True
        if env_flag("MAA_MUV_STEP_SHOTS"):
            settings.step_shots = True
        settings.log_level = os.environ.get("MAA_MUV_LOG_LEVEL", settings.log_level) or "INF"
        return settings

    def package_name(self) -> str:
        return (self.package or DEFAULT_PACKAGE).strip()

    def activity_name(self) -> str:
        act = (self.activity or "").strip()
        return act or f"{self.package_name()}/com.kms.muvluv.UnityPlayerActivityOverride"


def _strip_jsonc(text: str) -> str:
    """去掉 // 与 /* */ 注释（settings.json 允许手写注释）。"""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def ensure_dirs() -> None:
    for path in (LOG_DIR, SCREEN_DIR, CONFIG_DIR):
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def read_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(_strip_jsonc(Path(path).read_text(encoding="utf-8-sig")))
    except Exception:
        return None


def write_json(path: Path, data: dict) -> bool:
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except OSError:
        return False
