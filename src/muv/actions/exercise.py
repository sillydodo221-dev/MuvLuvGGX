"""战术演习（每日 5 次）：第 1 次不跳过战斗，剩下 4 次全部跳过战斗。"""

from __future__ import annotations

import re
import time

from maa.custom_action import CustomAction

from ..device import CaptureError, Device
from ..health import LoadingWatch, check_frame_health
from ..home import close_blocker
from ..log import LOG
from ..params import parse_node_param
from ..recover import recover_task
from ..stop import check_stop, sleep
from . import busy_action
from .team import apply_team

TAG = "Exercise"
BTN_SKIP = (1197, 68)
BTN_GO = (1200, 673)
BTN_PREP = (1200, 588)
BTN_CARD = (940, 430)
BTN_LEVEL = (755, 668)


def exercise_remaining(texts, *, min_y: int = 480, max_y: int = 690) -> int | None:
    """读取战术演习主页 / 准备页的「今日还剩N次」。"""
    parts = sorted(
        (box.center()[0], text)
        for text, box in texts
        if box.x >= 900 and min_y <= box.center()[1] <= max_y
    )
    joined = re.sub(r"\s+", "", "".join(t for _, t in parts)).replace("O", "0")
    match = re.search(r"今日(?:还剩|剩余|剩下|还剰)(\d+)次", joined)
    return int(match[1]) if match else None


def _read_team_type(context) -> str:
    if context is None or not hasattr(context, "get_node_data"):
        return "default"
    param = parse_node_param(context.get_node_data("Exercise_TeamSetup"))
    return str(param.get("type") or "default").lower()


class ExerciseLoop:
    """战术演习状态机：第 1 次（剩余 5 次）不点 SKIP，剩余 4 次全部点 SKIP 跳过。"""

    def __init__(self, game: Device, team: str = "default") -> None:
        self.g = game
        self.log = LOG.tagged(TAG)
        self.team = team
        self.loading = LoadingWatch()
        self.skip_allowed: bool | None = None
        self.in_battle = False
        self.team_applied = False
        self.completed = 0
        self.recovery_used = False

    def _recover(self, restart: bool) -> bool:
        if self.recovery_used:
            return False
        self.recovery_used = True
        self.loading.expired(False)
        self.in_battle = False
        return recover_task(self.g, force_restart=restart)

    def _find_word(self, texts, words, region):
        left, top, right, bottom = region
        for text, box in texts:
            x, y = box.center()
            if (text or "").strip() in words and left <= x < right and top <= y < bottom:
                return box
        return None

    def step(self, image, texts) -> str:
        game = self.g
        if close_blocker(game, image, texts):
            return "continue"

        # 1) 结算页右下「下一步」→ 回演习主页，后续场次全部允许跳过战斗
        next_btn = self._find_word(texts, ("下一步",), (980, 620, 1280, 720))
        if next_btn and not game.has(texts, "出击准备", "出击"):
            self.completed += 1
            self.in_battle = False
            self.team_applied = False
            self.skip_allowed = True
            self.log.inf(f"战术演习第 {self.completed} 次结算 → 下一步（后续战斗全部跳过）")
            game.tap(*next_btn.center(), 2.5)
            return "continue"

        # 2) 战斗中（顶栏出现 TURN / QUEST / SKIP）
        top_texts = [(t, b) for t, b in texts if b.center()[1] < 120 and b.center()[0] >= 780]
        if any(any(k in t.upper() for k in ("SKIP", "TURN", "QUEST")) for t, _ in top_texts):
            self.in_battle = True
            if self.skip_allowed is False:
                self.log.dbg("第 1 次战术演习不跳过战斗，等待自动结算")
                sleep(2.5)
                return "continue"
            skip_box = next((b for t, b in top_texts if "SKIP" in t.upper()), None)
            target = skip_box.center() if skip_box else BTN_SKIP
            self.log.inf(f"战术演习跳过战斗 → SKIP @{target}")
            game.tap(*target, 2.2)
            return "continue"

        # 3) 关卡准备页
        prep_title = self._find_word(texts, ("关卡准备",), (80, 0, 360, 80))
        go_btn = self._find_word(texts, ("出击",), (1050, 625, 1280, 720))
        if prep_title and go_btn:
            remain = exercise_remaining(texts, min_y=590, max_y=675)
            if remain == 0:
                self.log.inf("准备页显示今日还剩 0 次，返回演习主页结束")
                game.back(1.5)
                return "continue"
            if remain is not None:
                self.skip_allowed = remain < 5
            if self.team != "default" and not self.team_applied:
                self.team_applied = True
                apply_team(game, self.team)
                return "continue"
            mode = "不跳过战斗" if self.skip_allowed is False else "跳过战斗"
            self.log.inf(f"关卡准备 → 出击（剩余 {remain if remain is not None else '?'} 次，{mode}）")
            self.in_battle = True
            game.tap(*go_btn.center(), 4.5)
            return "continue"

        # 4) 演习主页
        home_prep = self._find_word(texts, ("出击准备",), (1060, 540, 1280, 640))
        home_remain = exercise_remaining(texts, min_y=505, max_y=595)
        if game.has(texts, "战术演习") and (home_prep or home_remain is not None) and not game.has(texts, "主线关卡"):
            self.in_battle = False
            self.team_applied = False
            if home_remain == 0:
                self.log.inf("战术演习今日还剩 0 次，退出并返回主界面")
                game.back(1.5)
                return "done"
            if home_remain is not None:
                self.skip_allowed = home_remain < 5
            elif self.skip_allowed is None:
                self.skip_allowed = self.completed >= 1
            mode = "第 1 次不跳过战斗" if self.skip_allowed is False else "跳过战斗"
            self.log.inf(f"演习主页：今日还剩 {home_remain if home_remain is not None else '?'} 次（{mode}）→ 出击准备")
            target = home_prep.center() if home_prep else BTN_PREP
            game.tap(*target, 2.5)
            return "continue"

        # 5) 关卡列表页
        if game.has(texts, "主线关卡"):
            card = next(
                (b for t, b in texts if "战术演习" in t and 800 <= b.center()[0] <= 1100 and 360 <= b.center()[1] <= 530),
                None,
            )
            target = card.center() if card else BTN_CARD
            self.log.inf(f"关卡页 → 战术演习 @{target}")
            game.tap(*target, 2.5)
            return "continue"

        # 6) 主界面
        if game.on_main_page(texts):
            self.in_battle = False
            self.log.inf("主界面 → 关卡页")
            game.tap(*BTN_LEVEL, 2.0)
            return "continue"

        # 战斗大招 / 过场动画期间无 UI：保持等待，不误点返回
        if self.in_battle:
            sleep(1.5)
            return "continue"
        return "wait"

    def run(self) -> bool:
        deadline = time.monotonic() + 600
        idle_since = time.monotonic()
        while time.monotonic() < deadline and time.monotonic() - idle_since < 45:
            check_stop()
            try:
                image = self.g.shot()
            except CaptureError:
                if not self._recover(restart=False):
                    return False
                idle_since = time.monotonic()
                continue
            texts = self.g.ocr(image, dismiss_popups=False)
            health = check_frame_health(self.g, image, texts, self.loading)
            if health in ("error", "loading_timeout"):
                if not self._recover(restart=True):
                    return False
                idle_since = time.monotonic()
                continue
            if health != "loading":
                res = self.step(image, texts)
                if res == "done":
                    return True
                if res == "continue":
                    idle_since = time.monotonic()
                    continue
            sleep(0.8)
        self.log.err("战术演习超时未完成，停止当前任务")
        return False


@busy_action("ExerciseRun")
class ExerciseRun(CustomAction):
    def run(self, context, argv) -> bool:
        return ExerciseLoop(Device(context), _read_team_type(context)).run()
