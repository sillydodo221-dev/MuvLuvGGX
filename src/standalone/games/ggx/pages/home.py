"""Independent home / level-list / blocker classifier aligned with H05 assertions."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

from ....adapters.vision.types import Box, Region, TemplateMatch, TextMatch

# Unified regions in [left, top, width, height] format
ROI_HOME_HEADER = Region(0, 0, 700, 130)
ROI_HOME_BOTTOM = Region(380, 625, 900, 95)
ROI_HOME_RIGHT = Region(1130, 110, 150, 300)
ROI_HOME_DIG_CART = Region(840, 440, 230, 190)
ROI_LEVEL_CARD = Region(680, 220, 420, 160)
ROI_NAV_HOME = Region(1030, 0, 125, 85)

HOME_HEADER_WORDS = ("总战力", "RANK")
HOME_BOTTOM_WORDS = ("首页", "社团", "剧情", "关卡")
HOME_RIGHT_WORDS = ("礼物", "任务", "好友")
MAIN_TABS = ("首页", "社团", "剧情", "关卡", "学员", "道具", "招募", "商店")
MENU_WORDS = ("各项设置", "个人资料设置", "输入兑换码", "返回标题界面", "登出")
NETWORK_WORDS = (
    "网络连接错误",
    "网络连接失败",
    "连接失败",
    "网络错误",
    "网络异常",
    "连接超时",
    "请求超时",
    "通信超时",
    "通信错误",
    "连接已断开",
    "无法连接",
    "重新连接",
    "再次连接",
)
LOADING_WORDS = ("LOADING", "NOWLOADING", "加载中", "读取中", "通信中", "连接中")
LOGIN_TITLE_WORDS = ("TOUCH TO START", "TAP TO START", "点击开始", "触摸屏幕", "登录", "密码", "邮箱", "账号密码")
POPUP_WORDS = (
    "每日签到",
    "RANK升级",
    "指挥官升级",
    "等级提升",
    "升级成功",
    "LEVEL UP",
    "约会圆满成功",
    "DATE SUCCESSFUL",
    "限时礼包",
    "活动公告",
    "通知",
    "获得奖励",
    "关闭",
    "确认",
    "跳过新手",
)

NAV_HOME_THRESHOLD = 0.8
DEFAULT_GAME_PACKAGE = "com.erolabs.kms.muvluvgg"


def _box_in_region(box: Box, region: Region) -> bool:
    cx, cy = box.center()
    return region.x <= cx <= region.x + region.w and region.y <= cy <= region.y + region.h


def _texts_in(texts: tuple[TextMatch, ...], region: Region) -> list[str]:
    return [t.text for t in texts if _box_in_region(t.box, region)]


def find_dig_cart_target(obs: FrameObservation) -> tuple[int, int] | None:
    """Locate home dig-cart tap point strictly inside ROI_HOME_DIG_CART (ignores event banner timers)."""
    for tm in obs.texts:
        if not _box_in_region(tm.box, ROI_HOME_DIG_CART):
            continue
        tx = tm.text.strip().upper()
        if any(k in tx for k in ("小时", "分钟", "MAX")):
            cx, cy = tm.box.center()
            return (int(cx), max(420, int(cy) - 45))
    return None


@dataclass(frozen=True)
class FrameObservation:
    frame_id: int
    device_serial: str
    foreground_package: str
    texts: tuple[TextMatch, ...] = ()
    nav_home_match: TemplateMatch | None = None
    nav_home_template_available: bool = True
    is_blank: bool = False
    is_popup: bool = False
    read_error: str = ""
    source: str = "synthetic"


@dataclass(frozen=True)
class PageClassification:
    frame_id: int
    page: str  # "home" | "home_conflict" | "level_list_ready" | "level_list_missing_template" | "blocker:*" | "unknown"
    target_xy: tuple[int, int] | None = None
    reason: str = ""
    evidence: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "page": self.page,
            "target_xy": list(self.target_xy) if self.target_xy else None,
            "reason": self.reason,
            "evidence": list(self.evidence),
        }


def classify_frame(obs: FrameObservation, *, expected_package: str = DEFAULT_GAME_PACKAGE) -> PageClassification:
    """Strictly classify a single frame with blockers first and dual-rule home agreement."""
    ev: list[str] = []

    if obs.read_error:
        return PageClassification(obs.frame_id, "blocker:read_error", reason=obs.read_error, evidence=(obs.read_error,))

    if obs.foreground_package != expected_package:
        return PageClassification(
            obs.frame_id,
            "blocker:wrong_foreground",
            reason=f"foreground={obs.foreground_package or 'empty'}",
            evidence=(f"expected_pkg={expected_package}", f"actual_pkg={obs.foreground_package}"),
        )

    if obs.is_blank:
        return PageClassification(obs.frame_id, "blocker:blank", reason="blank_frame", evidence=("blank=true",))

    all_text_joined = " ".join(t.text for t in obs.texts)
    norm_upper = [re.sub(r"\W+", "", t.text).upper() for t in obs.texts if t.text]

    # 1. Blockers have highest priority over home / level-list signals
    if any(kw in all_text_joined for kw in NETWORK_WORDS):
        hits = [kw for kw in NETWORK_WORDS if kw in all_text_joined]
        return PageClassification(obs.frame_id, "blocker:network_error", reason="network_error_detected", evidence=tuple(hits))

    menu_hits = [kw for kw in MENU_WORDS if kw in all_text_joined]
    if len(menu_hits) >= 2:
        return PageClassification(obs.frame_id, "blocker:menu_open", reason="home_menu_open", evidence=tuple(menu_hits))

    if obs.is_popup:
        return PageClassification(obs.frame_id, "blocker:popup", reason="popup_overlay", evidence=("is_popup=true",))

    popup_hits = [kw for kw in POPUP_WORDS if kw in all_text_joined]
    if popup_hits:
        return PageClassification(obs.frame_id, "blocker:popup", reason="popup_text_detected", evidence=tuple(popup_hits))

    login_hits = [kw for kw in LOGIN_TITLE_WORDS if kw.upper() in all_text_joined.upper()]
    if login_hits:
        # Real-device fix: ignore '登录' inside transient top achievement toast ('已达成活动任务！活动期间累计登录游戏N天')
        is_achievement_toast = (
            login_hits == ["登录"]
            and ("已达成活动任务" in all_text_joined or "累计登录" in all_text_joined
                 or ("连续登录" in all_text_joined and "每周" in all_text_joined and "成就" in all_text_joined))
            and not any(k in all_text_joined for k in ("需要重新登录", "账号", "密码", "邮箱"))
        )
        if not is_achievement_toast:
            return PageClassification(obs.frame_id, "blocker:login_or_title", reason="login_or_title_screen", evidence=tuple(login_hits))

    non_watermark = [w for w in norm_upper if w and w not in ("ERO", "LABS", "EROLABS")]
    if not non_watermark or any(w in LOADING_WORDS for w in non_watermark):
        return PageClassification(obs.frame_id, "blocker:loading", reason="loading_screen", evidence=tuple(non_watermark[:4]) or ("no_text",))

    # 2. Dual-rule home verification (Pipeline 3-region rule A + Python >=4 tab rule B)
    hdr_texts = _texts_in(obs.texts, ROI_HOME_HEADER)
    btm_texts = _texts_in(obs.texts, ROI_HOME_BOTTOM)
    rgt_texts = _texts_in(obs.texts, ROI_HOME_RIGHT)

    has_hdr = any(w in " ".join(hdr_texts) for w in HOME_HEADER_WORDS)
    has_btm = any(w in " ".join(btm_texts) for w in HOME_BOTTOM_WORDS)
    has_rgt = any(w in " ".join(rgt_texts) for w in HOME_RIGHT_WORDS)
    rule_a_home = has_hdr and has_btm and has_rgt

    tab_hits = [w for w in MAIN_TABS if w in all_text_joined]
    py_hdr = any(w in all_text_joined for w in HOME_HEADER_WORDS)
    py_side = any(w in all_text_joined for w in HOME_RIGHT_WORDS)
    rule_b_home = (len(tab_hits) >= 4) and py_hdr and py_side

    if rule_a_home and rule_b_home:
        ev.extend([f"rule_a=true", f"rule_b=true", f"tabs={len(tab_hits)}"])
        return PageClassification(obs.frame_id, "home", reason="home_dual_rule_matched", evidence=tuple(ev))

    if rule_a_home != rule_b_home:
        ev.extend([f"rule_a={rule_a_home}", f"rule_b={rule_b_home}", f"tabs={len(tab_hits)}"])
        return PageClassification(obs.frame_id, "home_conflict", reason="home_rules_conflict_rejected", evidence=tuple(ev))

    # 3. Level-list card recognition (strictly inside ROI_LEVEL_CARD, excluding top-left detail title)
    card_texts = _texts_in(obs.texts, ROI_LEVEL_CARD)
    card_exact = any(re.sub(r"\s+", "", t) == "主线关卡" for t in card_texts)
    if card_exact:
        if not obs.nav_home_template_available:
            return PageClassification(
                obs.frame_id,
                "level_list_missing_template",
                reason="nav_home_template_missing_write_denied",
                evidence=("card=主线关卡", "nav_home_template=missing"),
            )
        m = obs.nav_home_match
        if m is not None and m.score >= NAV_HOME_THRESHOLD and _box_in_region(m.box, ROI_NAV_HOME):
            return PageClassification(
                obs.frame_id,
                "level_list_ready",
                target_xy=m.box.center(),
                reason="level_list_and_nav_home_matched",
                evidence=("card=主线关卡", f"nav_home_score={m.score:.3f}", f"nav_home_box={m.box.to_list()}"),
            )
        return PageClassification(
            obs.frame_id,
            "blocker:missing_nav_home",
            reason="level_list_without_valid_nav_home",
            evidence=("card=主线关卡", "nav_home_hit=false"),
        )

    return PageClassification(
        obs.frame_id,
        "unknown",
        reason="unrecognized_page",
        evidence=tuple(t.text for t in obs.texts[:4]),
    )
