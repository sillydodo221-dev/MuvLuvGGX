"""断线 / 卡死 / 闪退恢复。

`recover_to_main` 是一个「看一帧 → 判断在哪个页面 → 做一件最安全的事」的循环，
直到回到主界面或超时。设计原则：

* 只对**认得出来**的页面动手，认不出来就分级后退（关闭 → 取消 → 返回首页 →
  左上返回 → 系统返回键），绝不乱点抽卡 / 消耗类按钮；
* `allow_restart=False` 时只重连 / 关弹窗 / 等加载，绝不杀进程；
"""

from __future__ import annotations

import time
import numpy as np
from .device import CaptureError, Device
from .env import CLOSE_X_POS, MAIN_TABS
from .health import (
    LoadingWatch, StuckWatch, INTERNAL_ERRORS, RETRY_BUTTONS,
    is_network_or_internal_error, loading_screen,
)
from .log import LOG
from . import state
from .stop import check_stop, sleep
from .maze_vision import optional_event, event_exit_point, is_shop
from .maze_navigation import handle_maze_support, leave_shop

TAG = "Recover"

# 这些词说明「已经在迷宫流程里」，交给迷宫状态机继续推进
MAZE_MARKERS = (
    "遗物选择", "路线选择", "中断探索", "购买倍率", "强化倍率",
    "探索准备", "探索开始区域", "请选择想要编入的外援属性",
    "选择外援", "正在编队", "一键解除", "龙宫矿交换的遗物",
)

# 登录奖励 / 签到 / 礼包 / 等级提升 / 活动公告：右上角 X 关闭
POPUP_X_WORDS = (
    "PICKUP", "精选登录奖励", "DAILY LOGIN", "LOGIN BONUS", "每月登录奖励", "累计登录",
    "活动登录奖励", "限时登录奖励", "连续登录奖励", "登录奖励",
    "每日签到", "签到奖励", "限时礼包", "特惠礼包", "超值礼包", "新手礼包",
    "成长礼包", "活动公告", "限时活动", "LEVEL UP", "等级提升",
)

DATE_CHANGE_WORDS = (
    "日期已更新", "日期已变更", "日期变更", "已更新日期", "日期切换", "已跨日", "将返回标题界面",
)

# 战斗 / 结算类页面上的专属按钮
COMBAT_WORDS = ("战斗报告", "VICTORY", "CTORY", "GTORY")
RESULT_WORDS = ("SEARCH RESULTS", "进行阶层")


def is_story_dialogue(texts) -> bool:
    """剧情对话界面：画面偏下方有一条很长的台词（y 500~665、宽 > 240）。"""
    # 关卡列表的开放时间也在这个位置。底部导航仍在时是功能页面，
    # 不能按剧情去点右上菜单 / 快进，否则恢复会在菜单开关之间循环。
    if sum(Device.has(texts, word) for word in MAIN_TABS) >= 3:
        return False
    for text, box in texts:
        if 500 < box.y < 665 and box.w > 240 and len((text or "").strip()) >= 6:
            return True
    return False


def _handle_startup(game, image, texts, log) -> bool:
    # 道中选择 / 兑换页底部有长说明，必须先于「剧情对白」判断。
    event = optional_event(texts)
    if event:
        log.inf(f"迷宫可选事件 {event} → 离开")
        game.tap(*event_exit_point(texts), 1.5)
        return True

    # 菜单浮层仍露着首页导航，不能把它当作可执行任务的首页。
    if game.home_menu_open(texts):
        log.inf("关闭首页菜单")
        game.tap(1235, 45, 1.0)
        return True

    if game.has(texts, "注意事项", "年满18"):
        log.inf("注意事项页 → 继续")
        game.tap(640, 400, 3.0)
        return True

    # 登录后自动弹出的「公告」窗（标题位于顶栏 y < 120），点右上关闭 X (1190, 61)
    if any(t.strip() == "公告" and b.y < 120 for t, b in texts):
        log.inf("登录公告弹窗 → 关闭")
        game.tap(1190, 61, 2.0)
        return True

    #    标题页底部有「世界01-02」长条和角色台词，顺序靠后会被误判成剧情页，
    #    结果在标题页反复点面板，看起来就像「重启后卡住不恢复」。
    if game.on_title(texts, image) or game.has(texts, "点击开始", "触摸屏幕", "点击屏幕"):
        log.inf("标题界面 → 点进入")
        game.title_enter(texts, delay=4.0)
        return True
    return False


def _handle_support(game, texts, log) -> bool:
    if handle_maze_support(game, texts, log):
        return True

    if game.has(texts, "TRANSMISSION") or game.has(texts, "龙宫矿交换的遗物"):
        box = game.find(texts, "离开", "退出")
        if box is not None:
            log.inf(f"遗物交换页 → 离开 @({box.center()})")
            game.tap(*box.center(), 2.0)
        else:
            log.inf("遗物交换页 → 离开（固定坐标）")
            game.tap(1160, 668, 2.0)
        return True

    if game.has(texts, "学员列表", "学员详情", "基础能力", "等级链接", "获取顺序"):
        log.inf("学员页面 → 返回")
        game.tap(65, 37, 1.4)
        return True

    if game.has(texts, "选择世界", "请选择要创建账号的世界"):
        log.inf("选择世界弹窗 → 关闭")
        game.tap(640, 648, 2.5)
        return True
    return False


def _handle_dialogs(game, texts, log) -> bool:
    if game.has(texts, *DATE_CHANGE_WORDS):
        box = game.find(texts, "OK", "确定", "确认", "返回标题", "关闭")
        point = box.center() if box is not None else (640, 480)
        log.wrn(f"跨日 / 日期更新弹窗 → 确认 @{point}")
        game.tap(*point, 2.5)
        return True

    if game.has(texts, "将使用以下道具强化"):
        log.inf("技能强化弹窗 → 取消")
        game.tap(520, 650, 1.5)
        return True

    if game.has(texts, "获得了以下奖励"):
        game.tap(640, 652, 1.0)
        return True

    if game.has(texts, "关闭") and not game.has(texts, "中断探索", "调装", "探索准备"):
        log.inf("通用弹窗 → 关闭")
        _tap_close(game, texts)
        return True

    from .date_school import dismiss_tweety_popup, is_tweety_popup

    if is_tweety_popup(texts):
        dismiss_tweety_popup(game, log, texts=texts)
        return True

    if game.has(texts, *POPUP_X_WORDS):
        attempt = int(getattr(game, "_recover_popup_attempt", 0) or 0)
        setattr(game, "_recover_popup_attempt", attempt + 1)
        step = attempt % 3
        if step == 0:
            log.inf("签到 / 礼包 / 等级提升弹窗 → 关闭右上角 X")
            game.tap(*CLOSE_X_POS, 1.5)
        elif step == 1:
            log.inf("签到 / 礼包 / 等级提升弹窗 → 点击下方空白处继续")
            game.tap(640, 652, 1.5)
        else:
            log.inf("签到 / 礼包 / 等级提升弹窗 → 尝试内层右上角 X")
            game.tap(1190, 61, 1.5)
        return True
    setattr(game, "_recover_popup_attempt", 0)

    if game.has(texts, "解锁成就", "解锁以下内容"):
        game.tap(640, 650, 1.0)
        return True
    if game.has(texts, "皮可叮", "解锁了呢"):
        game.tap(640, 190, 0.8)
        return True
    return False


def _handle_battle(game, texts, log) -> bool:
    if game.has(texts, *RESULT_WORDS):
        log.inf("迷宫结算页 → 下一步")
        game.tap(1160, 675, 2.5)
        return True
    if game.has(texts, "请选择中断方式"):
        log.inf("中断探索弹窗 → 结束探索")
        game.tap(870, 545, 2.5)
        return True
    if game.has(texts, *COMBAT_WORDS):
        log.inf("战斗结算 → 下一步")
        game.tap(1160, 668, 2.5)
        return True
    if game.has(texts, "TURN") and game.has(texts, "SKIP"):
        game.tap(1200, 68, 2.5)
        return True
    return False


def _leave_exploration(game, texts, log) -> bool | None:
    if game.has(texts, "确定要结束", "还有剩余"):
        log.inf("结束探索确认 → OK")
        game.tap(720, 547, 2.5)
        return True

    if is_shop(texts):
        log.inf("迷宫商店 → 完成")
        if not leave_shop(game):
            return False
        return True
    if game.has(texts, "中断探索"):
        log.inf("探索中 → 中断探索")
        game.tap(978, 662, 2.0)
        game.tap(870, 545, 2.0)
        return True
    return None


def _dismiss_fallback(game, texts, log) -> bool:
    if game.has(texts, "关闭"):
        log.inf("弹窗 → 关闭")
        _tap_close(game, texts)
        return True
    if game.has(texts, "取消"):
        log.inf("弹窗 → 取消")
        game.tap_text(texts, "取消", delay=1.2)
        return True
    if game.has(texts, "返回首页", "返回主页", "返回标题"):
        log.inf("→ 返回首页")
        game.tap_text(texts, "返回首页", "返回主页", "返回标题", delay=1.5)
        return True

    #    （别拿「课外活动」「调装」当特征：关卡页有「课外活动」卡片、
    #      迷宫主页有「调装进度」，会误点右上角菜单）
    if game.has(texts, "每日活动次数", "购买倍率", "强化倍率"):
        log.inf("面板页 → 点右上角关闭")
        game.tap(*CLOSE_X_POS, 1.5)
        return True
    return False


def _tap_close(game, texts) -> None:
    game.tap_text(texts, "关闭", delay=1.2)


class _Recovery:
    def __init__(self, game: Device, timeout: float, allow_restart: bool, allow_maze: bool):
        self.game = game
        self.log = LOG.tagged(TAG)
        self.deadline = time.monotonic() + timeout
        self.allow_restart = allow_restart
        self.allow_maze = allow_maze
        self.loading = LoadingWatch()
        self.stuck = StuckWatch()
        self.retries = self.restarts = self.rounds = 0
        self.story_ticks = 0
        self.confirmed_home = False
        self.last_joined = ""
        self.same_page = 0
        self.static_thumb = None
        self.static_since = None

    def run(self, timeout: float) -> bool:
        while time.monotonic() < self.deadline:
            check_stop()
            self.rounds += 1
            outcome = self._step()
            if outcome is not None:
                return outcome
        self.log.wrn(f"恢复超时（{timeout:.0f}s）")
        return False

    def _reset_watch(self):
        self.loading.expired(False)
        self.stuck.reset()
        self.confirmed_home = False
        self.static_thumb = None
        self.static_since = None

    def _restart(self, why: str) -> bool | None:
        self._reset_watch()
        self.same_page = 0
        self.last_joined = ""
        if not self.allow_restart:
            self.log.wrn(why + " → 按配置等待")
            sleep(3)
        elif self.restarts >= 3:
            self.log.err(why + "，已用完本次重启次数")
            return False
        else:
            self.restarts += 1
            self.retries = 0
            self.log.wrn(f"{why} → 直接重启游戏（第 {self.restarts}/3 次）")
            self.game.restart_game()
        return None

    def _ensure_foreground(self) -> bool:
        if not self.allow_restart:
            return False
        game = self.game
        focus = game.foreground()
        if "mCurrentFocus" not in focus or game.settings.package_name() in focus:
            return False
        self.log.wrn("恢复中检测到游戏不在前台 → 拉起游戏")
        game.shell(f"am start -n {game.settings.activity_name()}")
        self.loading.expired(False)
        self.stuck.reset()
        sleep(5)
        return True

    def _network_error(self, texts):
        self._reset_watch()
        game = self.game
        if self.allow_restart:
            why = "游戏内部错误弹窗" if game.has(texts, *INTERNAL_ERRORS) else "断线 / 连接超时弹窗"
            return self._restart(why)
        retry = game.find(texts, *RETRY_BUTTONS)
        if retry is None or self.retries >= 2:
            return self._restart("网络错误仍未解除")
        self.retries += 1
        self.log.wrn(f"网络错误弹窗 → 重新连接（{self.retries}/2）")
        game.tap(*retry.center(), 5.0)
        return None

    def _step(self) -> bool | None:
        """None 继续观察，True 到站，False 结束当前恢复。"""
        game = self.game
        try:
            image = game.shot()
        except CaptureError:
            self._reset_watch()
            if not game.ensure_device(timeout=max(0, self.deadline - time.monotonic())):
                return False
            sleep(1)
            return None

        blank = game.is_blank(image)
        texts = [] if blank else game.ocr(image, dismiss_popups=False)
        if not blank and game.dismiss_popup(image):
            self._reset_watch()
            return None
        if is_network_or_internal_error(texts):
            return self._network_error(texts)
        if game.on_main_page(texts):
            if self.confirmed_home:
                if isinstance(game, Device) and not game.game_running():
                    self.confirmed_home = False
                    return None
                self.log.inf(f"已确认主界面（{self.rounds} 轮）")
                return True
            self._reset_watch()
            self.confirmed_home = True
            sleep(.5)
            return None
        self.confirmed_home = False

        sparse = sum(bool(t.strip()) for t, _ in texts) <= 5
        in_transition = blank or (
            (sparse or loading_screen(texts))
            and not game.on_title(texts, image)
            and not game.has(
                texts, "注意事项", "年满18", "公告", "点击开始", "触摸屏幕", "点击屏幕", "取消", "关闭",
                "返回主页", "返回首页", "下一步", *MAZE_MARKERS,
            )
        )
        if self.loading.expired(in_transition):
            return None if self._ensure_foreground() else self._restart("加载画面持续超过 25 秒")
        if in_transition:
            self.stuck.reset()
            if not blank and isinstance(image, np.ndarray) and image.ndim == 3 and image.size:
                thumb = image[::16, ::16, :3].astype(np.int16)
                now = time.monotonic()
                if (self.static_thumb is not None
                        and thumb.shape == self.static_thumb.shape
                        and float(np.abs(thumb - self.static_thumb).mean()) < 1.5):
                    if self.static_since is None:
                        self.static_since = now
                    elif now - self.static_since >= 18.0:
                        return None if self._ensure_foreground() else self._restart("画面静止卡死超过 18 秒")
                else:
                    self.static_thumb = thumb
                    self.static_since = now
            else:
                self.static_thumb = None
                self.static_since = None
            sleep(1.5)
            return None
        self.static_thumb = None
        self.static_since = None
        joined = game.texts(texts)[:200]
        if self.stuck.expired(joined):
            return None if self._ensure_foreground() else self._restart("画面长时间卡死无响应")
        return self._navigate(image, texts, joined)

    def _navigate(self, image, texts, joined) -> bool | None:
        game, log = self.game, self.log
        if _handle_startup(game, image, texts, log) or self._advance_story(texts):
            return None
        if _handle_support(game, texts, log):
            return None
        # 只有迷宫专有标记可以交回探索，普通战斗结算继续走回首页。
        if self.allow_maze and game.has(texts, *MAZE_MARKERS):
            log.inf("已处于迷宫流程内，交回主流程")
            return True
        if _handle_dialogs(game, texts, log) or _handle_battle(game, texts, log):
            return None
        exploration = _leave_exploration(game, texts, log)
        if exploration is not None:
            return None if exploration else False
        if not _dismiss_fallback(game, texts, log):
            self._back_from_unknown(joined)
        return None

    def _advance_story(self, texts) -> bool:
        game = self.game
        if not is_story_dialogue(texts) or game.has(
            texts, "获得了以下奖励", "解锁成就", "关闭", "确定", "批量领取", "中断探索",
            "选择世界", "注意事项", "年满18", "TOUCH", "TAP",
        ):
            self.story_ticks = 0
            return False
        self.story_ticks += 1
        if self.story_ticks % 4 in (1, 2):
            self.log.inf("剧情对话 → 打开面板 & 快进")
            game.tap(1250, 38, 1.0)
            game.tap(816, 42, 1.5)
        else:
            self.log.inf("剧情对话 → 点画面推进")
            game.tap(640, 400, 1.0)
        return True

    def _back_from_unknown(self, joined):
        game, log = self.game, self.log
        if joined and joined == self.last_joined:
            self.same_page += 1
        else:
            self.same_page, self.last_joined = 0, joined
        if self.same_page == 1 and self._ensure_foreground():
            self.same_page, self.last_joined = 0, ""
        elif self.same_page >= 2:
            log.wrn(f"左上返回无效，改用系统返回键：{joined[:60]}")
            game.shell("input keyevent 4")
            sleep(1.3)
            self.same_page = 0
        elif self._ensure_foreground():
            self.same_page, self.last_joined = 0, ""
        else:
            log.dbg(f"未知页面 → 左上返回：{joined[:80]}")
            game.tap(65, 37, 1.2)
            sleep(0.6)


def recover_to_main(game: Device, timeout: float = 180, allow_restart: bool = True,
                    allow_maze: bool = True) -> bool:
    """处理异常、等待画面稳定，再逐帧导航回首页或交回迷宫。"""
    from .device_recovery import wait_only

    return _Recovery(game, timeout, allow_restart and not wait_only(), allow_maze).run(timeout)


def leave_maze(game: Device) -> bool:
    """先把迷宫探索彻底退出，再回主界面（普通任务入口用）。"""
    log = LOG.tagged(TAG)
    for _ in range(8):
        check_stop()
        texts = game.ocr(dismiss_popups=True)
        if game.on_main_page(texts):
            log.inf("已回到主界面")
            return True
        # 商店也有「中断探索」，先检测商店并点其右侧「完成」。
        if is_shop(texts):
            log.inf("离开迷宫商店 → 完成")
            if not leave_shop(game):
                return False
            continue
        if game.has(texts, "中断探索"):
            log.inf("退出迷宫探索")
            game.tap(978, 662, 2.0)
            game.tap(870, 545, 2.5)
            continue
        if game.has(texts, "探索准备", "探索开始区域"):
            log.inf("离开迷宫主页")
            game.back(1.5)
            continue
        break
    return recover_to_main(game, timeout=90)


def recover_task(game: Device, mode: str = "restart", timeout: float = 180,
                 *, force_restart: bool = False, allow_maze: bool = False) -> bool:
    """完整恢复流程（Game_Recover 任务入口）。"""
    log = LOG.tagged(TAG)
    from .device_recovery import wait_only

    allow_restart = mode != "wait" and not wait_only()
    deadline = time.monotonic() + timeout
    with state.lock():
        if state.get("recovering"):
            return False
        state.put("recovering", True)
        state.put("recovery_wait", not allow_restart)
    try:
        if not game.ensure_device(timeout=min(90, timeout)):
            log.err("ADB 设备不在线，无法恢复")
            return False
        log.inf(f"开始恢复（重启={'允许' if allow_restart else '不允许'}，超时 {timeout:.0f}s）")
        if force_restart and allow_restart:
            since = time.monotonic() - float(state.get("last_game_restart", 0.0) or 0.0)
            skip_restart = False
            if 0 < since < 45:
                try:
                    cur_img = game.shot()
                    cur_texts = [] if game.is_blank(cur_img) else game.ocr(cur_img, dismiss_popups=False)
                    if not is_network_or_internal_error(cur_texts):
                        log.inf(f"距离上次重启仅 {since:.0f}s，跳过重复重启，直接登录进入主页")
                        skip_restart = True
                except Exception:
                    pass
            if not skip_restart:
                game.restart_game()
        elif allow_restart:
            focus = game.foreground()
            if "mCurrentFocus" in focus and not game.settings.package_name() in focus:
                log.wrn("检测到游戏进程退出或离开前台 → 启动游戏")
                game.shell(f"am start -n {game.settings.activity_name()}")
                sleep(5)
        ok = recover_to_main(game, timeout=max(0, deadline - time.monotonic()),
                             allow_restart=allow_restart, allow_maze=allow_maze)
        log.inf("游戏已恢复" if ok else "恢复失败，未确认可操作界面")
        return ok
    finally:
        with state.lock():
            state.put("recovery_wait", False)
            state.put("recovering", False)
