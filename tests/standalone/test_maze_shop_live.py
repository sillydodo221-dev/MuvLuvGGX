"""Area 58 receipts transcribed from MuMu. No account data, device or image files."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from standalone.contracts import TaskStatus
from standalone.games.ggx.shared.task_base import TaskContext, TaskFrame
from standalone.games.ggx.tasks.maze import run_maze


def shop(fid, balance, **fields):
    return TaskFrame(fid, page_tag="maze_shop", extra={"balance": balance, "currency": "龙宫矿", **fields})


def buy(slot, qty, price, owned, remaining):
    return dict(slot=slot, name="聪慧", owned=owned, remaining=remaining, action="购买",
                enabled=True, ocr_ok=True, qty=qty, total_price=price)


def upgrade(name, level, cap, qty, price):
    return dict(name=name, level=level, max_level=cap, qty=qty, total_price=price,
                enabled=True, ocr_ok=True, action="强化")


LOBBY = TaskFrame(90, page_tag="maze_lobby", extra={"current_area": 59})
OPTIONS = dict(exchange={"report1": "聪慧", "report2": "聪慧"}, auto_upgrade=True)


class MazeShopLive(unittest.TestCase):
    def test_area_58_receipts_and_batch_limits(self):
        # First purchase and upgrade used x1. Later x10 was capped by quota or balance.
        receipts = [
            (642, 612, buy("report2", 1, 30, 5, 5), dict(owned=6, remaining=4)),
            (612, 520, upgrade("EN型喷气发动机", 49, 60, 1, 92), dict(level=50)),
            (520, 251, upgrade("采掘效率（技术报告）", 8, 50, 10, 269), dict(level=18)),
            (251, 131, buy("report2", 4, 120, 6, 4), dict(owned=10, remaining=0)),
            (131, 11, buy("report1", 6, 120, 44, 14), dict(owned=50, remaining=8)),
            (11, 0, upgrade("敏捷型喷气发动机", 0, 60, 6, 11), dict(level=6)),
        ]
        spent = levels = bought = 0
        for before, after, item, changes in receipts:
            is_upgrade = "level" in item
            key = "upgrade_item" if is_upgrade else "exchange_item"
            offer = shop(1, before, upgrade_available=is_upgrade, **{key: item})
            partial = shop(2, after, **{key: item})
            proof = shop(3, after, **{key: {**item, **changes, "total_price": 999}})
            frames = [offer, offer, partial, proof, shop(4, after), shop(5, after), LOBBY]
            result = run_maze(TaskContext(), frames, **OPTIONS)
            self.assertEqual(result.status, TaskStatus.SUCCESS)
            self.assertEqual(result.writes, 2)
            self.assertEqual(result.actions[-1], "tap:maze_shop_exit")
            details = result.details
            self.assertEqual(details["shop_spend"] + details["upgrade_spend"], before - after)
            spent += details["upgrade_spend"] + details["shop_spend"]
            levels += details["upgrades_done"]
            bought += details["shop_items"]
        self.assertEqual((spent, levels, bought), (642, 17, 11))

    def test_unknown_receipt_blocks_upgrade_and_round_completion(self):
        item = buy("report2", 1, 30, 5, 5)
        offer = shop(1, 642, exchange_item=item)
        wrong = {**item, "owned": 6, "remaining": 3}
        for post in (offer, shop(2, 612), shop(2, 612, exchange_item=wrong),
                     shop(2, 611, exchange_item=item), shop(2, 612, exchange_item={**item, "name": "勇猛"}),
                     TaskFrame(2, page_tag="offline"), LOBBY):
            result = run_maze(TaskContext(), [offer, post, LOBBY], **OPTIONS)
            self.assertEqual(result.status, TaskStatus.UNKNOWN)
            self.assertEqual(result.actions, ("tap:maze_buy:report2:聪慧",))
            self.assertTrue(result.pending_operation_id)

    def test_wrong_price_quantity_currency_and_deposit(self):
        item = buy("report2", 4, 120, 6, 4)
        for change in (dict(qty=10), dict(total_price=30), dict(remaining=0), dict(enabled=False),
                       dict(ocr_ok=False), dict(name="可爱"), dict(total_price=None)):
            offer = shop(1, 251, exchange_item={**item, **change})
            self.assertEqual(run_maze(TaskContext(), [offer], **OPTIONS).writes, 0)
        engine = upgrade("敏捷型喷气发动机", 0, 60, 6, 11)
        for change in (dict(action="投入"), dict(level=60), dict(qty=True), dict(total_price=12)):
            offer = shop(1, 11, upgrade_available=True, upgrade_item={**engine, **change})
            self.assertEqual(run_maze(TaskContext(), [offer], **OPTIONS).writes, 0)
        paid = TaskFrame(1, page_tag="maze_shop", extra=dict(currency="钻石", exchange_item=item, balance=251))
        self.assertEqual(run_maze(TaskContext(), [paid], **OPTIONS).writes, 0)

    def test_upgrade_does_not_confirm_from_toast_or_before_exit(self):
        engine = upgrade("EN型喷气发动机", 49, 60, 1, 92)
        offer = shop(1, 612, upgrade_available=True, upgrade_item=engine)
        for post in (shop(2, 520, upgrade_item=engine, toast=True),
                     shop(2, 520, upgrade_item={**engine, "level": 51}), LOBBY):
            result = run_maze(TaskContext(), [offer, post], auto_upgrade=True)
            self.assertEqual(result.status, TaskStatus.UNKNOWN)
            self.assertEqual(result.writes, 1)
            self.assertFalse(result.business_confirmed)
