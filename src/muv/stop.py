"""停止信号 / 前端退出看门狗。

停止必须从正在执行的动作中主动检查。只等任务结束事件，会让恢复循环继续
运行，框架在此期间拒绝下一轮任务，界面便显示整队任务瞬间失败。

现在的约定：
* 自定义动作线程在检查哨里查询 tasker.stopping，并同步到本地停止标志；
  后台线程只读本地标志，不跨线程访问 Maa 句柄；
* MaaTaskerPostStop 是排队执行的内部任务，它的事件要等当前动作返回才到达，
  不能靠这个事件中断正在执行的恢复循环；
* 任何耗时循环里调 :func:`check_stop`，命中就抛 :class:`StopRequested`，
  一路冒泡到动作入口，动作返回 False，框架就能真正停下来；
* 前端进程整个消失时，看门狗直接 `os._exit(0)`，不留孤儿脚本继续点游戏。
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from typing import Optional

from .log import LOG

TAG = "Stop"
_IS_WIN = os.name == "nt"


class StopRequested(Exception):
    """用户在前端点过「停止」，或前端进程已经退出。"""


_STATE = {
    "flag": False,
    "task_id": None,
}
_LOCK = threading.RLock()
_LOCAL = threading.local()


def bind_context(context=None) -> None:
    """只绑定当前动作线程；None 用于回调结束时解除绑定。"""
    _LOCAL.ctx = context


def context() -> Optional[object]:
    return getattr(_LOCAL, "ctx", None)


def reset_stop() -> None:
    """新任务开始时清掉上一轮的停止态。"""
    with _LOCK:
        _STATE["flag"] = False


def begin_task(task_id: int) -> None:
    """只在不同任务开始时清除停止态，不能由同一任务的下一个动作清除。"""
    with _LOCK:
        if _STATE["task_id"] != task_id:
            _STATE["task_id"] = task_id
            _STATE["flag"] = False


def request_stop(reason: str = "") -> None:
    """置位停止标志（前端停止 / 任务被中断）。"""
    with _LOCK:
        already = _STATE["flag"]
        _STATE["flag"] = True
    if not already:
        LOG.wrn(TAG, f"收到停止请求{'：' + reason if reason else ''}")


def stop_requested() -> bool:
    with _LOCK:
        return bool(_STATE["flag"])


def check_stop() -> None:
    """动作线程检查框架停止态；后台线程只检查本地标志。"""
    if stop_requested():
        raise StopRequested()
    ctx = context()
    if ctx is not None and ctx.tasker.stopping:
        request_stop("前端已停止任务")
        raise StopRequested()


def sleep(seconds: float, step: float = 0.2) -> None:
    """带停止检查的 sleep（长等待不要用 time.sleep）。"""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        check_stop()
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(step, left))


# ---------------------------------------------------------------- 看门狗
if _IS_WIN:
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    def _process_table() -> dict[int, tuple[int, str]]:
        table: dict[int, tuple[int, str]] = {}
        try:
            k32 = ctypes.windll.kernel32
            snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            if snap in (0, -1):
                return table
            try:
                entry = _PROCESSENTRY32W()
                entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                ok = k32.Process32FirstW(snap, ctypes.byref(entry))
                while ok:
                    table[int(entry.th32ProcessID)] = (
                        int(entry.th32ParentProcessID),
                        (entry.szExeFile or "").lower(),
                    )
                    ok = k32.Process32NextW(snap, ctypes.byref(entry))
            finally:
                k32.CloseHandle(snap)
        except Exception:
            return {}
        return table

    def _pid_alive(pid: int) -> bool:
        try:
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok) and code.value == STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return True
else:  # pragma: no cover - 非 Windows 平台只保留接口
    def _process_table() -> dict[int, tuple[int, str]]:
        return {}

    def _pid_alive(pid: int) -> bool:
        return True


FRONT_NAMES = ("muvluvggx.exe", "mfaavalonia.exe", "mfaa.exe")


def front_pids() -> set[int]:
    return {pid for pid, (_ppid, name) in _process_table().items() if name in FRONT_NAMES}


def parent_pid() -> int:
    return _process_table().get(os.getpid(), (0, ""))[0]


class FrontWatch(threading.Thread):
    """前端关掉后把 agent 一起带走，防止残留脚本继续点游戏。"""

    PERIOD = 3.0

    def __init__(self) -> None:
        super().__init__(daemon=True, name="muv-front-watch")
        self.front_seen = front_pids()
        self.parent = parent_pid()
        self.enabled = _IS_WIN

    def run(self) -> None:
        if not self.enabled:
            return
        time.sleep(4.0)
        while True:
            try:
                self.tick()
            except Exception as exc:            # 看门狗自身绝不退出
                LOG.err(TAG, f"看门狗异常 {exc!r}")
            time.sleep(self.PERIOD)

    def tick(self) -> None:
        # 1) 曾经见过前端，现在一个都不在了 → 前端已退出
        if self.front_seen:
            alive = front_pids()
            if not (self.front_seen & alive):
                LOG.wrn(TAG, "前端已退出 → agent 及全部脚本立即结束")
                os._exit(0)
            self.front_seen = alive
        # 2) 父进程消失（前端用别的进程名启动 agent 时靠这条兜底）
        if self.parent and not _pid_alive(self.parent):
            LOG.wrn(TAG, "父进程已退出 → agent 及全部脚本立即结束")
            os._exit(0)
