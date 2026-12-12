"""迷宫画面判定：事件出口、当前 SELECT 列、路线与队伍 HP。无设备操作。"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

import numpy as np

# 本模块被 import 的时刻。前端/助手会常驻拉起 Agent 进程，改完代码不重启时
# 进程里跑的还是旧实现；用它和磁盘 mtime 对比就能一眼看出来。
LOADED_AT = time.time()


def compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def optional_event(texts) -> str | None:
    joined = "".join(compact(text) for text, _ in texts)
    footer = "离开" in joined or "探索状况" in joined
    if not footer:
        return None
    if ("外援类型" in joined or "外援属性" in joined) and (
        "请选择" in joined or "物理型" in joined or "敏捷型" in joined
    ):
        return "support_type_exit"
    transmission = "TRANSMISSION" in joined.upper()
    relic_exchange = "龙宫矿" in joined and "遗物" in joined and "交换" in joined
    if transmission or relic_exchange:
        return "transmission_exit"
    return None


def event_exit_point(texts) -> tuple[int, int]:
    for text, box in texts:
        if compact(text) in ("离开", "退出") and box.x > 900 and box.y > 600:
            return box.center()
    return 1160, 670


def hp_values(texts, *, roster_only: bool = True) -> list[int]:
    values = []
    for text, box in texts:
        if roster_only and not (260 <= box.x < 800 and 655 <= box.y < 690):
            continue
        raw = compact(text).upper().replace("O", "0").replace("％", "%")
        matches = [hp or percent for hp, percent in re.findall(
            r"HP[:：]?(\d{1,3})(?!\d)%?|(?<!\d)(\d{1,3})%", raw)]
        # 数值行在条上方，EX / 遗物计数在更低的位置；容忍百分号漏读，
        # 但不能把条旁边高度仅几像素的「1」读成 1% HP。
        if not matches and roster_only and box.y <= 672 and box.h >= 8 and re.fullmatch(r"\d{1,3}", raw):
            matches = [raw]
        values.extend(int(value) for value in matches if 0 <= int(value) <= 100)
    return values


@dataclass(frozen=True)
class SelectColumn:
    left: int
    right: int
    center: int
    source: str


COLUMN_HALF = 118        # 路线卡片的半列宽：SELECT 居中时用来兜底框住整列
DEFAULT_CARD_Y = (130, 295, 460)   # 路线卡片带的纵坐标（三张卡），OCR 全漏读时兜底


def is_select_label(text: str) -> bool:
    letters = re.sub(r"[^A-Z]", "", (text or "").upper())
    return letters in ("SELECT", "SELEC", "SEIECT", "VSELECTV")


def light_spans(profile) -> list[tuple[int, int]]:
    """蓝色光带剖面 → 列区段（卡面会把一段光带切成几块，先合并小缺口）。"""
    marked = profile > 0.30
    gaps = np.diff(np.r_[True, marked, True].astype(int))
    for left, right in zip(np.where(gaps == -1)[0], np.where(gaps == 1)[0]):
        if left > 0 and right < marked.size and right - left <= 40:
            marked[left:right] = True
    edges = np.diff(np.r_[False, marked, False].astype(int))
    return [(int(left), int(right)) for left, right in
            zip(np.where(edges == 1)[0], np.where(edges == -1)[0])
            if 100 <= right - left <= 380]


def select_column(image, texts) -> SelectColumn | None:
    """用 SELECT 文本锚定当前列：先套蓝色光带，光带不成段时按 SELECT 居中列宽兜底。

    实机里列框常被彩色卡面截断成两段窄光带（甚至整段低于阈值），只靠光带会
    一直判不出当前列 → 停在「路线选择」页不动。SELECT 标签始终贴在当前列上，
    所以它才是主信号；光带只负责把列宽收紧到框线内。不按固定列号或最右彩色
    卡片猜测。
    """
    if image is None or image.shape[0] < 575 or image.shape[1] < 900:
        return None
    board = image[70:575, :900, :3].astype(np.int16)
    blue, green, red = board[:, :, 0], board[:, :, 1], board[:, :, 2]
    # 洞窟背景也是深蓝色；光带还应有明显的绿色亮度，不能只比较 B/R。
    mask = (blue > 90) & (green > 70) & (blue > red + 35) & (blue > green + 10)
    profile = np.convolve(mask.mean(axis=0), np.ones(15) / 15, mode="same")
    spans = light_spans(profile)
    labels = [box for text, box in texts
              if is_select_label(text) and box.x < 900 and box.y < 575]
    for label in sorted(labels, key=lambda box: box.y):
        center = label.x + label.w // 2
        for left, right in spans:
            if left <= center <= right:
                return SelectColumn(left, right, center, "SELECT + 蓝色列")
        return SelectColumn(max(0, center - COLUMN_HALF), min(900, center + COLUMN_HALF),
                            center, "SELECT 居中列宽")
    # OCR 偶尔漏掉发光的 SELECT 小字：退回到蓝色列本身。路线页的列一定横跨
    # 画面中段（x≈300~650），宽 180~380；其它页面的蓝色块要么太窄，要么不在这
    # 个区间，且调用方已经用「中断探索」确认过是路线页。
    strong = [(left, right) for left, right in spans
              if profile[left:right].mean() >= 0.45 and 180 <= right - left <= 380]
    strong = [(left, right) for left, right in strong if right > 300 and left < 660]
    if len(strong) == 1:
        left, right = strong[0]
        return SelectColumn(left, right, (left + right) // 2, "唯一蓝色列（SELECT OCR 未命中）")
    return None


def route_kind(text: str) -> str | None:
    upper = compact(text).upper()
    for token, kind in (("RISK", "risky"), ("BOSS", "boss"), ("REST", "rest"),
                        ("SHOP", "shop"), ("EVENT", "event"), ("事件", "event"),
                        ("BATTLE", "battle"), ("BATT", "battle"), ("BRTT", "battle")):
        if token in upper:
            return kind
    return None


@dataclass(frozen=True)
class RouteChoice:
    kind: str
    x: int
    y: int


def route_choices(image, texts, column: SelectColumn) -> list[RouteChoice]:
    choices = []
    for text, box in texts:
        kind = route_kind(text)
        center = box.x + box.w // 2
        if not kind or not (column.left <= center < column.right and 50 <= box.y < 570):
            continue
        # 只检查卡片内部，避免把周围蓝色光带当成灰色卡片自身的颜色。
        patch = image[box.y + 25:box.y + 105,
                      max(column.left, column.center - 65):min(column.right, column.center + 65), :3]
        if patch.size == 0:
            continue
        patch = patch.astype(np.int16)
        high, low = patch.max(axis=2), patch.min(axis=2)
        if ((high - low) / (high + 1) > 0.30).mean() < 0.15:
            continue
        choice = RouteChoice(kind, column.center, min(box.y + 80, 575))
        duplicate = next((old for old in choices if abs(old.y - choice.y) < 40), None)
        if duplicate:
            if kind in ("boss", "risky"):
                choices[choices.index(duplicate)] = choice
        else:
            choices.append(choice)
    return choices


def choose_route(choices, hp: int | None, threshold: int) -> RouteChoice | None:
    if hp is None:
        return choices[0] if len(choices) == 1 else None  # 只有 1 条路线时不依赖 HP 阈值；多路线或空列表等待重读。
    low = hp <= threshold
    priority = (("rest", "battle", "risky", "boss", "event", "shop") if low else
                ("boss", "risky", "battle", "event", "shop", "rest"))
    for kind in priority:
        candidates = [choice for choice in choices if choice.kind == kind]
        if candidates:
            return min(candidates, key=lambda choice: choice.y)
    return None


def is_shop(texts) -> bool:
    joined = "".join(compact(text) for text, _ in texts)
    return "调装" in joined and any(word in joined for word in ("购买倍率", "强化倍率", "今日购买次数"))


def shop_done_point(texts) -> tuple[int, int] | None:
    if not is_shop(texts):
        return None
    for text, box in texts:
        if compact(text) == "完成" and box.x >= 1040 and box.y >= 600:
            return box.center()
    # 完成在右下角；其左侧的「中断探索」不是商店出口。
    return 1160, 665
