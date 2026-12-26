"""Centralized popup classifier and safe dismissal rules (K07)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ....adapters.vision.types import Box, TextMatch

CLOSE_X_POS = (951, 164)
REWARD_DISMISS_POS = (640, 652)

_TRADE_OR_LOGIN_WORDS = ("是否消耗", "确认购买", "购买确认", "登录", "密码", "输入密码", "邮箱")
_NETWORK_WORDS = ("网络连接错误", "网络连接失败", "连接失败", "网络错误", "连接超时", "通信超时", "重新连接", "再次连接",
                  "operation has timed out", "mono-io-layer-error")
_MENU_WORDS = ("各项设置", "个人资料设置", "输入兑换码", "返回标题界面", "登出")


def has_network_error(text: str) -> bool:
    folded = text.casefold()
    return any(word in folded for word in _NETWORK_WORDS)


@dataclass(frozen=True)
class PopupAction:
    kind: str  # "none" | "guard_hold" | "network_error" | "dismiss" | "unknown_popup_hold"
    popup_type: str
    tap_xy: tuple[int, int] | None = None
    discard_frame: bool = False
    reason: str = ""


def _find_text(texts: Sequence[TextMatch], *keywords: str) -> TextMatch | None:
    for tm in texts:
        for kw in keywords:
            if kw in tm.text:
                return tm
    return None


def classify_popup(texts: Sequence[TextMatch]) -> PopupAction:
    """Priority order: login/spend confirmation -> network error -> known popup -> unknown hold."""
    joined = " ".join(t.text for t in texts if t.text)

    # 1. Login and spending confirmations MUST NEVER be auto-dismissed
    if any(word in joined.upper() for word in ("限时抢购", "限時搶購", "FLASH SALE", "现在购买", "付费钻石")):
        return PopupAction("guard_hold", "paid_offer", reason="offer_over_game_page")
    for kw in _TRADE_OR_LOGIN_WORDS:
        if kw in joined:
            return PopupAction("guard_hold", "trade_or_login", None, False, f"protected_dialog:{kw}")

    # 2. Network / internal errors route to unified recovery
    for kw in _NETWORK_WORDS:
        if kw in joined.casefold():
            return PopupAction("network_error", "network_error", None, True, f"network_error:{kw}")

    # 3. Known safe popups (every dismiss sets discard_frame=True so stale frames are dropped)
    if "日期已变更" in joined or "跨日" in joined:
        btn = _find_text(texts, "确认", "确定", "关闭")
        xy = btn.box.center() if btn else REWARD_DISMISS_POS
        return PopupAction("dismiss", "date_change", xy, True, "date_change_popup")

    if "每日签到" in joined or "登录奖励" in joined:
        btn = _find_text(texts, "领取", "关闭", "确定")
        xy = btn.box.center() if btn else CLOSE_X_POS
        return PopupAction("dismiss", "daily_checkin", xy, True, "daily_checkin_popup")

    if "等级提升" in joined or "RANK UP" in joined.upper():
        return PopupAction("dismiss", "level_up", REWARD_DISMISS_POS, True, "level_up_popup")

    if "获得奖励" in joined or "报酬获得" in joined:
        return PopupAction("dismiss", "reward", REWARD_DISMISS_POS, True, "reward_popup")

    if "限时礼包" in joined or "特惠礼包" in joined:
        close_btn = _find_text(texts, "关闭", "×", "X")
        xy = close_btn.box.center() if close_btn else CLOSE_X_POS
        return PopupAction("dismiss", "flash_sale", xy, True, "flash_sale_popup")

    if sum(1 for kw in _MENU_WORDS if kw in joined) >= 2:
        return PopupAction("dismiss", "menu_open", CLOSE_X_POS, True, "home_menu_open")

    if "跳过" in joined and "教程" in joined:
        btn = _find_text(texts, "跳过")
        return PopupAction("dismiss", "guide", btn.box.center() if btn else REWARD_DISMISS_POS, True, "guide_popup")

    close_btn = _find_text(texts, "关闭")
    if close_btn is not None:
        return PopupAction("dismiss", "close_btn", close_btn.box.center(), True, "explicit_close_button")

    # 4. Unknown dialog containing generic 确定/OK must NEVER be blindly tapped
    if "确定" in joined or "确认" in joined:
        return PopupAction("unknown_popup_hold", "unknown_confirm", None, False, "unknown_dialog_no_blind_confirm")

    return PopupAction("none", "clear", None, False, "no_popup")
