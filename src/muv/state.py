"""全局运行态：任务忙闲、控制器/任务器句柄、后台巡视时间戳。

单独放一个模块，避免 `device → guard → device` 的循环 import。
这里的任何查询都是纯本地内存操作，**绝不**调用 Maa 的 RPC
（agent 在主任务执行期间发 RPC 会和主进程互等，历史上把 agent 直接打挂过）。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

IDLE_BUFFER = 20.0          # 自定义动作结束后再等 20 秒才算「空闲」

_LOCK = threading.RLock()

GUARD: dict[str, Any] = {
    "controller": None,
    "tasker": None,
    "busy": 0,              # 正在跑的 Agent 自定义动作数
    "sink_ok": False,       # 是否收到过 tasker 事件
    "armed": False,         # 见过游戏在前台之后才允许自动拉起
    "idle_until": 0.0,
    "paused": False,        # 用户点过停止 → 后台巡视停摆
    "maze_active": False,   # 迷宫任务是否处于进行中（供 GuardSink 判断中断，避免反向 import）
    "last_device_check": 0.0,
    "last_focus_check": 0.0,
    "last_launch": 0.0,
    "last_recover": 0.0,
    "last_game_restart": 0.0,
    "recovering": False,
}


def lock() -> threading.RLock:
    return _LOCK


def note_tasker(controller: Optional[Any] = None, tasker: Optional[Any] = None) -> None:
    with _LOCK:
        if controller is not None:
            GUARD["controller"] = controller
        if tasker is not None:
            GUARD["tasker"] = tasker


def tasker() -> Optional[Any]:
    with _LOCK:
        return GUARD["tasker"]


def controller() -> Optional[Any]:
    with _LOCK:
        return GUARD["controller"]


def busy_enter() -> None:
    with _LOCK:
        GUARD["busy"] += 1


def busy_exit() -> None:
    with _LOCK:
        GUARD["busy"] = max(0, GUARD["busy"] - 1)
        if GUARD["busy"] == 0:
            GUARD["idle_until"] = time.monotonic() + IDLE_BUFFER


def is_busy() -> bool:
    """有任务在跑（含结束缓冲）。"""
    with _LOCK:
        return GUARD["busy"] > 0 or time.monotonic() < GUARD["idle_until"]


def set_paused(paused: bool) -> None:
    with _LOCK:
        GUARD["paused"] = paused


def is_paused() -> bool:
    with _LOCK:
        return bool(GUARD["paused"])


def set_maze_active(active: bool) -> None:
    with _LOCK:
        GUARD["maze_active"] = bool(active)


def is_maze_active() -> bool:
    with _LOCK:
        return bool(GUARD["maze_active"])


def get(key: str, default: Any = None) -> Any:
    with _LOCK:
        return GUARD.get(key, default)


def put(key: str, value: Any) -> None:
    with _LOCK:
        GUARD[key] = value


def reset_maze_state(state: dict) -> None:
    state.update({
        "task_id": None,
        "phase": "idle",
        "game": None,
        "maze": None,
        "loop_target": 1,
        "infinite": False,
        "done": 0,
        "fails": 0,
        "area": 0,
        "hp": 30,
        "exchange": {},
        "last_state": None,
        "same": 0,
    })
