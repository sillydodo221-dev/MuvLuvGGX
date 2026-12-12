"""每日任务追踪：识别未完成的每日任务 → 去做 → 回来重扫（「招募」永不触发）。"""

from __future__ import annotations

from maa.context import Context
from maa.custom_action import CustomAction

from ..device import CaptureError, Device, Box
from ..group import active_pink_button
from ..health import is_network_or_internal_error
from ..log import LOG
from ..recover import recover_task
from ..spending import operation_id, spend_record, unknown_spend
from ..stop import StopRequested, check_stop
from . import busy_action

TAG = "Daily"

# 关键词 → 对应任务入口（None = 暂不支持自动完成）
DAILY_TASK_MAP: tuple[tuple[tuple[str, ...], str | None], ...] = (
    (("任意关卡", "关卡挑战", "讨伐"), "Sim_Run"),
    (("采掘",), "Dig_Claim"),
    (("课外活动",), "Activity_Do"),
    (("强化任意角色", "角色强化"), "Enhance_Char"),
    (("模块强化",), None),
    (("约会",), None),
    (("兑换所", "兑换1次道具"), None),
    (("招募",), None),          # 永不执行
)

DAILY_PAGE_WORDS = ("每日", "每周", "成就")
DAILY_DONE_WORDS = ("已通关", "已完成", "已达成", "全部完成")
DAILY_CONTENT_WORDS = (
    "累计完成任意关卡", "任意关卡挑战", "累计讨伐",
    "进行课外活动", "累计强化", "采掘", "招募",
)
CLAIM_TABS: tuple[tuple[str, tuple[int, int]], ...] = (
    ("每日", (85, 275)),
    ("每周", (85, 360)),
    ("成就", (85, 445)),
)


def _on_task_page(game: Device, texts) -> bool:
    return sum(game.has(texts, w) for w in DAILY_PAGE_WORDS) >= 2


def _tab_pos(texts, label: str, fallback: tuple[int, int]) -> tuple[int, int]:
    for text, box in texts:
        if box.x < 220 and text.strip() == label:
            return box.center()
    return fallback


def _claim_button(texts) -> Box | None:
    for text, box in texts:
        if "批量领" in (text or "") and box.x > 950 and box.y > 580:
            return box
    return None


@busy_action("DailyWork")
class DailyWork(CustomAction):
    """先补每日任务，再交给后面的领取链路。"""

    MAX_ROUNDS = 5

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        log = LOG.tagged(TAG)
        game = Device(context)
        if not recover_task(game, timeout=150):
            log.err("未能回到主界面")
            return False

        completed = spend_record(context, argv, "daily_work").completed
        operation = operation_id(context, argv)
        attempted: set[str] = set()
        for round_no in range(1, self.MAX_ROUNDS + 1):
            undone = self.scan_undone(context, game)
            if undone is None:
                log.err("Daily_Work 未能识别每日任务页")
                return False
            if not undone:
                log.inf("每日任务已全部完成")
                return True

            log.inf(f"第 {round_no} 轮，未完成：{'、'.join(undone)}")

            ran = False
            for keywords, entry in DAILY_TASK_MAP:
                hit = next(
                    (t for t in undone if any(k in t for k in keywords) and t not in attempted),
                    None,
                )
                if not hit:
                    continue
                attempted.add(hit)
                if entry is None:
                    log.inf(f"「{hit}」暂不支持自动完成，跳过")
                    continue
                if entry in completed:
                    continue
                log.inf(f"去做「{hit}」→ {entry}")
                override = {"Task_Operation": {"custom_action_param": {"id": operation}}}
                if entry == "Sim_Run":
                    override["Sim_Run"] = {"custom_action_param": {
                        "branches": ["main"], "main_limit": 1, "force_param": True,
                    }}
                try:
                    check_stop()
                    detail = context.run_task(entry, override)
                    check_stop()
                except StopRequested:
                    raise
                except Exception as exc:
                    log.err(f"执行 {entry} 异常: {exc!r}")
                    return False
                if detail is None or not detail.status.succeeded:
                    log.err(f"Daily_Work 子任务 {entry} 未完成")
                    return False
                if unknown_spend(context, argv):
                    log.err(f"Daily_Work 子任务 {entry} 消费结果未知")
                    return False
                completed.add(entry)
                ran = True
                break

            if not ran:
                log.inf("剩余任务不支持自动完成或已尝试过，交给领取环节")
                return True

        return True

    # ---------------------------------------------------------------- 扫描
    def scan_undone(self, context: Context, game: Device):
        """返回未完成任务描述列表；无法打开任务页时返回 None。"""
        if not self.open_daily_page(context, game):
            return None

        texts = game.ocr(dismiss_popups=True)
        if game.has(texts, *DAILY_DONE_WORDS):
            return []
        challenges: list[Box] = [b for t, b in texts if "挑战" in t]
        LOG.dbg(TAG, f"OCR {len(texts)} 条，挑战按钮 {len(challenges)} 个: "
                     + "; ".join(f"{t}@{b.x},{b.y}" for t, b in texts if "挑战" in t)[:220])
        if not challenges:
            return []

        undone: list[str] = []
        for box in challenges:
            box_cy = box.y + box.h // 2
            # 任务描述在「挑战」按钮上方约 60~100px 的左侧文本列
            row = [
                (t, b) for t, b in texts
                if b.x < 700 and -130 < (b.y + b.h // 2) - box_cy <= 30
            ]
            if not row:
                continue
            row.sort(key=lambda item: item[1].y, reverse=True)
            base_y = row[0][1].y
            same_line = [t for t, b in row if abs(b.y - base_y) <= 12]
            same_line.reverse()
            desc = "".join(same_line)
            if desc:
                undone.append(desc)
        return undone

    def open_daily_page(self, context: Context, game: Device) -> bool:
        """确保停在 任务页 · 每日 页签（含全部完成结算画面）。"""
        tapped_daily = False
        for _ in range(8):
            check_stop()
            try:
                texts = game.ocr(dismiss_popups=True)
            except CaptureError:
                if not recover_task(game, timeout=150):
                    return False
                continue
            if is_network_or_internal_error(texts):
                if not recover_task(game, timeout=150, force_restart=True):
                    return False
                continue
            if game.on_main_page(texts):
                tapped_daily = False
                game.tap(1215, 266, 2.5)            # 主界面右侧「任务」
                continue
            if _on_task_page(game, texts):
                if (game.has(texts, *DAILY_CONTENT_WORDS)
                        or game.has(texts, *DAILY_DONE_WORDS)
                        or tapped_daily):
                    return True
                tapped_daily = True
                pos = _tab_pos(texts, "每日", (85, 275))
                game.tap(pos[0], pos[1], 1.5)       # 点「每日」页签
                continue
            # 不认识就交给统一的安全回收（不会乱点抽卡 / 消耗）
            if not recover_task(game, timeout=150):
                return False
        return False


@busy_action("DailyClaim")
class DailyClaim(CustomAction):
    """依次检查 每日 / 每周 / 成就：亮粉才领，已完成或暗红直接切下一页，绝不撞墙。"""

    def _ensure_task_page(self, game: Device) -> bool:
        for _ in range(6):
            check_stop()
            texts = game.ocr(dismiss_popups=True)
            if _on_task_page(game, texts):
                return True
            if game.on_main_page(texts):
                game.tap(1215, 266, 2.5)
                continue
            if not recover_task(game, timeout=120):
                return False
        return False

    def _dismiss_reward(self, game: Device) -> None:
        for _ in range(4):
            check_stop()
            texts = game.ocr(dismiss_popups=True)
            if game.has(texts, "获得了以下奖励", "解锁成就", "解锁以下内容"):
                game.tap(640, 652, 1.2)
                continue
            if game.has(texts, "关闭") and not _on_task_page(game, texts):
                game.tap_text(texts, "关闭", delay=1.2)
                continue
            break

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        log = LOG.tagged(TAG)
        game = Device(context)
        if not self._ensure_task_page(game):
            log.err("未能进入任务页，结束每日一键领取")
            return False

        claimed_tabs: list[str] = []
        for tab_name, fallback_pos in CLAIM_TABS:
            check_stop()
            texts = game.ocr(dismiss_popups=True)
            if not _on_task_page(game, texts):
                if not self._ensure_task_page(game):
                    return False
                texts = game.ocr(dismiss_popups=True)
            pos = _tab_pos(texts, tab_name, fallback_pos)
            game.tap(pos[0], pos[1], 1.4)

            image = game.shot()
            texts = game.ocr(image, dismiss_popups=True)
            if game.has(texts, *DAILY_DONE_WORDS):
                log.inf(f"「{tab_name}」已全部完成，跳过")
                continue
            btn = _claim_button(texts)
            if btn is None:
                log.inf(f"「{tab_name}」无可领取奖励，跳过")
                continue
            if not active_pink_button(image, btn.center()):
                log.inf(f"「{tab_name}」批量领取不可点（暗红），跳过")
                continue
            log.inf(f"「{tab_name}」批量领取 @({btn.center()})")
            game.tap(*btn.center(), 1.8)
            claimed_tabs.append(tab_name)
            self._dismiss_reward(game)

        log.inf(f"任务领取完成：{claimed_tabs or '当前无可领取奖励'}")
        texts = game.ocr(dismiss_popups=True)
        if _on_task_page(game, texts) and not game.on_main_page(texts):
            game.tap(65, 37, 1.5)
        return True
