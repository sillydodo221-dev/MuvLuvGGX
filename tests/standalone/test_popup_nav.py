"""Tests for K07 centralized popup handling and safe navigation."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.vision.types import Box, TemplateMatch, TextMatch
from standalone.games.ggx.shared.nav import choose_return_nav
from standalone.games.ggx.shared.popup import classify_popup


def _tm(text: str, x: int = 400, y: int = 300) -> TextMatch:
    return TextMatch(text, Box(x, y, 80, 28), 0.99)


class PopupNavTests(unittest.TestCase):
    def test_popup_priority_and_unknown_confirm_protection(self) -> None:
        # Protected spending & login dialogs NEVER auto-dismiss
        self.assertEqual(classify_popup([_tm("是否消耗50钻石"), _tm("实行")]).kind, "guard_hold")
        self.assertEqual(classify_popup([_tm("请输入密码登录")]).kind, "guard_hold")
        # Network error -> recovery
        self.assertEqual(classify_popup([_tm("网络连接失败，请重试")]).kind, "network_error")
        # Known popups dismiss and force frame discard
        for text, expected_type in (
            ("日期已变更", "date_change"),
            ("每日签到奖励", "daily_checkin"),
            ("等级提升", "level_up"),
            ("获得奖励", "reward"),
            ("限时礼包", "flash_sale"),
        ):
            act = classify_popup([_tm(text)])
            self.assertEqual(act.kind, "dismiss")
            self.assertEqual(act.popup_type, expected_type)
            self.assertTrue(act.discard_frame)
        # Menu open
        self.assertEqual(classify_popup([_tm("各项设置"), _tm("返回标题界面")]).popup_type, "menu_open")
        # Unknown dialog with generic 确定 MUST NOT be clicked
        unk = classify_popup([_tm("神秘警告"), _tm("确定")])
        self.assertEqual(unk.kind, "unknown_popup_hold")
        self.assertIsNone(unk.tap_xy)

    def test_safe_nav_fallback_without_template_and_hold_when_unknown(self) -> None:
        # Result page text button
        step_res = choose_return_nav([_tm("返回主页", 1000, 640)], nav_home_template_available=False)
        self.assertEqual(step_res.action, "tap")
        self.assertTrue(step_res.discard_frame)
        # Bottom nav tabs fallback when nav_home.png is absent
        tabs = [_tm("首页", 430, 660), _tm("社团", 540, 660), _tm("关卡", 760, 660)]
        step_tabs = choose_return_nav(tabs, nav_home_template_available=False)
        self.assertEqual(step_tabs.action, "tap")
        # Template path when available
        step_tpl = choose_return_nav([], nav_home_match=TemplateMatch(Box(1060, 20, 48, 44), 0.9), nav_home_template_available=True)
        self.assertEqual(step_tpl.target_xy, (1084, 42))
        # Insufficient evidence -> safe hold
        step_hold = choose_return_nav([_tm("未知界面")], nav_home_template_available=False)
        self.assertEqual(step_hold.action, "hold")
        self.assertIsNone(step_hold.target_xy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
