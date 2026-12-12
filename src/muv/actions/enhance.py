"""等级链接的单次强化与结果确认。"""

import re

from maa.custom_action import CustomAction

from ..device import Device
from ..group import active_pink_button
from ..log import LOG
from ..spending import spend_record
from ..stop import sleep
from . import busy_action

MATERIAL_SHORTAGE = ("强化素材不足", "强化材料不足", "素材不足", "材料不足")


def link_level(texts):
    values = set()
    for text, box in texts:
        clean = (text or "").strip()
        if box.y < 250:
            match = re.fullmatch(r"(?:等级链接|链接等级)\s*(?:Lv\.?|等级)?\s*[:：]?\s*(\d+)", clean)
            if match:
                values.add(int(match[1]))
        if box.x >= 900 and 100 <= box.y <= 230:
            match = re.fullmatch(r"(\d+)\s*/\s*\d+", clean)
            if match:
                values.add(int(match[1]))
    return values.pop() if len(values) == 1 else None


@busy_action("EnhanceOnce")
class EnhanceOnce(CustomAction):
    def run(self, context, argv):
        return self.apply(Device(context), spend_record(context, argv, "enhance"))

    @staticmethod
    def apply(game, record):
        if record.count or record.exhausted:
            return True
        image = game.shot()
        texts = game.ocr(image, dismiss_popups=False)
        level = link_level(texts)
        if record.pending is not None:
            if level is not None and record.pending[2] is not None and level == record.pending[2] + 1:
                record.confirm()
                return True
            LOG.err("Enhance", "Enhance_OneKey 上次强化结果未知，暂停强化")
            return False
        if game.has(texts, *MATERIAL_SHORTAGE):
            record.exhausted = True
            LOG.inf("Enhance", "强化材料不足，结束本次强化")
            return True
        button = next((box for text, box in texts
                       if text.strip() in ("一键强化", "键强化") and box.x >= 965 and box.y >= 555), None)
        if not game.has(texts, "等级链接") or button is None:
            LOG.err("Enhance", "Enhance_OneKey 未确认等级链接和一键强化按钮")
            return False
        if not active_pink_button(image, button.center()):
            LOG.inf("Enhance", "一键强化不可用，结束本次强化")
            return True
        record.pending = ("level_link", 0, level)
        game.tap(*button.center(), 1.5)
        for _ in range(3):
            after = game.ocr(dismiss_popups=False)
            after_level = link_level(after)
            if (game.has(after, "强化成功", "等级提升")
                    or (level is not None and after_level == level + 1)):
                record.confirm()
                LOG.inf("Enhance", f"等级链接强化确认：{level} → {after_level}" if level is not None else "等级链接强化确认")
                return True
            sleep(0.5)
        LOG.err("Enhance", "Enhance_OneKey 已发出强化，结果未知，暂停强化")
        return False
