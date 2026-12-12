"""ADB 重连、模拟器拉起和游戏进程重启。"""

import os
import time
from pathlib import Path

from . import adb as adbmod, env, state
from .stop import StopRequested, check_stop, request_stop, sleep


def bind_controller(controller) -> tuple[str, str]:
    path, serial = adbmod.controller_binding(controller)
    if not path or not serial:
        return "", ""
    binding = os.path.normcase(os.path.abspath(path)), serial
    with state.lock():
        expected = state.get("device_binding")
        if expected is None:
            state.put("device_binding", binding)
        elif binding != expected:
            state.set_paused(True)
            request_stop("控制器地址与会话绑定设备不符")
            raise StopRequested()
    return binding


def wait_only() -> bool:
    return os.environ.get("MAA_MUV_RECOVERY_MODE") == "wait" or state.get("recovery_wait", False)


def require_foreground(game) -> None:
    if not all(bind_controller(game.controller)) or not game.game_running():
        raise RuntimeError("控制器或游戏前台未确认，取消操作")


def restart_game(self, wait: float = 25) -> None:
    if env.global_dry_run():
        self.log.inf("[global-dry-run] 已拦截重启游戏操作")
        return
    if wait_only() or not all(bind_controller(self.controller)):
        return
    package = self.settings.package_name()
    activity = self.settings.activity_name()
    self.log.inf("重启游戏进程")
    state.put("last_game_restart", time.monotonic())
    self.shell(f"am force-stop {package}")
    sleep(2)
    self.shell(f"am start -n {activity}")
    sleep(wait)

def ensure_device(self, timeout: float = 90) -> bool:
    """只重连本次会话绑定的设备。"""
    if env.global_dry_run():
        return True
    path, serial = bind_controller(self.controller)
    if not path or not serial:
        return False
    if self.device_alive():
        return True
    self.log.wrn("ADB 设备不在线，尝试重连原设备")
    deadline = time.monotonic() + timeout
    next_launch = time.monotonic() + 8
    while time.monotonic() < deadline:
        check_stop()
        adbmod.connect(Path(path), serial)
        check_stop()
        if adbmod.device_online(path, serial):
            try:
                self.controller.post_connection().wait()
            except (RuntimeError, NotImplementedError):
                self.log.wrn("ADB 已上线，控制器尚未恢复")
        if bind_controller(self.controller) == (path, serial) and self.device_alive():
            self.log.inf("原 ADB 控制器已恢复")
            return True
        if not wait_only() and time.monotonic() >= next_launch:
            next_launch = float("inf")
            if not adbmod.device_online(path, serial):
                probe = adbmod.discover(path, bound=True)
                check_stop()
                adbmod.start_emulator(probe, key=self.settings.emulator, serial=serial)
        sleep(2)
    self.log.wrn("等待模拟器上线超时")
    return False
