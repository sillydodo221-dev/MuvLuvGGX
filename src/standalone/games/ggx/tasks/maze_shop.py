"""One ore transaction at a time. Quantities come from the button, not the multiplier."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..catalog import MAZE_MATERIALS
from ..shared.task_base import TaskFrame


@dataclass(frozen=True)
class OreOrder:
    frame_id: int
    slot: str
    name: str
    balance: int
    price: int
    qty: int
    before: int
    remaining: int | None

    @property
    def upgrade(self) -> bool:
        return self.slot == "upgrade"

    @property
    def target(self) -> str:
        return f"{self.slot}:{self.name}"

    def verify(self, frame: TaskFrame) -> str:
        ex = frame.extra
        if frame.frame_id <= self.frame_id:
            return "wait"
        if ex.get("purchase_unknown") or ex.get("upgrade_unknown"):
            return "unknown"
        if ex.get("currency", "龙宫矿") != "龙宫矿" or ex.get("diamond_cost", 0) != 0:
            return "unknown"
        if ex.get("popup_blocking") or frame.is_blank:
            return "wait"
        item = ex.get("upgrade_item" if self.upgrade else "exchange_item")
        balance = ex.get("balance")
        if not isinstance(item, dict) or type(balance) is not int or item.get("ocr_ok") is not True:
            return "wait"
        if item.get("name") != self.name or (not self.upgrade and item.get("slot") != self.slot):
            return "unknown"
        after = item.get("level" if self.upgrade else "owned")
        remaining = item.get("remaining")
        if type(after) is not int or (not self.upgrade and type(remaining) is not int):
            return "wait"
        # The UI can update the amount before the inventory or vice versa.
        if balance not in (self.balance, self.balance - self.price) or after not in (self.before, self.before + self.qty):
            return "unknown"
        if self.remaining is not None:
            if remaining not in (self.remaining, self.remaining - self.qty):
                return "unknown"
            if remaining == self.remaining:
                return "wait"
        if balance == self.balance or after == self.before:
            return "wait"
        return "confirmed"


def read_order(frame: TaskFrame, exchange: Mapping[str, str], auto_upgrade: bool) -> OreOrder | None:
    """Reject incomplete or conflicting offers. 投入 only deposits ore, it does not level up."""
    ex = frame.extra
    item = ex.get("exchange_item")
    upgrade = auto_upgrade and ex.get("upgrade_available") is True
    if item is not None and upgrade:
        raise ValueError("ambiguous_shop_action")
    if upgrade:
        item = ex.get("upgrade_item")
    elif not isinstance(item, dict) or not exchange.get(str(item.get("slot", ""))):
        return None
    balance = ex.get("balance")
    if (not isinstance(item, dict) or item.get("ocr_ok") is not True or item.get("enabled") is not True
            or ex.get("currency") != "龙宫矿" or ex.get("diamond_cost", 0) != 0 or ex.get("popup_blocking")
            or type(balance) is not int or balance <= 0 or frame.is_blank):
        raise ValueError("unverified_ore_offer")
    name, qty, price = item.get("name"), item.get("qty"), item.get("total_price")
    if (not isinstance(name, str) or not name.strip() or type(qty) is not int or not 1 <= qty <= 10
            or type(price) is not int or not 0 < price <= balance):
        raise ValueError("invalid_ore_quote")
    if upgrade:
        current, cap = item.get("level"), item.get("max_level")
        if (item.get("action") != "强化" or type(current) is not int or type(cap) is not int
                or current < 0 or current + qty > cap):
            raise ValueError("invalid_upgrade")
        return OreOrder(frame.frame_id, "upgrade", name, balance, price, qty, current, None)
    slot, owned, remaining = item.get("slot"), item.get("owned"), item.get("remaining")
    if (slot not in ("report1", "report2") or name not in MAZE_MATERIALS or name != exchange.get(slot)
            or item.get("action") != "购买" or type(owned) is not int or owned < 0
            or type(remaining) is not int or remaining < qty or price != qty * (20 if slot == "report1" else 30)):
        raise ValueError("invalid_report_quote")
    return OreOrder(frame.frame_id, slot, name, balance, price, qty, owned, remaining)
