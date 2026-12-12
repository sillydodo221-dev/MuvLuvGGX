"""一键配队（关卡准备页的「一键编队」）。

游戏里「一键编队」不是直接生效，而是弹一个「请选择一键编队的类型」面板：
**火力 / 防御 / 平衡** 三选一，右边还有个「根据学员同步设置回忆」勾选框。
支持默认（不配队）、火力、防御、平衡四个选项。
编队参数从 `interface.json` 的「一键配队」下拉传进来（`custom_action_param.type`）。
"""

from __future__ import annotations

from maa.context import Context
from maa.custom_action import CustomAction

from ..device import Device, poll_until
from ..log import LOG
from ..params import parse_cfg
from ..stop import StopRequested, check_stop, sleep
from . import busy_action

TAG = "Team"

BTN_AUTO_TEAM = (1177, 601)          # 关卡准备页右下「一键编队」（战术演习准备页实测同位置）
POPUP_WORDS = ("一键编队的类型", "选择一键编队", "火力", "防御", "平衡")

# 类型 → (按钮文字, 固定坐标回退)
TEAM_TYPES: dict[str, tuple[str, tuple[int, int]]] = {
    "power": ("火力", (490, 375)),
    "defense": ("防御", (640, 375)),
    "balance": ("平衡", (790, 375)),
}

TYPE_LABELS = {"default": "默认（不配队）", "power": "火力", "defense": "防御", "balance": "平衡"}


def apply_team(game: Device, kind: str) -> bool:
    """在关卡准备页执行一键配队。kind=default 时直接返回（不点任何东西）。"""
    log = LOG.tagged(TAG)
    kind = (kind or "default").lower()
    if kind not in TEAM_TYPES:
        log.inf("一键配队：默认（不配队），跳过")
        return True

    label, fallback = TEAM_TYPES[kind]
    log.inf(f"一键配队：{label}")
    texts = game.ocr(dismiss_popups=True)
    if not game.has(texts, "关卡准备", "出击准备", "探索", "一键编队"):
        log.wrn(f"当前不在关卡准备页（{game.texts(texts)[:60]}），跳过配队")
        return False

    # 1) 点「一键编队」（短动画缓冲，随后轮询面板出现，不在等待期间重复点击）
    if not game.tap_text(texts, "一键编队", delay=0.35):
        game.tap(*BTN_AUTO_TEAM, 0.35)
        log.dbg(f"一键编队按钮未识别到，用固定坐标 {BTN_AUTO_TEAM}")

    # 2) 轮询等「请选择一键编队的类型」面板出现
    def _popup_ready():
        frame_texts = game.ocr(dismiss_popups=True)
        return frame_texts if game.has(frame_texts, *POPUP_WORDS) else None

    popup = poll_until(_popup_ready, timeout=6.0, initial_delay=0.0, interval=0.35)
    if not popup:
        log.wrn("没有弹出「请选择一键编队的类型」面板，配队未执行")
        return False

    # 3) 选类型：按钮图标在文字上方约 58px（实测「火力」文字 y≈433、图标 y≈375），
    #    点文字本身点不中按钮，所以用固定坐标 + OCR 的 x 对齐。
    box = game.find(popup, label)
    tx = box.center()[0] if box is not None else fallback[0]
    pos = (tx, fallback[1])
    game.tap(*pos, 0.4)
    log.inf(f"选择配队类型「{label}」@({pos})")

    # 4) 轮询确认面板关闭（不重复点击；超时未关时仅兜底补点一次）
    def _panel_closed():
        frame_texts = game.ocr(dismiss_popups=True)
        return not game.has(frame_texts, "一键编队的类型", "选择一键编队")

    closed = bool(poll_until(_panel_closed, timeout=3.2, initial_delay=0.0, interval=0.35))
    if not closed:
        log.wrn("配队面板未关闭，再点一次图标位置")
        game.tap(*fallback, 0.4)
        closed = bool(poll_until(_panel_closed, timeout=2.8, initial_delay=0.0, interval=0.35))
    log.inf("配队完成" if closed else "配队可能未生效（继续出击）")
    return closed


@busy_action("AutoTeam")
class AutoTeam(CustomAction):
    """关卡准备页的一键配队（由 pipeline 节点调用，参数 type）。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        cfg = parse_cfg(argv)
        kind = str(cfg.get("type", "default") or "default")
        game = Device(context)
        try:
            apply_team(game, kind)
        except StopRequested:
            raise
        except Exception as exc:                       # 配队失败不阻断出击
            LOG.err(TAG, f"一键配队异常：{exc!r}")
        return True
