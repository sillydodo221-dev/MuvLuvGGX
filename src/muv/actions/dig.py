"""验证快速采掘的费用、额度和结果。普通领取仍由 Pipeline 完成。"""

import re

from maa.custom_action import CustomAction

from ..device import Device
from ..log import LOG
from ..params import parse_node_param
from ..spending import spend_record
from ..stop import check_stop, sleep
from . import busy_action

TAG = "Dig"
QUOTA_INLINE = re.compile(r"今日剩余次数[:：]?\|?(\d+)(?:/3|次)(?!\d)")
QUOTA_REMAIN = re.compile(r"还剩\s*(\d+)\s*次")
QUOTA_FRAC = re.compile(r"(\d+)\s*/\s*3")
COST = re.compile(r"(?:消耗|费用[:：]?|需要)\|?(\d+)\|?钻(?:石)?(?!\d)")
DIGITS = re.compile(r"[\d,，]+")


def ocr_line(texts):
    return re.sub(r"\s+", "", "|".join(text for text, _ in texts))


def _parse_int(text: str):
    clean = (text or "").strip()
    if not DIGITS.fullmatch(clean):
        return None
    return int(clean.replace(",", "").replace("，", ""))


def quota(texts):
    values = {int(value) for value in QUOTA_INLINE.findall(ocr_line(texts))}
    for text, box in texts:
        clean = (text or "").strip()
        if box.y >= 460 and 550 <= box.x <= 950:
            match = QUOTA_REMAIN.fullmatch(clean)
            if match:
                values.add(int(match[1]))
        if "今日剩余次数" in clean:
            cy = box.center()[1]
            for other_text, other_box in texts:
                if other_box.x > box.x and abs(other_box.center()[1] - cy) <= 24:
                    match = QUOTA_FRAC.fullmatch((other_text or "").strip())
                    if match:
                        values.add(int(match[1]))
    if len(values) == 1:
        value = values.pop()
        if 0 <= value <= 3:
            return value
    return None


def _row_delta(texts, label: str, y_min: int, y_max: int):
    labels = [box for text, box in texts
              if (text or "").strip() == label and 360 <= box.x <= 500 and y_min <= box.y <= y_max]
    if len(labels) != 1:
        return None
    cy = labels[0].center()[1]
    before = []
    after = []
    for text, box in texts:
        if abs(box.center()[1] - cy) > 22:
            continue
        val = _parse_int(text)
        if val is None:
            continue
        cx = box.center()[0]
        if 500 <= cx <= 690:
            before.append(val)
        elif 760 <= cx <= 940:
            after.append(val)
    if len(before) != 1 or len(after) != 1 or before[0] < after[0]:
        return None
    return before[0] - after[0]


def confirmation(texts):
    content = ocr_line(texts)
    button = next((box for text, box in texts
                   if text.strip() in ("实行", "执行") and 540 <= box.y <= 705 and box.x >= 630), None)
    if "快速领取" not in content or not button or not any(word in content for word in ("是否", "立即获得")):
        return None, None
    has_balance_rows = any((text or "").strip() in ("免费", "付费") and 360 <= box.x <= 500
                           for text, box in texts)
    if has_balance_rows:
        free_diff = _row_delta(texts, "免费", 160, 260)
        paid_diff = _row_delta(texts, "付费", 210, 320)
        if free_diff is not None and paid_diff is not None:
            fee = free_diff + paid_diff
            if 0 <= fee <= 500:
                return button, fee
        return button, None
    fees = {int(value) for value in COST.findall(content)}
    return button, fees.pop() if len(fees) == 1 else None


def cancel_dialog(game, texts):
    button = next((box for text, box in texts
                   if text.strip() in ("关闭", "取消") and 540 <= box.y <= 705 and 350 <= box.x < 650), None)
    if button:
        game.tap(*button.center(), 0.8)


@busy_action("DigSpeed")
class DigSpeed(CustomAction):
    def run(self, context, argv):
        settings = [parse_node_param(context.get_node_data(name))
                    for name in ("Dig_Settings_Count", "Dig_Settings_Budget")]
        legacy = (context.get_node_data("Dig_SpeedClaim") or {}).get("max_hit")
        count = settings[0].get("times", 3 if legacy is None else legacy)
        budget = settings[1].get("max_diamonds", 0)
        if type(count) is not int or not 1 <= count <= 3 or type(budget) is not int or budget < 0:
            LOG.err(TAG, "快速领取设置无效，次数须为 1～3，钻石预算必须是非负整数")
            return False
        self.claim(Device(context), spend_record(context, argv, "dig"), count, budget)
        return True

    @staticmethod
    def claim(game, record, count, budget):
        if record.count >= count:
            return
        texts = game.ocr(dismiss_popups=False)
        while record.count < count:
            check_stop()
            remain = quota(texts)
            if record.pending is not None:
                previous = record.pending[2]
                if remain is None or remain != previous - 1 or not game.has(texts, "采掘"):
                    LOG.wrn(TAG, "上次快速领取结果未知，已暂停快速领取")
                    return
                record.confirm()
                if record.count >= count:
                    return
            button = next((box for text, box in texts if text.strip() == "快速领取" and box.y >= 465), None)
            if remain is None or not remain or not button or not game.has(texts, "采掘"):
                LOG.inf(TAG, "没有已确认的快速领取按钮或剩余次数")
                return
            game.tap(*button.center(), 1.0)
            dialog = game.ocr(dismiss_popups=False)
            confirm, fee = confirmation(dialog)
            displayed_quota = quota(dialog)
            if (confirm is None or fee is None or fee + record.spent > budget
                    or displayed_quota not in (None, remain)):
                LOG.wrn(TAG, "快速领取未确认弹窗、费用超预算或次数不一致，跳过")
                cancel_dialog(game, dialog)
                return
            check_stop()
            record.pending = ("rapid", fee, remain)
            game.tap(*confirm.center(), 1.8)
            for _ in range(3):
                texts = game.ocr(dismiss_popups=False)
                if quota(texts) == remain - 1 and game.has(texts, "采掘"):
                    break
                if game.has(texts, "获得了以下奖励"):
                    dismiss = next((box for text, box in texts
                                    if text.strip() in ("确认", "关闭", "OK") and box.y > 550), None)
                    game.tap(*(dismiss.center() if dismiss else (640, 652)), 0.8)
                sleep(0.5)
            else:
                LOG.wrn(TAG, "确认已发出，未核实成交，已暂停快速领取")
                return
            record.confirm()
            LOG.inf(TAG, f"已核实快速领取 {record.count} 次，累计支出 {record.spent} 钻")
