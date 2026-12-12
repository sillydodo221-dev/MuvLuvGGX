"""任务边界：清理遮挡 → 按当前页面导航 → 连续确认首页。"""

from __future__ import annotations

import time

from . import env
from .device import CaptureError, Device
from .env import CLOSE_X_POS, MAIN_TABS
from .health import LoadingWatch, is_network_or_internal_error, loading_screen
from .log import LOG
from .stop import check_stop, sleep


def close_blocker(game: Device, image, texts) -> bool:
    """只处理已识别的弹窗和菜单，不凭广告文字盲点右上角。"""
    if game.dismiss_popup(image):
        return True
    for entry, point in (("Popup_Reward", (640, 652)),
                         ("Popup_CloseBtn", None),
                         ("Popup_GenericTitle", CLOSE_X_POS)):
        detail = game.context.run_recognition(entry, image)
        check_stop()
        if detail and detail.hit:
            if point is None:
                from .device import Box
                point = Box(detail.box).center()
            LOG.inf("Home", f"清理遮挡：{entry}")
            game.tap(*point, 1.0)
            return True
    if game.home_menu_open(texts):
        LOG.inf("Home", "关闭首页菜单")
        game.tap(*CLOSE_X_POS, 1.0)
        return True
    return False


def return_home(game: Device, timeout: float = 90) -> bool:
    """按可见导航回首页；连续两帧确认首页后才允许下一任务开始。"""
    deadline = time.monotonic() + timeout
    confirmed = 0
    attempts = 0
    loading = LoadingWatch()
    while time.monotonic() < deadline:
        check_stop()
        try:
            image = game.shot()
        except CaptureError:
            from .recover import recover_task
            LOG.wrn("Home", "回首页时截图失败 → 触发设备重连与恢复")
            if not recover_task(game, timeout=max(30.0, deadline - time.monotonic())):
                break
            confirmed = 0
            loading.expired(False)
            continue
        blank = game.is_blank(image)
        texts = [] if blank else game.ocr(image, dismiss_popups=False)
        if not blank and is_network_or_internal_error(texts):
            from .recover import recover_task
            LOG.wrn("Home", "回首页时检测到断线 / 连接超时弹窗 → 直接重启游戏并恢复")
            if not recover_task(game, timeout=max(150.0, deadline - time.monotonic()), force_restart=True):
                break
            deadline = max(deadline, time.monotonic() + 30.0)
            confirmed = 0
            loading.expired(False)
            continue
        if not blank and close_blocker(game, image, texts):
            confirmed = 0
            loading.expired(False)
            continue
        if not blank and game.on_main_page(texts):
            confirmed += 1
            loading.expired(False)
            if confirmed >= 2:
                LOG.inf("Home", "首页确认成功（顶栏战力 + 底部导航 + 右侧入口，连续两帧）")
                return True
            sleep(0.5)
            continue
        confirmed = 0
        if loading.expired(blank or loading_screen(texts)):
            from .recover import recover_task
            LOG.wrn("Home", "回首页时加载画面超时 → 直接重启游戏并恢复")
            if not recover_task(game, timeout=max(150.0, deadline - time.monotonic()), force_restart=True):
                break
            deadline = max(deadline, time.monotonic() + 30.0)
            loading.expired(False)
            continue
        if blank or loading_screen(texts):
            sleep(1.5)
            continue
        attempts += 1

        if game.tap_text(texts, "返回主页", "返回首页", delay=1.5):
            LOG.inf("Home", "结算页 → 返回主页")
            continue
        navigation = [(text, box) for text, box in texts if box.y >= 625]
        if sum(game.has(navigation, word) for word in MAIN_TABS) >= 3:
            LOG.inf("Home", "底部导航 → 首页")
            game.tap(455, 668, 1.5)
            continue

        if (env.IMAGE_DIR / "nav_home.png").is_file():
            home_icon = game.context.run_recognition("Home_TopButton", image)
            if home_icon and home_icon.hit:
                from .device import Box
                LOG.inf("Home", "顶部房屋按钮 → 首页")
                game.tap(*Box(home_icon.box).center(), 1.5)
                continue

        # 启动 / 断线 / 探索中 / 游戏掉出前台：走统一恢复，绝不对桌面点击左上返回。
        if not game.game_running():
            from .recover import recover_task
            LOG.wrn("Home", "回首页时检测到游戏不在前台 → 直接拉起并恢复")
            if not recover_task(game, timeout=max(150.0, deadline - time.monotonic())):
                break
            deadline = max(deadline, time.monotonic() + 30.0)
            confirmed = 0
            loading.expired(False)
            continue
        if attempts >= 4 or game.on_title(texts, image):
            from .recover import leave_maze
            if not leave_maze(game):
                break
        else:
            LOG.inf("Home", "无首页导航 → 左上返回")
            game.back(1.2)
    LOG.err("Home", "未能确认首页，禁止把当前页面当作任务完成")
    return False
