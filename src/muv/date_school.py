"""学园场景的导航、区域头像扫描和弹窗/Tweety 清理。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from . import date_vision
from .device import Device
from .recover import recover_to_main
from .stop import check_stop, sleep

BTN_STUDENT = (865, 668)          # 主界面底部「学员」
BTN_SCHOOL_SCENE = (915, 375)     # 学员浮层「学园场景」
BTN_HOME = (455, 668)             # 底部「首页」
BTN_BACK = (65, 37)               # 左上返回
MENU_WORDS = ("角色强化", "好感度", "等级链接", "学园场景")

# 全部 8 个校区（按列表从上到下顺序）
CAMPUS_NAMES: tuple[str, ...] = (
    "柊校区",
    "斯卡拉校区",
    "优罗塔校区",
    "LOC校区",
    "特别养成校舍",
    "行政居住区",
    "佐利亚校区",
    "厅舍访客区",
)

# OCR 找不到区域名时的回退点击坐标（列表顶部 4 个 / 滚到底后 4 个，1280×720 实机测量）
AREA_FALLBACK_TOP: dict[str, tuple[int, int]] = {
    "柊校区": (500, 233),
    "斯卡拉校区": (500, 354),
    "优罗塔校区": (500, 476),
    "LOC校区": (500, 598),
}
AREA_FALLBACK_BOTTOM: dict[str, tuple[int, int]] = {
    "特别养成校舍": (500, 215),
    "行政居住区": (500, 337),
    "佐利亚校区": (500, 458),
    "厅舍访客区": (500, 579),
}

SETTLE_CLOSE = (640, 600)
POPUP_WORDS = ("Tweety", "请选择留言", "选择留言", "推特", "推文", "动态", "主界面", "单独", "点赞", "分享")
POPUP_CLOSE = (1235, 38)
TWEETY_BACK = (338, 56)


@dataclass
class CampusInfo:
    name: str
    row_point: tuple[int, int]
    avatars: list[date_vision.AvatarMatch] = field(default_factory=list)
    has_heart: bool = False


def is_tweety_popup(texts) -> bool:
    """判断当前是否为约会后的 Tweety 社交弹窗（含评论互动版与纯浏览版）。"""
    if Device.has(texts, "Tweety", "请选择留言", "选择留言", "推特", "推文"):
        return True
    if Device.has(texts, "主界面") and Device.has(texts, "单独"):
        return True
    if Device.has(texts, "点赞") and Device.has(texts, "分享"):
        return True
    return False


def _find_tweety_reply_from_ocr(texts) -> Optional[tuple[int, int]]:
    prompt = Device.find(texts, "请选择留言", "选择留言")
    if prompt is None:
        return None
    candidates: list[tuple[int, tuple[int, int]]] = []
    for text, box in texts:
        content = (text or "").strip()
        if not content or "留言" in content or content == "新手" or content.startswith("@"):
            continue
        if prompt.y + 8 < box.y < 700 and 350 <= box.x <= 940 and box.w >= 40:
            candidates.append((box.y, box.center()))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _feed_roi(image) -> Optional[np.ndarray]:
    if not isinstance(image, np.ndarray) or image.ndim != 3:
        return None
    if image.shape[0] < 660 or image.shape[1] < 1040:
        return None
    return image[140:660, 350:1040, :3].astype(np.int16)


def dismiss_tweety_popup(game, log, image=None, texts=None) -> bool:
    """处理并关闭 Tweety 社交弹窗（兼容好感里程碑「请选择留言」互动版与无留言浏览版）。"""
    if image is None and texts is None:
        image = game.shot()
    if texts is None:
        texts = game.ocr(image, dismiss_popups=True)
    if not is_tweety_popup(texts):
        return False

    # ① 向下滑动寻找「请选择留言」并完成选择（最多 6 步；若已到底或已选完且无新留言，提前退出去关闭）
    replied = False
    for _step in range(6):
        check_stop()
        reply_pt = _find_tweety_reply_from_ocr(texts)
        if reply_pt is None and (game.has(texts, "请选择留言", "选择留言") or image is not None):
            pills = date_vision.find_tweety_reply_pills(image)
            if pills:
                reply_pt = pills[0]

        if reply_pt is not None:
            log.inf(f"Tweety 检测到「请选择留言」→ 点击回复选项 @{reply_pt}")
            game.tap(*reply_pt, 2.5)
            replied = True
            image = game.shot()
            texts = game.ocr(image, dismiss_popups=True)
            if not is_tweety_popup(texts):
                return True
            continue

        if replied:
            break

        if not callable(getattr(game, "swipe", None)):
            break

        before_roi = _feed_roi(image)
        log.dbg("Tweety 向下滚动查找留言选项")
        game.swipe(680, 560, 680, 180, 380)
        sleep(0.8)
        image = game.shot()
        texts = game.ocr(image, dismiss_popups=True)
        if not is_tweety_popup(texts):
            return True
        after_roi = _feed_roi(image)
        if before_roi is not None and after_roi is not None and before_roi.shape == after_roi.shape:
            if float(np.abs(after_roi - before_roi).mean()) < 1.5:
                log.dbg("Tweety 已滚动到底部，未出现留言选项（纯浏览版）")
                break

    # ② 关闭 Tweety 弹窗（先右上 X；若卡在子页尝试蓝字 < 后再点 X；最后系统返回键兜底）
    log.inf("关闭 Tweety 弹窗")
    game.tap(*POPUP_CLOSE, 1.5)
    texts = game.ocr(dismiss_popups=True)
    if not is_tweety_popup(texts):
        return True

    game.tap(*POPUP_CLOSE, 1.5)
    texts = game.ocr(dismiss_popups=True)
    if not is_tweety_popup(texts):
        return True

    log.dbg("Tweety 右上 X 未关闭，尝试返回上一级再关闭")
    game.tap(*TWEETY_BACK, 1.2)
    game.tap(*POPUP_CLOSE, 1.5)
    texts = game.ocr(dismiss_popups=True)
    if is_tweety_popup(texts) and callable(getattr(game, "shell", None)):
        game.shell("input keyevent 4")
        sleep(1.2)
    return True


def dismiss_date_popups(game, log, texts=None) -> bool:
    """统一清理约会前后的弹窗：好感度结算 + Tweety 动态（互动版与浏览版）。返回是否关过。"""
    closed = False
    current = texts
    for _ in range(8):
        check_stop()
        image = None
        if current is None:
            image = game.shot()
            current = game.ocr(image, dismiss_popups=True)
        if is_tweety_popup(current):
            dismiss_tweety_popup(game, log, image=image, texts=current)
            closed = True
        elif game.has(current, "LEVEL UP") or (
            game.has(current, "好感度") and not game.has(current, "区域详情", "登场学员", "学园场景")
        ):
            log.inf("关闭好感度结算弹窗")
            game.tap(*SETTLE_CLOSE, 1.5)
            closed = True
        elif game.has(current, "获得了以下奖励", "解锁成就", "解锁以下内容"):
            log.inf("关闭奖励/成就弹窗")
            game.tap(640, 650, 1.2)
            closed = True
        else:
            break
        current = None
    return closed


class DateSchool:
    def __init__(self, game: Device, log):
        self.g = game
        self.log = log

    def _in_menu(self, texts) -> bool:
        return sum(1 for word in MENU_WORDS if self.g.has(texts, word)) >= 2

    def open_school(self) -> bool:
        """确保停在「学园场景」列表页。"""
        log = self.log
        for _ in range(14):
            check_stop()
            texts = self.g.ocr(dismiss_popups=True)
            if is_tweety_popup(texts) or self.g.has(texts, "LEVEL UP"):
                dismiss_date_popups(self.g, self.log, texts)
                continue

            if self.g.has(texts, "区域详情", "距离刷新") and not self.g.has(texts, "登场学员"):
                log.dbg("校区地图 → 返回列表")
                self.g.tap(*BTN_BACK, 2.0)
                continue

            if self.g.has(texts, "学园场景") and not self._in_menu(texts):
                log.inf("已进入学园场景")
                return True

            if self._in_menu(texts):
                log.inf("学员菜单 → 学园场景")
                self.g.tap(*BTN_SCHOOL_SCENE, 1.0)
                if self._wait_school(12):
                    return True
                continue

            if self.g.has(texts, "学员列表", "获取顺序", "基础能力"):
                self.g.back(1.5)
                continue

            if not self.g.on_main_page(texts):
                if not recover_to_main(self.g, timeout=60):
                    return False
                continue

            log.inf("首页 → 学员菜单")
            self.g.tap(*BTN_STUDENT, 2.5)
        return False

    def _wait_school(self, timeout: float) -> bool:
        """点完「学园场景」后等页面真正加载出来（有切场景动画）。"""
        end = time.time() + timeout
        while time.time() < end:
            check_stop()
            texts = self.g.ocr(dismiss_popups=True)
            if self.g.has(texts, "学园场景") and not self._in_menu(texts):
                return True
            sleep(1.0)
        return False

    def _scroll_top(self) -> None:
        if not callable(getattr(self.g, "swipe", None)):
            return
        for _ in range(3):
            self.g.swipe(450, 240, 450, 600, 250)
            sleep(0.2)

    def _scroll_bottom(self) -> None:
        if not callable(getattr(self.g, "swipe", None)):
            return
        for _ in range(3):
            self.g.swipe(450, 580, 450, 160, 350)
            sleep(0.25)

    def _collect_visible_campuses(
        self, image, texts, catalog
    ) -> list[CampusInfo]:
        found: list[CampusInfo] = []
        for campus in CAMPUS_NAMES:
            title_box = None
            for text, box in texts:
                content = (text or "").replace(" ", "")
                if campus in content and "解锁" not in content and box.x < 480 and 145 <= box.y <= 605:
                    title_box = box
                    break
            if title_box is None:
                continue
            row_top = max(165, title_box.y + 8)
            row_bot = min(642, title_box.y + 92)
            avatars = date_vision.scan_homepage_row_avatars(
                image, row_top, row_bot, catalog=catalog
            )
            row_cy = max(195, min(610, title_box.y + 46))
            found.append(
                CampusInfo(
                    name=campus,
                    row_point=(500, row_cy),
                    avatars=avatars,
                    has_heart=any(a.has_heart for a in avatars),
                )
            )
        return found

    def scan_campuses(self) -> list[CampusInfo]:
        """扫描学园场景列表页上/下两屏的校区与「登场学员」头像。"""
        self.back_to_school()
        catalog = date_vision.load_catalog()
        by_name: dict[str, CampusInfo] = {}

        self._scroll_top()
        top_img = self.g.shot()
        top_texts = self.g.ocr(top_img, dismiss_popups=True)
        for info in self._collect_visible_campuses(top_img, top_texts, catalog):
            by_name[info.name] = info

        if callable(getattr(self.g, "swipe", None)):
            self._scroll_bottom()
            bot_img = self.g.shot()
            bot_texts = self.g.ocr(bot_img, dismiss_popups=True)
            for info in self._collect_visible_campuses(bot_img, bot_texts, catalog):
                prev = by_name.get(info.name)
                if prev is None or len(info.avatars) >= len(prev.avatars):
                    by_name[info.name] = info

        ordered: list[CampusInfo] = []
        for campus in CAMPUS_NAMES:
            if campus in by_name:
                ordered.append(by_name[campus])
        for name, info in by_name.items():
            if name not in CAMPUS_NAMES:
                ordered.append(info)
        return ordered

    def open_area(self, name: str) -> bool:
        """在学园场景列表里找到该区域并点进去（支持上下半屏滚动定位）。"""
        self.back_to_school()
        point = self._find_area(name)
        if point is None:
            point = self._fallback_point(name)
        if point is None:
            return False
        self.g.tap(*point, 3.0)
        for _ in range(6):
            texts = self.g.ocr(dismiss_popups=True)
            if self.g.has(texts, "区域详情", "距离刷新") and not self.g.has(texts, "登场学员"):
                return True
            sleep(1.0)
        fallback = self._fallback_point(name)
        if fallback and fallback != point:
            self.g.tap(*fallback, 3.0)
            for _ in range(4):
                texts = self.g.ocr(dismiss_popups=True)
                if self.g.has(texts, "区域详情", "距离刷新") and not self.g.has(texts, "登场学员"):
                    return True
                sleep(1.0)
        return False

    def _fallback_point(self, name: str) -> Optional[tuple[int, int]]:
        if name in AREA_FALLBACK_TOP:
            self._scroll_top()
            return AREA_FALLBACK_TOP[name]
        if name in AREA_FALLBACK_BOTTOM:
            self._scroll_bottom()
            return AREA_FALLBACK_BOTTOM[name]
        return None

    def _find_area(self, name: str) -> Optional[tuple[int, int]]:
        """滚动列表找区域名，返回可点击的中心位置。"""
        self._scroll_top()
        for _step in range(7):
            texts = self.g.ocr(dismiss_popups=True)
            for text, box in texts:
                content = (text or "").replace(" ", "")
                if name in content and "解锁" not in content and box.x < 480 and 150 <= box.y <= 610:
                    return (500, max(195, min(610, box.y + 42)))
            if not callable(getattr(self.g, "swipe", None)):
                break
            self.g.swipe(450, 580, 450, 220, 300)
            sleep(0.8)
        return None

    def back_to_school(self) -> None:
        """回到学园场景的**列表页**（不是某个校区地图）。"""
        dismiss_date_popups(self.g, self.log)
        for _ in range(5):
            texts = self.g.ocr(dismiss_popups=True)
            if self.g.has(texts, "请选择想要约会的角色"):
                self.g.tap(*POPUP_CLOSE, 1.2)
                continue
            if self.g.has(texts, "登场学员") and not self.g.has(texts, "区域详情"):
                return
            if not self.g.has(texts, "学园场景"):
                return
            self.g.tap(*BTN_BACK, 2.0)

    @staticmethod
    def has_heart(image, point: tuple[int, int]) -> bool:
        """头像左下角那枚粉色心 = 今日提示对象。"""
        return date_vision.has_heart_badge(image, point)
