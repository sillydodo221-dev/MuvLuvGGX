"""全局预演（Global Dry-Run）隔离控制器。

用于在不向真实设备发出任何点击、滑动、输入、启动或重启指令的前提下，
完整演练 Pipeline、Agent 自定义动作和任务调度流程。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

import numpy as np

from . import env


class DryRunBackend:
    """纯 Python 预演后端：不依赖原生句柄，负责画面提供与全部写入操作拦截记录。"""

    def __init__(
        self,
        frame_provider: Optional[Callable[[], np.ndarray]] = None,
        *,
        serial: str = "dry-run",
        adb_path: str = "dry-run-adb",
        foreground_package: str = env.DEFAULT_PACKAGE,
    ) -> None:
        self._frame_provider = frame_provider
        self._serial = serial
        self._adb_path = adb_path
        self._foreground_package = foreground_package
        self._lock = threading.Lock()
        self.blocked_actions: list[tuple] = []
        self.screencap_count = 0

    def _record(self, *entry) -> bool:
        with self._lock:
            self.blocked_actions.append(entry)
        return True

    def connect(self) -> bool:
        return True

    def request_uuid(self) -> str:
        return f"dry-run:{self._serial}"

    def get_custom_info(self) -> dict[str, str]:
        return {"adb_path": self._adb_path, "adb_serial": self._serial, "dry_run": "1"}

    @property
    def info(self) -> dict[str, str]:
        return self.get_custom_info()

    def get_features(self) -> int:
        return 0

    def screencap(self) -> np.ndarray:
        with self._lock:
            self.screencap_count += 1
        if self._frame_provider is not None:
            frame = self._frame_provider()
            if frame is not None:
                return frame
        return np.zeros((env.SCREEN_H, env.SCREEN_W, 3), dtype=np.uint8)

    def click(self, x: int, y: int) -> bool:
        return self._record("click", int(x), int(y))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        return self._record("swipe", int(x1), int(y1), int(x2), int(y2), int(duration))

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return self._record("touch_down", int(contact), int(x), int(y), int(pressure))

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        return self._record("touch_move", int(contact), int(x), int(y), int(pressure))

    def touch_up(self, contact: int) -> bool:
        return self._record("touch_up", int(contact))

    def click_key(self, keycode: int) -> bool:
        return self._record("click_key", int(keycode))

    def input_text(self, text: str) -> bool:
        return self._record("input_text", str(text))

    def key_down(self, keycode: int) -> bool:
        return self._record("key_down", int(keycode))

    def key_up(self, keycode: int) -> bool:
        return self._record("key_up", int(keycode))

    def start_app(self, intent: str) -> bool:
        return self._record("start_app", str(intent))

    def stop_app(self, intent: str) -> bool:
        return self._record("stop_app", str(intent))

    def shell(self, cmd: str, timeout: int) -> Optional[str]:
        stripped = (cmd or "").strip()
        if stripped == "echo maa-ok":
            return "maa-ok"
        if "mCurrentFocus" in stripped:
            return f"mCurrentFocus=Window{{{self._foreground_package}/Main}}"
        self._record("shell", stripped)
        return ""


def default_home_frame() -> np.ndarray:
    """生成确定性 1280x720 合成主界面帧，供 CLI `--dry-run` 预演离线 OCR 与流程。"""
    from pathlib import Path
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (env.SCREEN_W, env.SCREEN_H), (32, 38, 52))
    draw = ImageDraw.Draw(img)
    font_cache: dict[int, Any] = {}

    def _font(size: int):
        if size in font_cache:
            return font_cache[size]
        chosen = None
        for path in (
            Path("C:/Windows/Fonts/msyh.ttc"),
            Path("C:/Windows/Fonts/simhei.ttf"),
            Path("C:/Windows/Fonts/simsun.ttc"),
        ):
            if path.is_file():
                try:
                    chosen = ImageFont.truetype(str(path), size)
                    break
                except OSError:
                    continue
        if chosen is None:
            try:
                chosen = ImageFont.load_default(size=size)
            except TypeError:
                chosen = ImageFont.load_default()
        font_cache[size] = chosen
        return chosen

    items = (
        ((40, 20), "测试指挥官", 28),
        ((180, 56), "总战力 123456", 32),
        ((1180, 180), "任务", 28),
        ((1180, 240), "礼物", 28),
        ((1180, 300), "好友", 28),
        ((910, 520), "1小时25分钟", 26),
        ((80, 660), "首页  社团  剧情  关卡  学员  道具  招募  商店", 28),
    )
    for pos, text, size in items:
        draw.text(pos, text, fill=(242, 245, 250), font=_font(size))
    return np.asarray(img, dtype=np.uint8)[:, :, ::-1].copy()


def _create_controller_cls():
    from maa.controller import CustomController

    class _DryRunController(CustomController):
        """绑定到 MaaFramework 的全局预演隔离控制器。"""

        def __init__(
            self,
            frame_provider: Optional[Callable[[], np.ndarray]] = None,
            *,
            serial: str = "dry-run",
            adb_path: str = "dry-run-adb",
            foreground_package: str = env.DEFAULT_PACKAGE,
        ) -> None:
            self._backend = DryRunBackend(
                frame_provider=frame_provider,
                serial=serial,
                adb_path=adb_path,
                foreground_package=foreground_package,
            )
            super().__init__()

        @property
        def blocked_actions(self) -> list[tuple]:
            return self._backend.blocked_actions

        @property
        def screencap_count(self) -> int:
            return self._backend.screencap_count

        def connect(self) -> bool:
            return self._backend.connect()

        def request_uuid(self) -> str:
            return self._backend.request_uuid()

        def get_custom_info(self) -> dict[str, str]:
            return self._backend.get_custom_info()

        def get_features(self) -> int:
            return self._backend.get_features()

        def screencap(self) -> np.ndarray:
            return self._backend.screencap()

        def click(self, x: int, y: int) -> bool:
            return self._backend.click(x, y)

        def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
            return self._backend.swipe(x1, y1, x2, y2, duration)

        def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
            return self._backend.touch_down(contact, x, y, pressure)

        def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
            return self._backend.touch_move(contact, x, y, pressure)

        def touch_up(self, contact: int) -> bool:
            return self._backend.touch_up(contact)

        def click_key(self, keycode: int) -> bool:
            return self._backend.click_key(keycode)

        def input_text(self, text: str) -> bool:
            return self._backend.input_text(text)

        def key_down(self, keycode: int) -> bool:
            return self._backend.key_down(keycode)

        def key_up(self, keycode: int) -> bool:
            return self._backend.key_up(keycode)

        def start_app(self, intent: str) -> bool:
            return self._backend.start_app(intent)

        def stop_app(self, intent: str) -> bool:
            return self._backend.stop_app(intent)

        def shell(self, cmd: str, timeout: int) -> Optional[str]:
            return self._backend.shell(cmd, timeout)

    return _DryRunController


def cli_dry_run_override(
    key: str,
    entry: str,
    base: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """为 CLI `--dry-run` 静态首页帧预演构建有界覆盖，避免多页面任务陷入静态帧超时循环。"""
    merged: dict[str, Any] = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (base or {}).items()}
    if key == "launch":
        for node in ("Launch_Kill", "Launch_Start", "Launch_Boot"):
            merged[node] = {**merged.get(node, {}), "post_delay": 0}
        return merged
    if key == "recover":
        return base
    merged[entry] = {
        "recognition": "DirectHit",
        "action": "Click",
        "target": [640, 360],
        "post_delay": 0,
        "timeout": 5000,
        "next": ["Flag_MainPage"],
        "on_error": [],
    }
    merged["Flag_MainPage"] = {"post_delay": 0, "next": [], "on_error": []}
    return merged


def DryRunController(
    frame_provider: Optional[Callable[[], np.ndarray]] = None,
    *,
    serial: str = "dry-run",
    adb_path: str = "dry-run-adb",
    foreground_package: str = env.DEFAULT_PACKAGE,
):
    """构造原生 CustomController 实例（需在 MaaFramework 宿主进程中调用）。"""
    cls = _create_controller_cls()
    return cls(
        frame_provider=frame_provider,
        serial=serial,
        adb_path=adb_path,
        foreground_package=foreground_package,
    )
