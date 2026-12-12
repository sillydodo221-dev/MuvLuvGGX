"""后台守护：断网 / 卡死 / 闪退 自动恢复（前端不显示这个任务）。

* 每 6 秒巡视一次，只在**没有任务在跑**时动作；
* 任务在跑 → 只做「本地 adb 存活 + 游戏是否在前台」检查，不截图、不抢控制器；
* 空闲 → 必要时用 adb 把游戏拉回前台、设备掉线则拉起模拟器。

⚠️ 历史坑：不要在巡视线程里调 `tasker.post_task("Guard_Watch")`。
纯 pipeline 任务运行期间本地 busy 计数可能是 0，会误判成「空闲」，
跨线程的 agent→主进程 RPC 实测直接 `OSError: access violation`，把 agent 打挂。
画面级巡视仍然保留为 `GuardWatch` 动作，由流水线里的节点显式调用。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from maa.context import Context
from maa.custom_action import CustomAction
from maa.event_sink import NotificationType
from maa.tasker import TaskerEventSink

from .. import adb as adbmod
from .. import env, state, stop
from ..device import Device
from ..device_recovery import wait_only
from ..health import is_network_or_internal_error
from ..log import LOG
from . import busy_action

TAG = "Guard"


class GuardSink(TaskerEventSink):
    """把握 tasker 句柄 + 任务忙闲状态，供守护线程参考。"""

    def on_tasker_task(self, tasker, noti_type, detail) -> None:  # noqa: ANN001
        state.note_tasker(tasker=tasker)
        state.put("sink_ok", True)
        # 框架把停止操作也作为任务派发。它不是新一轮工作，不能清除停止态
        # 或重新启动巡视，否则点停止后仍会把游戏不断拉回前台。
        if getattr(detail, "entry", "") == "MaaTaskerPostStop":
            stop.request_stop("前端停止任务")
            state.set_paused(True)
            state.put("stopped_by_user", True)
            return
        with state.lock():
            if noti_type == NotificationType.Starting:
                if state.GUARD["busy"] == 0:
                    if state.GUARD.get("stopped_by_user"):
                        state.GUARD["stopped_by_user"] = False
                        state.GUARD["recovery_failed"] = False
                        state.GUARD["identity_pending"] = None
                        state.GUARD["device_binding"] = None
                        state.GUARD["last_task_end"] = None
                    elif ((last_end := state.GUARD.get("last_task_end")) is not None
                          and (time.monotonic() - last_end) >= 15.0):
                        state.GUARD["recovery_failed"] = False
                        state.GUARD["last_task_end"] = None
                state.GUARD["busy"] += 1
                state.GUARD["armed"] = True
                state.set_paused(False)
                stop.begin_task(detail.task_id)
            elif noti_type in (NotificationType.Succeeded, NotificationType.Failed):
                state.GUARD["busy"] = max(0, state.GUARD["busy"] - 1)
                if state.GUARD["busy"] == 0:
                    state.GUARD["last_task_end"] = time.monotonic()
                if noti_type == NotificationType.Failed:
                    # 迷宫任务没跑完就 Failed（= 被前端停止）→ 后台巡视一起停摆
                    if state.is_maze_active():
                        stop.request_stop("迷宫任务被中断")
                        state.set_paused(True)
                        LOG.wrn(TAG, "迷宫任务被中断 → 后台巡视停摆，等下一次任务开始再恢复")
        if noti_type in (NotificationType.Starting, NotificationType.Failed):
            LOG.inf(TAG, f"任务 {noti_type.name}: {getattr(detail, 'entry', '?')}"
                         f"（在跑 {state.get('busy')}）")


@busy_action("GuardWatch")
class GuardWatch(CustomAction):
    """画面级巡查（由流水线节点触发，前端看不到这个任务）。

    只在确认是故障时动手；认不出的页面一律不碰，避免打断挂机中的战斗 / 剧情。
    """

    blank = 0

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        log = LOG.tagged(TAG)
        game = Device(context)
        package = game.settings.package_name()

        # 1) 游戏不在前台（闪退 / 被切走）
        focus = game.foreground()
        if package not in (focus or ""):
            if wait_only():
                return False
            shown = focus.strip()[:60] or "未知窗口"
            log.wrn(f"游戏不在前台（{shown}）→ am start 拉起")
            game.shell(f"am start -n {game.settings.activity_name()}")
            return True

        # 2) 白屏 / 加载死屏
        image = game.shot()
        if Device.is_blank(image):
            self.blank += 1
            log.wrn(f"白屏 / 加载死屏（{self.blank}/4）")
            if self.blank >= 4:
                self.blank = 0
                log.wrn("白屏超过 20 秒 → 重启游戏")
                game.restart_game()
            return True
        self.blank = 0

        texts = game.ocr(image, dismiss_popups=True)

        # 3) 断线 / 连接超时 / 游戏内部错误弹窗 → 直接重启游戏
        if is_network_or_internal_error(texts):
            log.wrn("检测到断线 / 连接超时 / 错误弹窗 → 直接重启游戏")
            game.restart_game()
            return True

        if game.on_main_page(texts):
            return True

        if game.on_title(texts, image):
            log.inf("标题界面 → 自动进入游戏")
            game.title_enter(texts)
            return True

        if game.has(texts, "注意事项", "年满18"):
            log.inf("启动注意事项页 → 继续")
            game.tap(640, 400, 3.0)
            return True

        if game.has(
            texts, "每月登录奖励", "累计登录", "PICKUP", "精选登录奖励",
            "DAILY LOGIN", "LOGIN BONUS", "每日签到", "签到奖励", "登录奖励", "活动登录奖励",
        ):
            log.inf("登录奖励 / 签到弹窗 → 关闭")
            game.tap(1235, 45, 1.5)
            return True

        return True


class Supervisor(threading.Thread):
    """常驻巡视线程：**任务运行中也在守护**。

    · 空闲：每 20 秒本地 adb 检查设备存活 + 游戏是否在前台，不在就拉起；
    · 任务运行中（busy）：每 8 秒做同样的**纯本地 adb** 检查（不截图、不点击、
      不碰 Maa 控制器，所以不会和 pipeline 抢资源），一旦发现闪退 / 被切走 /
      模拟器掉线，立刻 `am start` 或拉起模拟器 —— 任务那边的节点识别失败后
      会顺着 `on_error → Resume_*` 接上，重启完自动从任务入口继续；
    · 用户点过「停止」→ 巡视停摆，等下一次任务开始再恢复。
    """

    PERIOD = 4.0
    BUSY_PERIOD = 8.0
    DEVICE_GAP = 20.0
    BUSY_DEVICE_GAP = 10.0
    RECOVER_COOLDOWN = 120.0
    FREEZE_CHECK_GAP = 10.0
    FREEZE_TIMEOUT = 60.0
    FREEZE_COOLDOWN = 90.0
    FREEZE_DIFF_THRESHOLD = 2.0

    def __init__(self) -> None:
        super().__init__(daemon=True, name="muv-guard")
        self.ready_logged = False
        self.settings = env.Settings.load()
        self._adb = None
        self._serial = ""
        self._last_busy_check = 0.0
        self._lost_streak = 0
        self._last_freeze_check = 0.0
        self._last_frame = None
        self._freeze_since: float | None = None
        self._last_freeze_restart = 0.0

    # ---------- 本地 adb（不经过 Maa 控制器） ----------
    def _local(self, *args: str, timeout: float = 15.0) -> tuple[str, bool]:
        """执行本地 adb 命令，返回 (输出, 是否可信)。

        必须带 `-s <serial>`：MuMu 启动后可能同时存在 `127.0.0.1:16384` 与
        `emulator-5554`，不带 `-s` 会得到
        `adb.exe: more than one device/emulator`，那种输出**不能**当作
        「游戏不在前台」，否则会一直瞎 am start。
        """
        if env.global_dry_run():
            return "", False
        self._adb, self._serial = state.get("device_binding") or ("", "")
        if not self._adb or not self._serial:
            return "", False
        cmd = [self._adb, "-s", self._serial, *args]
        code, out = adbmod.run(cmd, timeout=timeout)
        low = out.lower()
        trust = code == 0 and "more than one device" not in low and "error:" not in low \
            and "device offline" not in low and "not found" not in low
        return out, trust

    def _game_foreground(self) -> tuple[bool | None, str]:
        """游戏是否在前台。

        返回 (True/False/None, 原始输出)：None = adb 查询不可信（掉线 / 多设备歧义），
        此时**不做任何判断**，交给设备存活检查处理。
        """
        out, trust = self._local("shell", "dumpsys window | grep mCurrentFocus", timeout=12)
        if not trust or "mCurrentFocus" not in out:
            return None, out
        return self.settings.package_name() in out, out

    def _relaunch(self, focus: str) -> None:
        if env.global_dry_run() or state.is_paused() or stop.stop_requested() or wait_only():
            return
        now = time.time()
        if now - state.get("last_launch", 0.0) < 20:
            return
        state.put("last_launch", now)
        shown = (focus or "").strip()[:60] or "未知窗口"
        LOG.wrn(TAG, f"游戏不在前台（{shown}）→ am start 拉起")
        self._local("shell", "am", "start", "-n", self.settings.activity_name(), timeout=30)

    def _reset_freeze(self) -> None:
        self._last_frame = None
        self._freeze_since = None

    def _capture_fingerprint(self):
        """用纯本地 adb exec-out 截一帧并取中心区域灰度缩略图（忽略角落转圈）。"""
        import io
        import subprocess
        import numpy as np
        from PIL import Image

        if not self._adb or not self._serial:
            return None
        cmd = [str(self._adb)]
        if self._serial:
            cmd += ["-s", self._serial]
        cmd += ["exec-out", "screencap", "-p"]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                timeout=8,
                creationflags=0x08000000 if hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
            )
            if res.returncode != 0 or not res.stdout:
                return None
            img = Image.open(io.BytesIO(res.stdout)).convert("L")
            w, h = img.size
            # 取中心区域（避开顶栏状态条与右下角加载小转圈）
            crop = img.crop((int(w * 0.06), int(h * 0.08), int(w * 0.90), int(h * 0.88)))
            small = crop.resize((64, 36))
            return np.asarray(small, dtype=np.float32)
        except Exception:
            return None

    def _freeze_timeout(self) -> float:
        try:
            val = float(getattr(env.Settings.load(), "freeze_timeout", self.FREEZE_TIMEOUT))
            return val
        except Exception:
            return self.FREEZE_TIMEOUT

    def _restart_frozen_game(self, timeout: float = FREEZE_TIMEOUT) -> None:
        if env.global_dry_run() or state.is_paused() or stop.stop_requested() or wait_only():
            return
        now = time.monotonic()
        self._last_freeze_restart = now
        state.put("last_game_restart", now)
        self._reset_freeze()
        pkg = self.settings.package_name()
        act = self.settings.activity_name()
        LOG.wrn(TAG, f"任务运行中画面静止超过 {int(timeout)} 秒 → 直接重启游戏")
        self._local("shell", "am", "force-stop", pkg, timeout=15)
        time.sleep(2.0)
        if state.is_paused() or stop.stop_requested() or wait_only():
            return
        self._local("shell", "am", "start", "-n", act, timeout=30)

    def _check_screen_freeze(self) -> None:
        """任务运行中定时比对画面变化，连续静止满设定时长（默认 60 秒）直接重启游戏。"""
        if state.get("recovering"):
            self._reset_freeze()
            return
        timeout = self._freeze_timeout()
        if timeout <= 0:
            self._reset_freeze()
            return
        now = time.monotonic()
        if now - self._last_freeze_check < self.FREEZE_CHECK_GAP:
            return
        self._last_freeze_check = now
        # 商店连续兑换 / 基建连点等页面背景几乎不变，但业务层在持续推进，不能误杀重启
        last_progress = float(state.get("last_progress", 0.0) or 0.0)
        if last_progress and 0 <= now - last_progress < timeout:
            self._reset_freeze()
            return
        last_any = max(self._last_freeze_restart, float(state.get("last_game_restart", 0.0) or 0.0))
        if now - last_any < self.FREEZE_COOLDOWN:
            self._reset_freeze()
            return
        fp = self._capture_fingerprint()
        if fp is None:
            return
        if self._last_frame is None:
            self._last_frame = fp
            self._freeze_since = now
            return
        diff = float(abs(fp - self._last_frame).mean())
        if diff >= self.FREEZE_DIFF_THRESHOLD:
            self._last_frame = fp
            self._freeze_since = now
            return
        if self._freeze_since is None:
            self._freeze_since = now
            return
        elapsed = now - self._freeze_since
        if elapsed >= timeout:
            self._restart_frozen_game(timeout)
        elif elapsed >= timeout / 2:
            LOG.dbg(TAG, f"任务运行中画面已静止 {elapsed:.0f}s / {int(timeout)}s（diff={diff:.2f}）")

    def _guard_busy_task(self) -> None:
        """任务运行中的守护：只走本地 adb，发现闪退 / 掉线 / 画面静止 60 秒立刻拉起或重启。"""
        if state.get("recovering"):
            self._reset_freeze()
            return
        now = time.time()
        if now - self._last_busy_check < self.BUSY_PERIOD:
            return
        self._last_busy_check = now

        alive, focus = self._game_foreground()
        if alive is None:                                # adb 查询不可信
            self._reset_freeze()
            self._lost_streak += 1
            detail = (focus or "").strip().replace("\n", " ")[:80]
            if self._lost_streak == 1:
                LOG.wrn(TAG, f"任务运行中 ADB 查询失败（{detail}）→ 准备重连")
            else:
                LOG.dbg(TAG, f"任务运行中 ADB 查询失败（{self._lost_streak}/3）：{detail}")
            if self._lost_streak >= 3:
                self._lost_streak = 0
                self._ensure_device()
            return
        self._lost_streak = 0
        if not alive:
            self._reset_freeze()
            LOG.wrn(TAG, f"任务运行中检测到游戏不在前台（{focus.strip()[:50]}）→ 立即拉起")
            self._relaunch(focus)
            return
        self._check_screen_freeze()

    def _ensure_device(self) -> bool:
        if env.global_dry_run():
            return False
        self._adb, self._serial = state.get("device_binding") or ("", "")
        if not self._adb or not self._serial or state.is_paused() or stop.stop_requested():
            return False
        now = time.time()
        if now - state.get("last_recover", 0.0) < self.RECOVER_COOLDOWN:
            return False
        state.put("last_recover", now)
        # 1) 先重连现有设备（绝大多数「掉线」只是 adb 连接断了，模拟器还在跑）
        adbmod.connect(Path(self._adb), self._serial)
        if adbmod.device_online(self._adb, self._serial):
            LOG.inf(TAG, "原 ADB 设备已重新连上")
            return True
        # 2) 还不行才拉起模拟器（避免重复启动实例）
        if state.is_paused() or stop.stop_requested() or wait_only():
            return False
        LOG.wrn(TAG, "ADB 设备离线且重连无效 → 拉起模拟器")
        probe = adbmod.discover(self._adb, bound=True)
        if state.is_paused() or stop.stop_requested() or wait_only():
            return False
        adbmod.start_emulator(probe, key=self.settings.emulator, serial=self._serial)
        return False  # 发起启动不等于设备已上线，由下一次巡视确认。

    def _check_foreground(self) -> None:
        """空闲时：游戏不在前台就拉起。"""
        now = time.time()
        if now - state.get("last_focus_check", 0.0) < self.DEVICE_GAP:
            return
        state.put("last_focus_check", now)
        alive, focus = self._game_foreground()
        if alive is None or alive:
            return
        self._relaunch(focus)

    def _check_device(self) -> bool:
        now = time.time()
        if now - state.get("last_device_check", 0.0) < self.DEVICE_GAP:
            return True
        state.put("last_device_check", now)
        out, trust = self._local("shell", "echo maa-ok")
        if trust and "maa-ok" in out:
            return True
        return self._ensure_device()

    # ---------- 主循环 ----------
    def run(self) -> None:
        LOG.inf(TAG, "后台守护已常驻：任务运行中也在检测闪退 / 掉线，异常立即拉起")
        time.sleep(10)                  # 等 UI 把资源 / 控制器绑定好
        while True:
            try:
                self.tick()
            except Exception as exc:
                LOG.err(TAG, f"巡视异常 {exc!r}")
            time.sleep(self.PERIOD)

    def tick(self) -> None:
        if state.tasker() is None:
            return
        if not self.ready_logged:
            self.ready_logged = True
            LOG.inf(TAG, "巡视就绪：空闲 / 任务中都会做本地 adb 存活与前台检查")
        if (state.is_paused() or stop.stop_requested() or state.get("recovery_failed")
                or state.get("identity_pending") is not None):
            self._reset_freeze()
            return
        if state.is_busy():
            self._guard_busy_task()
            return
        self._reset_freeze()
        if self._check_device():
            self._check_foreground()
