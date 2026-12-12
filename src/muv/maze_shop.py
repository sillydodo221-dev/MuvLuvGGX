"""迷宫商店的强化、每日兑换和结算。"""

from __future__ import annotations

import re
import time
from typing import Optional

from . import maze_vision as vision
from . import state
from .device import Box, ocr_number, poll_until
from .maze_navigation import leave_shop
from .params import validate_exchange
from .spending import SpendRecord
from .stop import StopRequested, check_stop, sleep


SHOP_SECTIONS = (
    ("每日", (82, 232)),
    ("类型装备", (81, 317)),
    ("采掘", (83, 402)),
    ("圣遗物", (83, 488)),
)

# 大类下方的横排子页签：(名称, 实机中心坐标, 是否启用检测)
# 磁盘 / 单元会动态尝试切换并检测是否高亮开放，未开放自动跳过。
SHOP_SUBTABS = {
    "每日": (
        ("技能报告I", (245, 123), True),
        ("技能报告II", (400, 124), True),
        ("磁盘", (554, 124), True),
        ("单元", (707, 124), True),
    ),
    "类型装备": (
        ("物理型", (245, 123), True),
        ("EN型", (400, 124), True),
        ("敏捷型", (552, 123), True),
    ),
    "圣遗物": (
        ("物理型", (245, 123), True),
        ("EN型", (400, 124), True),
        ("敏捷型", (552, 123), True),
    ),
    "采掘": (),
}

# 1280x720 下「每日」兑换页 2 列 × 3 行的「购买」按钮中心坐标
DAILY_BUY_POINTS = {
    "勇猛": (594, 236),
    "聪慧": (1114, 236),
    "害羞": (594, 368),
    "可爱": (1114, 368),
    "逗趣": (594, 500),
    "机敏": (1114, 500),
}

ACTION_WORDS = ("强化", "投入")
CONFIRM_WORDS = ("是否消耗", "是否购买", "确定要", "确定使用", "确认消耗", "确定执行")
MULTIPLIER_LABEL = "购买倍率"
MULTIPLIER_BTN_POS = (1182, 126)
MULTIPLIER_MAX_WORDS = ("MAX", "最大")
MULTIPLIER_VAL_RE = re.compile(r"^(?:MAX|最大|[Xx×]\d+)$")
DAILY_BUY_BTN_RE = re.compile(r"^(?:最大购买|购买(?:[Xx×*]\d+)?)$")


class MazeShop:
    def __init__(self, game, exchange, shop_log, spending=None):
        self.g = game
        self.exchange = exchange
        self.shop_log = shop_log
        self.spending = spending if spending is not None else SpendRecord()
        self._materials_exhausted = False

    @staticmethod
    def _norm(text: str) -> str:
        """去空白 + 全角冒号归一，方便页签 / 材料名比对。"""
        return (text or "").replace(" ", "").replace("　", "").replace("：", ":").strip()

    def coin(self, texts, image=None) -> Optional[int]:
        """右上角龙宫矿数量（优先全屏结果，漏读时局部放大补扫并校验范围，识别不到返回 None）。"""
        balances = set()
        for text, box in texts:
            if box.y < 100 and box.x > 1050:
                raw = re.sub(r"[,，\s]", "", text or "")
                if re.fullmatch(r"[0-9]+", raw):
                    balances.add(int(raw))
        if len(balances) == 1:
            return balances.pop()
        if len(balances) > 1:
            return None
        if image is not None:
            return ocr_number(self.g, image, [1050, 10, 230, 90], scale=2, min_value=0, max_value=9_999_999)
        return None

    def _side_tab_pos(self, texts, section: str) -> tuple[int, int]:
        want = self._norm(section)
        for text, box in texts:
            if box.x < 220 and self._norm(text) == want:
                return box.center()
        return dict(SHOP_SECTIONS)[section]

    @staticmethod
    def _daily_tab_matches(label: str, text: str, box: Box) -> bool:
        got = MazeShop._norm(text)
        if not got:
            return False
        if got == label:
            return True
        if label in ("技能报告I", "技能报告II"):
            slot = next((pos for name, pos, _ in SHOP_SUBTABS["每日"] if name == label), None)
            if slot is None:
                return False
            cx, _cy = box.center()
            return got.startswith("技能报告") and abs(cx - slot[0]) <= 55
        return False

    def _sub_tab_pos(self, texts, section: str, name: str):
        want = self._norm(name)
        for text, box in texts:
            if box.y > 190 or box.x < 150 or box.x > 900:
                continue
            if section == "每日":
                if self._daily_tab_matches(want, text, box):
                    return box.center()
            elif self._norm(text) == want:
                return box.center()
        for tab_name, pos, _opened in SHOP_SUBTABS.get(section, ()):
            if tab_name == name:
                return pos
        return None

    def tab_active(self, pos: tuple[int, int], image=None) -> bool:
        """页签是否高亮（选中态整块亮蓝底，未选中白底蓝字占比远低）。"""
        try:
            image = self.g.shot() if image is None else image
            x, y = pos
            patch = image[max(0, y - 14): y + 14, max(0, x - 55): x + 55, :3]
            if not patch.size:
                return False
            blue = patch[:, :, 0].astype(int)
            red = patch[:, :, 2].astype(int)
            return float(((blue > 200) & (blue - red > 80)).mean()) >= 0.65
        except StopRequested:
            raise
        except Exception:
            return False

    def tap_section(self, section: str) -> bool:
        for attempt in range(3):
            check_stop()
            texts = self.g.ocr(dismiss_popups=True)
            pos = self._side_tab_pos(texts, section)
            self.g.tap(pos[0], pos[1], 0.25)
            if poll_until(lambda: self.tab_active(pos), timeout=1.6, initial_delay=0.0, interval=0.25):
                return True
            self.shop_log.wrn(f"大类「{section}」第 {attempt + 1} 次点击未高亮（{pos}）")
        self.shop_log.err(f"切不到大类「{section}」")
        return False

    def tap_subtab(self, section: str, name: str, *, optional: bool = False) -> bool:
        attempts = 2 if optional else 3
        for attempt in range(attempts):
            check_stop()
            texts = self.g.ocr(dismiss_popups=True)
            pos = self._sub_tab_pos(texts, section, name)
            if pos is None:
                self.shop_log.wrn(f"找不到子页签「{section}/{name}」")
                return False
            self.g.tap(pos[0], pos[1], 0.25)
            if poll_until(lambda: self.tab_active(pos), timeout=1.4, initial_delay=0.0, interval=0.25):
                return True
            after = self.g.ocr(dismiss_popups=True)
            if self.g.has(after, "未开放", "未解锁", "解锁条件", "解放条件"):
                self.shop_log.inf(f"子页签「{section}/{name}」游戏内当前未开放，跳过")
                return False
            self.shop_log.wrn(f"子页签「{section}/{name}」第 {attempt + 1} 次未高亮（{pos}）")
        if optional:
            self.shop_log.inf(f"子页签「{section}/{name}」未开放或不可切换，跳过")
        else:
            self.shop_log.err(f"切不到子页签「{section}/{name}」")
        return False

    @staticmethod
    def _lv_signature(texts) -> str:
        """把所有 LvX/Y 拼成签名：升级成功时签名会变（不依赖钻石扣费也能判定成交）。"""
        joined = "".join(t for t, _b in texts)
        pairs = re.findall(r"Lv\s*(\d+)\s*/\s*(\d+)", joined, re.I)
        return "|".join(sorted(f"{cur}/{cap}" for cur, cap in pairs))

    def _action_buttons(self, texts) -> list[Box]:
        """当前页可点的「强化 / 投入」按钮（排除顶部页签、倍率、次数、左侧大类）。"""
        out = []
        for text, box in texts:
            got = self._norm(text)
            if not got or len(got) > 6:
                continue
            if "倍率" in got or "次数" in got or "上限" in got:
                continue
            if box.y < 170 or box.x < 220:
                continue
            if any(w in got for w in ACTION_WORDS):
                out.append(box)
        return out

    def _quota(self, texts):
        """读底部「今日购买次数:X/N」（每页独立，X 为今日剩余可购买次数）。"""
        quota_keys = ("今日购买", "购买次数", "今日限购", "今日购")
        readings = set()
        for text, box in texts:
            got = self._norm(text)
            if not any(k in got for k in quota_keys):
                continue
            m = re.search(r"(\d+)\s*/\s*(\d+)", got)
            if m:
                readings.add((int(m.group(1)), int(m.group(2))))
                continue
            cy = box.y + box.h // 2
            for t2, b2 in texts:
                if abs((b2.y + b2.h // 2) - cy) > 45:
                    continue
                m2 = re.search(r"(\d+)\s*/\s*(\d+)", self._norm(t2))
                if m2:
                    readings.add((int(m2.group(1)), int(m2.group(2))))
        return readings.pop() if len(readings) == 1 else None

    def _daily_selected(self, image, texts, page):
        side_boxes = [box for text, box in texts if self._norm(text) == "每日"
                      and 0 <= box.x < 220 and 190 <= box.y < 275]
        if len(side_boxes) != 1 or not self.tab_active(side_boxes[0].center(), image):
            return False
        tab_boxes = [box for text, box in texts if self._daily_tab_matches(page, text, box)
                     and 150 <= box.x < 900 and 90 <= box.y < 160]
        if len(tab_boxes) != 1 or not self.tab_active(tab_boxes[0].center(), image):
            return False
        for other_name, other_pos, _ in SHOP_SUBTABS["每日"]:
            if other_name != page and self.tab_active(other_pos, image):
                return False
        return True

    def _price(self, texts, button: Optional[Box] = None) -> Optional[int]:
        prices = set()
        for text, _ in texts:
            value = self._norm(text).replace(",", "")
            match = re.fullmatch(r"(?:价格:|售价:|龙宫矿:?|消耗)(\d+)(?:龙宫矿)?|(\d+)龙宫矿", value)
            if match:
                prices.add(int(match[1] or match[2]))
        if prices:
            return prices.pop() if len(prices) == 1 else None
        if button is None:
            return None
        bx, by = button.center()
        below = set()
        for text, box in texts:
            value = self._norm(text).replace(",", "")
            if not re.fullmatch(r"\d+", value):
                continue
            cx, cy = box.center()
            if abs(cx - bx) <= 55 and 10 <= cy - by <= 55:
                below.add(int(value))
        return below.pop() if len(below) == 1 else None

    def _offer(self, texts, material):
        x, y = DAILY_BUY_POINTS[material]
        card = [(self._norm(text), box) for text, box in texts
                if 180 <= box.center()[0] <= 1260 and (box.center()[0] < 700) == (x < 700)
                and abs(box.center()[1] - y) < 66]
        materials = {name for name in DAILY_BUY_POINTS for text, _ in card if name in text}
        buttons = [box for text, box in card if DAILY_BUY_BTN_RE.fullmatch(text)]
        if materials != {material} or len(buttons) != 1:
            return None
        price = self._price(card, button=buttons[0])
        if price is not None and price > 0:
            return buttons[0].center(), price
        return None

    @staticmethod
    def _dialog_matches_page(page: str, dialog_text: str) -> bool:
        if page == "技能报告I":
            return bool(re.search(r"技能报告(?:I(?!I)|Ⅰ|！|l(?!l))", dialog_text))
        if page == "技能报告II":
            return bool(re.search(r"技能报告(?:II|Ⅱ)", dialog_text))
        return page in dialog_text

    def _dialog_price(self, dialog, dialog_text: str) -> Optional[int]:
        if "钻石" in dialog_text:
            return None
        explicit = self._price(dialog)
        if explicit is not None:
            return explicit
        if not ("龙宫矿" in dialog_text or any(w in dialog_text for w in ("消耗", "购买", "确认", "确定"))):
            return None
        nums = set()
        for text, _ in dialog:
            val = self._norm(text).replace(",", "")
            if re.fullmatch(r"\d+", val) and int(val) > 0:
                nums.add(int(val))
        return nums.pop() if len(nums) == 1 else None

    def _cancel_dialog(self, dialog) -> None:
        cancel = next((box for text, box in dialog
                       if text.strip() in ("取消", "关闭", "CANCEL") and box.y >= 460), None)
        if cancel is not None:
            self.g.tap(*cancel.center(), 0.3)

    def _shop_frame(self):
        image = self.g.shot()
        return image, self.g.ocr(image, dismiss_popups=False)

    def _multiplier_state(self, texts) -> Optional[tuple[str, tuple[int, int]]]:
        """读取右上角购买倍率显示值（如 X1 / X5 / X10 / MAX）及中心坐标。"""
        for text, box in texts:
            if box.x < 1080 or not (85 <= box.y <= 165):
                continue
            val = self._norm(text).upper()
            if MULTIPLIER_VAL_RE.fullmatch(val):
                return val, box.center()
        return None

    def _multiplier_toggle_point(self, texts) -> Optional[tuple[int, int]]:
        cur = self._multiplier_state(texts)
        if cur is not None:
            return cur[1]
        for text, box in texts:
            if 85 <= box.y <= 165 and MULTIPLIER_LABEL in self._norm(text):
                return (MULTIPLIER_BTN_POS[0], box.center()[1])
        return None

    def select_max_multiplier(self, texts=None) -> bool:
        """兑换前将「购买倍率」切换为 MAX（兼容点击循环 X1→…→MAX 与下拉展开两种形态）。"""
        if texts is None:
            _, texts = self._shop_frame()
        if self._multiplier_toggle_point(texts) is None:
            return False
        cur = self._multiplier_state(texts)
        if cur is not None and cur[0] in MULTIPLIER_MAX_WORDS:
            return True

        for _ in range(6):
            check_stop()
            pt = self._multiplier_toggle_point(texts) or MULTIPLIER_BTN_POS
            self.g.tap(pt[0], pt[1], 0.35)
            _, texts = self._shop_frame()
            cur = self._multiplier_state(texts)
            if cur is not None and cur[0] in MULTIPLIER_MAX_WORDS:
                self.shop_log.inf("购买倍率 → MAX")
                return True
            dropdown_max = next(
                (
                    box
                    for text, box in texts
                    if box.x >= 950 and box.y > 165 and self._norm(text).upper() in MULTIPLIER_MAX_WORDS
                ),
                None,
            )
            if dropdown_max is not None:
                self.g.tap(*dropdown_max.center(), 0.35)
                _, texts = self._shop_frame()
                cur = self._multiplier_state(texts)
                if cur is not None and cur[0] in MULTIPLIER_MAX_WORDS:
                    self.shop_log.inf("购买倍率 → MAX")
                    return True

        self.shop_log.wrn("购买倍率未能切换到 MAX，将按当前倍率继续兑换")
        return False

    def _purchase_confirmed(self, image, texts, page, quota, coin, price, *, is_max: bool = False) -> int:
        if not self._daily_selected(image, texts, page):
            return 0
        after = self._quota(texts)
        coin_after = self.coin(texts, image=image)
        if not after or after[1] != quota[1] or coin_after is None:
            return 0
        delta_q = quota[0] - after[0]
        delta_c = coin - coin_after
        if delta_q <= 0 or delta_c <= 0:
            return 0
        if not is_max:
            return 1 if (delta_q == 1 and delta_c == price) else 0
        if 1 <= delta_q <= quota[0] and (delta_c == price or delta_c == price * delta_q):
            return delta_q
        return 0

    def exchange_daily(self, page: str, material: str, max_buys: int = 30) -> int:
        """用同一帧验证页签、商品、价格、余额和配额，兑换前先将购买倍率切至 MAX。"""
        if material not in DAILY_BUY_POINTS or page not in {name for name, _, _ in SHOP_SUBTABS["每日"]}:
            return 0
        bought = 0
        for _ in range(max_buys):
            check_stop()
            if self.spending.pending is not None:
                break
            image, texts = self._shop_frame()
            quota, coin = self._quota(texts), self.coin(texts, image=image)
            if (not self._daily_selected(image, texts, page) or not quota or not 0 < quota[0] <= quota[1]
                    or coin is None):
                self.shop_log.inf(f"{page} 未确认页签、余额或剩余配额，结束兑换")
                break
            offer = self._offer(texts, material)
            if not offer or coin < offer[1]:
                self.shop_log.wrn(f"{page} 未确认「{material}」及价格，或余额不足")
                break
            if self.g.settings.dry_run:
                self.shop_log.inf(
                    f"[shop-dry-run] {page}「{material}」可用 {offer[1]} 龙宫矿兑换"
                    "（MAA_MUV_DRY_RUN 仅跳过商店购买与升级）"
                )
                break

            mult_state = self._multiplier_state(texts)
            if self._multiplier_toggle_point(texts) is not None and not (
                mult_state is not None and mult_state[0] in MULTIPLIER_MAX_WORDS
            ):
                if self.select_max_multiplier(texts):
                    image, texts = self._shop_frame()
                    quota, coin = self._quota(texts), self.coin(texts, image=image)
                    if (not self._daily_selected(image, texts, page) or not quota or not 0 < quota[0] <= quota[1]
                            or coin is None):
                        self.shop_log.inf(f"{page} 切换 MAX 后未确认页签、余额或剩余配额，结束兑换")
                        break
                    offer = self._offer(texts, material)
                    if not offer or coin < offer[1]:
                        self.shop_log.wrn(f"{page} 切换 MAX 后未确认「{material}」及价格，或余额不足")
                        break
                    mult_state = self._multiplier_state(texts)

            is_max = bool(mult_state is not None and mult_state[0] in MULTIPLIER_MAX_WORDS)
            (x, y), price = offer
            expected_price = price

            self.spending.pending = (f"{page}/{material}", price, quota[0])
            self.g.tap(x, y, 0.3)
            confirmed_dialog = False
            for _ in range(4):
                image, after = self._shop_frame()
                confirmed_count = self._purchase_confirmed(
                    image, after, page, quota, coin, expected_price, is_max=is_max
                )
                if confirmed_count > 0:
                    self.spending.confirm()
                    bought += confirmed_count
                    state.put("last_progress", time.monotonic())
                    break
                if self.g.has(after, *CONFIRM_WORDS):
                    dialog = [(text, box) for text, box in after if 240 <= box.x < 1050 and 200 <= box.y <= 640]
                    confirm = next((box for text, box in dialog
                                    if text.strip() in ("OK", "确定", "确认") and box.x >= 630 and box.y >= 480), None)
                    dialog_text = " ".join(self._norm(text) for text, _ in dialog)
                    matching_items = {item for item in DAILY_BUY_POINTS if item in dialog_text}
                    dialog_price = self._dialog_price(dialog, dialog_text)
                    price_ok = dialog_price == price or (
                        is_max
                        and dialog_price is not None
                        and price > 0
                        and dialog_price <= coin
                        and dialog_price % price == 0
                        and 1 <= dialog_price // price <= quota[0]
                    )
                    if (confirmed_dialog or not confirm or matching_items != {material}
                            or not self._dialog_matches_page(page, dialog_text)
                            or not price_ok):
                        self._cancel_dialog(dialog)
                        break
                    expected_price = dialog_price
                    self.g.tap(*confirm.center(), 0.35)
                    confirmed_dialog = True
                elif self.g.has(after, "获得了以下奖励"):
                    reward = next((box for text, box in after
                                   if text.strip() in ("OK", "关闭", "确定") and box.y > 560), None)
                    if reward:
                        self.g.tap(*reward.center(), 0.3)
                sleep(0.30)
            if self.spending.pending is not None:
                self.shop_log.wrn(f"{page}「{material}」成交未确认，暂停购买及升级")
                break
        if bought:
            self.shop_log.inf(f"{page}「{material}」已核实兑换 {bought} 次")
        return bought

    def upgrade_page(self, label: str, max_rounds: int = 60) -> int:
        """每次升级结算清楚后才继续。"""
        done = 0
        for _ in range(max_rounds):
            check_stop()
            if self.spending.pending is not None:
                break
            image = None
            if hasattr(self.g, "shot"):
                image = self.g.shot()
                texts = self.g.ocr(image, dismiss_popups=True)
            else:
                texts = self.g.ocr(dismiss_popups=True)
            coin_before = self.coin(texts, image=image)
            shortage = ("强化素材不足", "素材不足", "素材不夠")
            if self.g.has(texts, *shortage) or coin_before is None or coin_before == 0:
                self.shop_log.inf(f"「{label}」余额未知或材料不足，结束基建升级")
                self._materials_exhausted = True
                break
            if not self.g.has(texts, "强化倍率", "购买倍率", "调装", "结束探索", "类型装备", "圣遗物", "采掘"):
                self.shop_log.wrn(f"「{label}」未确认商店升级页面，停止基建升级")
                break
            buttons = self._action_buttons(texts)
            if not buttons:
                break
            button = min(buttons, key=lambda box: (box.y, box.x))
            if self.g.settings.dry_run:
                self.shop_log.inf(
                    f"[shop-dry-run] 「{label}」可升级，龙宫矿余额 {coin_before}"
                    "（MAA_MUV_DRY_RUN 仅跳过商店购买与升级）"
                )
                break
            lv_before = self._lv_signature(texts)
            self.spending.pending = (label, 0, None)
            self.g.tap(*button.center(), 0.3)

            def _upgrade_settled():
                after = self.g.ocr(dismiss_popups=False)
                coin_after = self.coin(after)
                lv_after = self._lv_signature(after)
                if ((coin_after is not None and coin_after < coin_before)
                        or (lv_before and lv_after and lv_after != lv_before)
                        or self.g.has(after, "强化成功", "升级成功")):
                    return "confirmed"
                if self.g.has(after, *shortage):
                    return "shortage"
                return None

            outcome = poll_until(_upgrade_settled, timeout=1.8, initial_delay=0.0, interval=0.3)
            if outcome == "confirmed":
                self.spending.confirm()
                done += 1
                state.put("last_progress", time.monotonic())
                continue
            if outcome == "shortage":
                self.spending.pending = None
                self._materials_exhausted = True
            else:
                self.shop_log.wrn(f"「{label}」升级结果未知，暂停商店操作")
            break
        self.shop_log.inf(f"「{label}」升级 {done} 次")
        return done

    def upgrade_infrastructure(self) -> None:
        """自动遍历类型装备 / 采掘 / 圣遗物，把所有可升级基建点到升满或币不够。"""
        for section, _pos in SHOP_SECTIONS:
            check_stop()
            if self._materials_exhausted or self.spending.pending is not None:
                break
            if section == "每日":
                continue
            if not self.tap_section(section):
                continue
            subs = [name for name, _p, is_open in SHOP_SUBTABS.get(section, ()) if is_open]
            if not subs:
                self.upgrade_page(section)
                continue
            for sub in subs:
                check_stop()
                if self._materials_exhausted or self.spending.pending is not None:
                    break
                if self.tap_subtab(section, sub):
                    self.upgrade_page(f"{section}/{sub}")

    def shop(self, exchange: Optional[dict[str, str]] = None) -> bool:
        """进调装商店。

        核实当前选择和商品后兑换每日材料。
        兑换完若还有剩余龙宫矿（或未选兑换），继续自动升级基建（类型装备 / 采掘 / 圣遗物）。
        """
        check_stop()
        self._materials_exhausted = False
        if self.spending.pending is not None:
            self.shop_log.wrn("存在未确认的商店交易，暂停购买及升级")
            return False
        try:
            chosen = validate_exchange(exchange if exchange is not None else self.exchange)
        except ValueError as exc:
            self.shop_log.wrn(f"{exc}，已禁止兑换和升级")
            return False
        self.shop_log.inf("进入商店（调装）")
        if chosen:
            self.shop_log.inf(f"已选优先兑换材料 → 先兑换，有余币再升基建：{chosen}")
            if self.tap_section("每日"):
                for page, material in chosen.items():
                    check_stop()
                    is_optional = page in ("磁盘", "单元")
                    if not self.tap_subtab("每日", page, optional=is_optional):
                        continue
                    self.exchange_daily(page, material)
                    if self.spending.pending is not None:
                        return False
            else:
                self.shop_log.wrn("未能切到「每日」大类，跳过兑换")

            remain = self.coin(self.g.ocr(dismiss_popups=True))
            if remain == 0:
                self.shop_log.inf("兑换后龙宫矿已用完（0），跳过基建升级")
            else:
                hint = f"剩余龙宫矿 {remain}" if remain is not None else "检查剩余龙宫矿"
                self.shop_log.inf(f"兑换完成（{hint}）→ 继续升级基建（类型装备 / 采掘 / 圣遗物）")
                self.upgrade_infrastructure()
        else:
            self.shop_log.inf("未选优先兑换材料 → 自动检测未升级基建（类型装备 / 采掘 / 圣遗物）")
            self.upgrade_infrastructure()

        check_stop()
        return self.spending.pending is None and leave_shop(self.g)
