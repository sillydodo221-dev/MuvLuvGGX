"""设备操作层：把 Maa 控制器包装成一组语义化动作。

所有坐标基于 1280x720；OCR 统一走 pipeline 里的 `_OCRScan`
（全屏 ROI + expected 交给调用方判断），这样可以复用 Maa 的识别管线，
不用每处都手写一遍 `run_recognition` 的参数。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable, Iterable, Optional, TypeVar

from . import device_pages, device_recovery, env, state
from .log import LOG
from .stop import check_stop, sleep, StopRequested

TAG = "Device"

OCR_ENTRY = "_OCRScan"


class CaptureError(RuntimeError):
    """没有收到可用的新截图。"""


class Box:
    """统一的矩形：兼容 Maa 返回的 Rect 对象与 [x, y, w, h] 列表。"""

    __slots__ = ("x", "y", "w", "h")

    def __init__(self, raw: Any) -> None:
        if hasattr(raw, "x"):
            self.x, self.y, self.w, self.h = int(raw.x), int(raw.y), int(raw.w), int(raw.h)
        else:
            self.x, self.y, self.w, self.h = (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))

    def center(self) -> tuple[int, int]:
        return self.x + self.w // 2, self.y + self.h // 2

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"Box({self.x},{self.y},{self.w},{self.h})"


class CapturePacer:
    """同一 Agent 的回调共用起拍时间。只限制主动取图，不复用旧帧。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._last = float("-inf")
        self._next_read = 0.0
        self._fps = 30.0

    def wait(self):
        requested = os.getenv("MUV_CAPTURE_FPS")
        if not requested:
            return
        with self._lock:
            now = time.monotonic()
            if now >= self._next_read:
                self._next_read = now + 0.2
                instance = os.getenv("MFA_INSTANCE_ID", "")
                try:
                    rate = requested
                    if re.fullmatch(r"[A-Za-z0-9_-]+", instance):
                        path = env.INSTANCES_DIR / f"{instance}.json"
                        if path.is_file():
                            cfg = json.loads(path.read_text("utf-8-sig"))
                            rate = cfg.get("UI.LiveView.RefreshRate", requested)
                    self._fps = min(120.0, max(1.0, float(rate)))
                except (OSError, ValueError, TypeError, AttributeError):
                    pass  # 设置文件写入中，暂用上次有效值
            remaining = self._last + 1.0 / self._fps - now
            if remaining > 0:
                sleep(remaining, step=0.03)
            self._last = time.monotonic()


_capture_pacer = CapturePacer()


class Device:
    """一次任务回调内的设备句柄（Maa 每次回调都会重建 Context，务必重新构造）。"""

    def __init__(self, context, settings: Optional[env.Settings] = None) -> None:
        self.context = context
        self.controller = context.tasker.controller
        self.settings = settings or env.Settings.load()
        self.log = LOG.tagged(TAG)
        state.note_tasker(self.controller, context.tasker)
        self.binding = device_recovery.bind_controller(self.controller)

    # ---------------------------------------------------------------- 画面
    def shot(self):
        check_stop()
        _capture_pacer.wait()
        job = self.controller.post_screencap().wait()
        check_stop()
        if not job.succeeded:
            raise CaptureError("截图失败，不能使用上一帧继续恢复")
        return job.get()

    def dismiss_popup(self, image) -> bool:
        """跨日提示 / 日常签到 / 限时礼包 / 升级提示分类关闭，避免盲点或死循环。"""
        date_chg = self.context.run_recognition("Popup_DateChange", image)
        check_stop()
        if date_chg and date_chg.hit:
            texts = self.ocr(image)
            button = next((box for text, box in texts
                           if text.strip() in ("OK", "确定", "确认", "返回标题", "关闭")), None)
            self.log.wrn("跨日 / 日期更新弹窗 → 确认")
            point = button.center() if button is not None else (640, 480)
            self.tap(*point, 2.5)
            self._checkin_attempt = 0
            return True

        checkin = self.context.run_recognition("Popup_DailyCheckIn", image)
        check_stop()
        if checkin and checkin.hit:
            attempt = int(getattr(self, "_checkin_attempt", 0) or 0)
            texts = self.ocr(image)
            if self.has(texts, "获得了以下奖励"):
                self.log.inf("日常签到奖励确认 → 点击继续")
                self.tap(640, 652, 1.0)
            else:
                button = next((box for text, box in texts
                               if text.strip() in ("关闭", "跳过", "SKIP", "确定", "确认", "OK")), None)
                if button is not None and attempt == 0:
                    self.log.inf("日常签到 / 登录奖励弹窗 → 点击按钮关闭")
                    self.tap(*button.center(), 1.2)
                else:
                    step = attempt % 4
                    if step == 0:
                        self.log.inf("日常签到 / 登录奖励弹窗 → 关闭右上角 X")
                        self.tap(*env.CLOSE_X_POS, 1.2)
                    elif step == 1:
                        self.log.inf("日常签到 / 登录奖励弹窗 → 点击下方空白处领取/继续")
                        self.tap(640, 652, 1.2)
                    elif step == 2:
                        self.log.inf("日常签到 / 登录奖励弹窗 → 尝试内层右上角 X")
                        self.tap(1190, 61, 1.2)
                    else:
                        self.log.inf("日常签到 / 登录奖励弹窗 → 系统返回键")
                        self.shell("input keyevent 4")
                        sleep(1.2)
            self._checkin_attempt = attempt + 1
            return True

        if int(getattr(self, "_checkin_attempt", 0) or 0) > 0:
            reward = self.context.run_recognition("Popup_Reward", image)
            check_stop()
            if reward and reward.hit:
                self.log.inf("签到后奖励确认弹窗 → 点击继续")
                self.tap(640, 652, 1.0)
                return True
            self._checkin_attempt = 0

        sale = self.context.run_recognition("Popup_FlashSale", image)
        check_stop()
        if sale and sale.hit:
            self.log.inf("限时抢购礼包 → 关闭右上角 X")
            self.tap(*env.CLOSE_X_POS, 1.0)
            return True
        level = self.context.run_recognition("Popup_LevelUp", image)
        check_stop()
        if level and level.hit:
            texts = self.ocr(image)
            button = next((box for text, box in texts
                           if text.strip() in ("关闭", "确定", "确认", "OK")), None)
            self.log.inf("等级提升提示 → 确认 / 点击空白处")
            point = button.center() if button is not None else (640, 650)
            self.tap(*point, 1.0)
            return True
        return False

    def clear_popups(self, image, max_rounds: int = 8):
        """连续关闭多层弹窗（兼容跨日后叠加的签到/奖励/礼包弹窗），每次关闭后返回新帧。"""
        for _ in range(max_rounds):
            if not self.dismiss_popup(image):
                break
            image = self.shot()
        return image

    def ocr(self, image=None, roi: Optional[list[int]] = None,
            entry: str = OCR_ENTRY, dismiss_popups: bool = False) -> list[tuple[str, Box]]:
        """识别给定帧，调用方可显式要求先清理遮挡。"""
        image = image if image is not None else self.shot()
        if dismiss_popups:
            image = self.clear_popups(image)
        override = {entry: {"roi": roi or [0, 0, env.SCREEN_W, env.SCREEN_H]}}
        detail = self.context.run_recognition(entry, image, override)
        check_stop()
        if not detail or not detail.hit:
            return []
        return [(r.text or "", Box(r.box)) for r in detail.all_results]

    def ocr_crop(self, image, roi: list[int], scale: int = 1,
                 threshold: float = 0.2, entry: str = OCR_ENTRY) -> list[tuple[str, Box]]:
        """裁剪指定 ROI、可选放大后做 OCR，并把坐标还原回全屏坐标系。"""
        return ocr_crop(self, image, roi, scale=scale, threshold=threshold, entry=entry)

    @staticmethod
    def has(texts: Iterable[tuple[str, Box]], *keywords: str) -> bool:
        for text, _box in texts:
            for kw in keywords:
                if kw in text:
                    return True
        return False

    @staticmethod
    def find(texts: Iterable[tuple[str, Box]], *keywords: str) -> Optional[Box]:
        for text, box in texts:
            for kw in keywords:
                if kw in text:
                    return box
        return None

    @staticmethod
    def texts(texts: Iterable[tuple[str, Box]]) -> str:
        return "|".join(t for t, _b in texts if t.strip())

    @staticmethod
    def is_blank(image) -> bool:
        """白屏 / 加载死屏：整体很亮且几乎没有对比度。"""
        try:
            return float(image.mean()) > 200 and float(image.std()) < 45
        except Exception:
            return False

    @staticmethod
    def _is_isolated_dry_run_controller(controller) -> bool:
        info = getattr(controller, "info", None)
        if isinstance(info, dict):
            if str(info.get("dry_run", "")).strip() == "1":
                return True
            if str(info.get("adb_path", "")).strip() == "dry-run-adb":
                return True
        return False

    def _block_real_write_in_dry_run(self, action_desc: str) -> bool:
        if env.global_dry_run() and not self._is_isolated_dry_run_controller(self.controller):
            self.log.wrn(f"[global-dry-run] 已拦截非隔离控制器写入：{action_desc}")
            return True
        return False

    # ---------------------------------------------------------------- 操作
    def tap(self, x: int, y: int, delay: float = 0.6) -> None:
        check_stop()
        if self._block_real_write_in_dry_run(f"tap({int(x)}, {int(y)})"):
            return
        device_recovery.require_foreground(self)
        self.controller.post_click(int(x), int(y)).wait()
        sleep(max(0.0, delay))

    def tap_text(self, texts, *keywords: str, offset: tuple[int, int] = (0, 0),
                 delay: float = 0.6) -> bool:
        box = self.find(texts, *keywords)
        if box is None:
            return False
        cx, cy = box.center()
        self.tap(cx + offset[0], cy + offset[1], delay)
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int = 250) -> None:
        check_stop()
        if self._block_real_write_in_dry_run(f"swipe({int(x1)},{int(y1)}->{int(x2)},{int(y2)})"):
            return
        device_recovery.require_foreground(self)
        self.controller.post_swipe(int(x1), int(y1), int(x2), int(y2), int(duration)).wait()

    def back(self, delay: float = 1.2) -> None:
        self.tap(65, 37, delay)

    def shell(self, cmd: str, timeout: int = 20000) -> None:
        check_stop()
        if self._block_real_write_in_dry_run(f"shell({cmd!r})"):
            return
        self.controller.post_shell(cmd, timeout).wait()

    def input_text(self, text: str) -> None:
        check_stop()
        if self._block_real_write_in_dry_run("input_text(<redacted>)"):
            return
        device_recovery.require_foreground(self)
        self.controller.post_input_text(text).wait()

    # ---------------------------------------------------------------- 页面判定
    home_menu_open = staticmethod(device_pages.home_menu_open)
    on_main_page = device_pages.on_main_page
    title_ratio = staticmethod(device_pages.title_ratio)
    on_title = device_pages.on_title
    title_enter = device_pages.title_enter

    restart_game = device_recovery.restart_game
    ensure_device = device_recovery.ensure_device

    # ---------------------------------------------------------------- 设备 / 进程
    def shell_out(self, cmd: str, timeout: int = 20000) -> str:
        check_stop()
        try:
            out = self.controller.post_shell(cmd, timeout).wait().get()
            check_stop()
            return out or ""
        except StopRequested:
            raise
        except Exception as exc:
            self.log.dbg(f"shell 失败 {cmd!r}: {exc!r}")
            return ""

    def device_alive(self) -> bool:
        return "maa-ok" in self.shell_out("echo maa-ok")

    def foreground(self) -> str:
        return self.shell_out("dumpsys window | grep mCurrentFocus")

    def game_running(self) -> bool:
        out = self.foreground()
        return f"{self.settings.package_name()}/" in out if out else False



def ocr_crop(game, image, roi: list[int], scale: int = 1,
             threshold: float = 0.2, entry: str = OCR_ENTRY) -> list[tuple[str, Box]]:
    """对任意兼容 Device.context 的对象执行裁剪 + 可选放大 OCR，坐标还原至全屏。"""
    x, y, w, h = int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])
    crop = image[y:y + h, x:x + w]
    if crop.size == 0:
        return []
    if scale > 1:
        import numpy as np
        enlarged = np.repeat(np.repeat(crop, scale, axis=0), scale, axis=1)
    else:
        enlarged = crop
    detail = game.context.run_recognition(entry, enlarged, {
        entry: {"roi": [0, 0, enlarged.shape[1], enlarged.shape[0]], "threshold": threshold},
    })
    check_stop()
    if not detail or not detail.hit:
        return []
    out: list[tuple[str, Box]] = []
    for r in detail.all_results:
        box = Box(r.box)
        out.append((r.text or "", Box([
            x + box.x // scale,
            y + box.y // scale,
            max(1, box.w // scale),
            max(1, box.h // scale),
        ])))
    return out


_T = TypeVar("_T")


def poll_until(
    probe: Callable[[], Optional[_T]],
    *,
    timeout: float,
    initial_delay: float = 0.25,
    interval: float = 0.30,
) -> Optional[_T]:
    """保留必要动画缓冲后轮询目标标志，响应停止且不在等待中触发额外点击。"""
    check_stop()
    total = max(0.0, float(timeout))
    buf = min(max(0.0, float(initial_delay)), total)
    if buf > 0:
        sleep(buf)
    deadline = time.monotonic() + max(0.0, total - buf)
    step = max(0.05, float(interval))
    while True:
        check_stop()
        value = probe()
        if value:
            return value
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        sleep(min(step, remaining))


def ocr_number(
    game,
    image,
    roi: list[int],
    *,
    full_texts: Optional[Iterable[tuple[str, Box]]] = None,
    scale: int = 2,
    threshold: float = 0.2,
    min_value: int = 0,
    max_value: int = 9_999_999,
) -> Optional[int]:
    """对指定数字区域执行局部放大 OCR 并校验格式与范围；局部漏读时按全屏文本复核。"""
    def _extract(items: Iterable[tuple[str, Box]], *, check_roi: bool) -> Optional[int]:
        x, y, w, h = int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])
        values: set[int] = set()
        for text, box in items:
            if check_roi:
                cx, cy = box.center()
                if not (x <= cx <= x + w and y <= cy <= y + h):
                    continue
            raw = re.sub(r"[,，\s]", "", text or "")
            if not raw or not re.fullmatch(r"[0-9]+", raw):
                continue
            val = int(raw)
            if min_value <= val <= max_value:
                values.add(val)
        return values.pop() if len(values) == 1 else None

    if image is not None and getattr(game, "context", None) is not None:
        local = ocr_crop(game, image, roi, scale=scale, threshold=threshold)
        parsed = _extract(local, check_roi=False)
        if parsed is not None:
            return parsed
    if full_texts is not None:
        return _extract(full_texts, check_roi=True)
    return None
