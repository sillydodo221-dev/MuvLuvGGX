"""按当前活动阶段执行所选压制战分支，再领取任务奖励。"""

import time

from maa.custom_action import CustomAction

from ..device import CaptureError, Device
from ..diagnostics import save_frame
from ..group import (BRANCHES, active_pink_button, branch_teams, difficulty_card,
                     first_difficulty, label, remaining, rescue_entries)
from ..health import LoadingWatch, check_frame_health
from ..home import close_blocker
from ..log import LOG
from ..recover import recover_task
from ..sim import team_empty
from ..stop import check_stop, sleep
from . import busy_action
from .team import TYPE_LABELS, apply_team

TITLE_AREA = (90, 0, 350, 78)
HOME_START = (1030, 545, 1280, 620)
HOME_TASK = (900, 90, 1105, 150)
CLAIM_AREA = (1010, 630, 1280, 715)
BOSS_LEFT = (810, 649, 1050, 720)
BOSS_RIGHT = (1050, 649, 1280, 720)
GROUP_TITLES = ("社团对抗制压战", "社团对抗压制战")


def on_rescue_list(texts):
    return (label(texts, ("救援", "救援列表"), TITLE_AREA) is not None or
            any(("救援列表" in text or "选择救援" in text) and box.center()[1] < 215 for text, box in texts))


class GroupCheck:
    def __init__(self, game, teams=None, difficulty="EASY"):
        self.game = game
        self.log = LOG.tagged("Group")
        self.checked = False
        self.claim_clicked = False
        self.recovery_used = False
        self.loading = LoadingWatch()
        self.teams = dict(teams or {})
        self.difficulty = difficulty
        self.active = None
        self.issued = False
        self.attempts = dict.fromkeys(BRANCHES, 0)
        self.before = {}
        self.finished = set()
        self.transitions = set()

    def recover(self, restart):
        if self.recovery_used:
            return False
        self.recovery_used = True
        self.loading.expired(False)
        if self.active and self.issued:
            self.skip(self.active, "出击后连接中断，结束本分支避免重复发起")
        self.active = None
        self.issued = False
        return recover_task(self.game, force_restart=restart)

    def read_quota(self, image, texts, left, right):
        count = remaining(texts, left, right)
        if count is None:
            cropped = self.game.ocr_crop(image, [left, 600, right - left, 60], scale=2)
            count = remaining(cropped, left, right)
        return count

    def tap_once(self, key, box, delay=1.6):
        """等待新页面出现，避免动画期间把同一操作重复发给游戏。"""
        if key in self.transitions:
            return False
        self.transitions.add(key)
        self.game.tap(*box.center(), delay)
        return True

    def skip(self, key, reason):
        self.log.inf(f"{BRANCHES[key]}：{reason}")
        self.finished.add(key)

    def choose_branch(self, key, button, count, *, entries=None):
        if key not in self.teams or key in self.finished:
            return False
        limit = 1 if key == "challenge" else 3
        if count == 0 or self.attempts[key] >= limit:
            self.skip(key, "今日已无可执行次数" if count == 0 else "已达到本次执行上限")
        elif key == "rescue" and entries == 0:
            self.skip(key, "暂无可救援的首领")
        elif self.attempts[key] and count is not None and count >= self.before[key]:
            self.skip(key, "结算后次数没有减少，停止重复挑战")
        elif button is not None:
            self.active = key
            self.before[key] = count if count is not None else limit
            self.issued = False
            self.transitions.clear()
            self.transitions.add("boss_entry")
            self.log.inf(f"进入{BRANCHES[key]}")
            self.game.tap(*button.center(), 1.8)
            return True
        else:
            self.skip(key, "入口不可用")
        return False

    def check_boss(self, image, texts):
        if self.active:
            return False  # 点击后等待进入准备页，或由结算明确结束本轮。
        challenge = label(texts, ("发起挑战", "自主挑战"), BOSS_RIGHT)
        rescue = next((box for text, box in texts if "救援" in text and
                       810 <= box.center()[0] < 1050 and box.center()[1] >= 649), None)
        if challenge or rescue:
            fight_count = self.read_quota(image, texts, 1050, 1280)
            rescue_count = self.read_quota(image, texts, 810, 1050)
            pending = rescue_entries(texts)
            can_challenge = bool(challenge and active_pink_button(image, challenge.center()))
            can_rescue = bool(rescue and active_pink_button(image, rescue.center()) and pending != 0)
            # 按钮全部暗掉（如活动截止 / 次数已耗尽，界面不再显示「今日还剩N次」）时，
            # 直接按 0 次跳过并退出，不再原地等待超时。
            if fight_count is None and not can_challenge:
                fight_count = 0
            if rescue_count is None and not can_rescue:
                rescue_count = 0
            if fight_count is None or rescue_count is None:
                return False
            rescue_list = f"，救援列表 {pending} 件" if pending is not None else ""
            self.log.inf(f"后半战：自主挑战剩余 {fight_count} 次，救援剩余 {rescue_count} 次{rescue_list}")
            save_frame(image, "group_quota.png", self.log)
            if "first" in self.teams and "first" not in self.finished:
                self.skip("first", "当前开放后半战")
            if self.choose_branch("challenge", challenge if can_challenge else None, fight_count):
                return True
            if "rescue" in self.teams and "rescue" not in self.finished and can_rescue and pending is None:
                return False            # 先读清楚件数，不能把灰色按钮当成有效救援。
            if self.choose_branch("rescue", rescue if can_rescue else None, rescue_count, entries=pending):
                return True
        else:
            prep = label(texts, ("出击准备",), BOSS_RIGHT)
            if not prep or not label(texts, ("模拟战",), BOSS_LEFT):
                return False
            count = self.read_quota(image, texts, 1050, 1280)
            available = active_pink_button(image, prep.center())
            status = f"剩余 {count} 次" if count is not None else ("可出击" if available else "出击按钮不可用")
            self.log.inf(f"前半战：正式制压{status}")
            save_frame(image, "group_quota.png", self.log)
            for key in ("challenge", "rescue"):
                if key in self.teams and key not in self.finished:
                    self.skip(key, "当前开放前半战")
            if self.choose_branch("first", prep if available else None, count):
                return True
        self.checked = True
        self.game.back(1.5)
        return True

    def fight_step(self, image, texts):
        """只在当前分支预期页面点一次，绝不点旁边的「模拟战」或「再战」。"""
        game, key = self.game, self.active
        if self.issued:
            next_button = label(texts, ("下一步",), BOSS_RIGHT)
            home = label(texts, ("返回主页", "返回首页"), (0, 625, 260, 720))
            if game.has(texts, "战斗报告", "VICTORY", "DEFEAT", "再战") and (next_button or home):
                game.tap(*(next_button or home).center(), 2.0)
                self.attempts[key] += 1
                self.log.inf(f"{BRANCHES[key]}：第 {self.attempts[key]} 次已结算，重读剩余次数")
                if next_button is None:
                    self.skip(key, "结算仅提供返回主页，结束本分支")
                self.active = None
                self.issued = False
                self.transitions.clear()
                return True
            skip_button = label(texts, ("SKIP",), (1100, 35, 1280, 112))
            if skip_button:
                game.tap(*skip_button.center(), 3.0)
                return True
            return False

        if key == "first" and game.has(texts, "选择制压正赛", "选择压制正赛"):
            if "difficulty" in self.transitions:
                return False
            card = difficulty_card(texts, self.difficulty)
            if card is None:
                cropped = game.ocr_crop(image, [75, 155, 1130, 450], scale=2)
                card = difficulty_card(cropped, self.difficulty)
            if card:
                self.log.inf(f"前半战：选择 {self.difficulty}")
                return self.tap_once("difficulty", card)
            return False
        group_title = label(texts, GROUP_TITLES, TITLE_AREA)
        if key == "challenge" and group_title and game.has(texts, "难度设定", "DIFFICULTYSETTING"):
            button = label(texts, ("挑战",), BOSS_RIGHT)
            return bool(button and active_pink_button(image, button.center()) and self.tap_once("difficulty", button))
        if key == "rescue" and on_rescue_list(texts):
            if game.has(texts, "暂无可救援", "没有可救援", "无可救援"):
                self.skip(key, "暂无可救援的首领")
                self.active = None
                game.back(1.5)
                return True
            candidates = [box for text, box in texts if text.strip() in ("出击准备", "参加", "救援", "挑战")
                          and 920 <= box.center()[0] < 1270 and 160 <= box.center()[1] < 625]
            return bool(candidates and self.tap_once("rescue_target", min(candidates, key=lambda box: box.y)))
        prep = label(texts, ("关卡准备",), TITLE_AREA)
        launch = label(texts, ("出击",), BOSS_RIGHT)
        if prep and launch and game.has(texts, "正赛", "歼灭战", "个人贡献度PT", "制压", "压制", "救援"):
            if game.has(texts, "模拟战") or not active_pink_button(image, launch.center()):
                return False
            kind = self.teams[key]
            if kind != "default" and "team" not in self.transitions:
                self.transitions.add("team")
                self.log.inf(f"{BRANCHES[key]} → 一键编队：{TYPE_LABELS[kind]}")
                if not apply_team(game, kind):
                    self.skip(key, "一键配队未确认")
                    self.active = None
                    game.back(1.5)
                return True   # 配队后必须使用新截图确认再出击。
            if team_empty(texts):
                self.skip(key, "编队为空")
                self.active = None
                game.back(1.5)
                return True
            self.issued = True
            self.log.inf(f"{BRANCHES[key]}：确认正式出击")
            game.tap(*launch.center(), 3.0)
            return True
        return False

    def step(self, image, texts):
        game = self.game
        # 结算遮罩下仍能识别首领和挑战按钮，因此先处理活动结算和引导。
        if label(texts, ("制压率达成", "压制率达成"), (380, 225, 900, 390)):
            self.log.inf("关闭压制率达成结算")
            game.tap(640, 550, 1.0)
            return "continue"
        if any("皮可皮可叮" in text and box.y < 210 for text, box in texts):
            game.tap(640, 180, 1.0)
            return "continue"
        if close_blocker(game, image, texts):
            return "continue"
        if self.active:
            return "continue" if self.fight_step(image, texts) else "wait"
        if on_rescue_list(texts):
            game.back(1.5)
            return "continue"
        if label(texts, GROUP_TITLES, TITLE_AREA):
            if game.has(texts, "难度设定", "DIFFICULTYSETTING"):
                game.back(1.5)
                return "continue"
            task = label(texts, ("任务",), HOME_TASK)
            if task:
                if self.checked:
                    self.log.inf("压制战主页 → 任务奖励")
                    game.tap(*task.center(), 1.5)
                    return "continue"
                start = label(texts, ("开始制压", "开始压制"), HOME_START)
                if start:
                    self.log.inf("压制战主页 → 查看作战次数")
                    game.tap(*start.center(), 1.5)
                    return "continue"
            elif not self.checked and self.check_boss(image, texts):
                return "continue"
            elif self.checked and (label(texts, ("发起挑战", "自主挑战", "出击准备"), BOSS_RIGHT)):
                game.back(1.5)
                return "continue"
            elif self.checked and not task:
                self.log.inf("压制战已无可执行次数且主页无任务入口，直接结束并回首页")
                return "done"
        if self.checked and label(texts, ("任务",), TITLE_AREA):
            if Device.has(texts, "已通关", "已完成", "已达成", "全部完成"):
                self.log.inf("压制战任务已全部通关，无待领奖励，结束当前任务")
                return "done"
            claim = label(texts, ("批量领取", "批量领収"), CLAIM_AREA)
            if claim and not active_pink_button(image, claim.center()):
                self.log.inf("压制战任务奖励已领完" if self.claim_clicked else "压制战当前无可领取的任务奖励")
                return "done"
            if claim and not self.claim_clicked:
                self.claim_clicked = True
                self.log.inf("批量领取压制战奖励")
                game.tap(*claim.center(), 1.5)
                return "continue"
        if label(texts, ("关卡",), TITLE_AREA):
            if self.checked:
                self.log.inf("压制战已检查完毕且已退回关卡页，结束当前任务并回首页")
                return "done"
            card = next((box for text, box in texts if ("社团对抗" in text or "压制战" in text)
                         and 750 <= box.center()[0] < 995 and 500 <= box.center()[1] < 620), None)
            if card:
                game.tap(*card.center(), 1.6)
                return "continue"
        if game.on_main_page(texts):
            if self.checked:
                self.log.inf("压制战已检查完毕并回到主界面")
                return "done"
            navigation = label(texts, ("关卡",), (700, 630, 830, 720))
            if navigation:
                game.tap(*navigation.center(), 1.5)
                return "continue"
        return "wait"

    def run(self):
        chosen = "、".join(f"{BRANCHES[key]}（{TYPE_LABELS[kind]}）" for key, kind in self.teams.items())
        self.log.inf(f"已选分支：{chosen or '仅检测次数、检查奖励'}")
        if "first" in self.teams:
            self.log.inf(f"前半战难度：{self.difficulty}")
        deadline = time.monotonic() + 480
        idle_since = time.monotonic()
        while time.monotonic() < deadline and time.monotonic() - idle_since < 35:
            check_stop()
            try:
                image = self.game.shot()
            except CaptureError:
                if not self.recover(restart=False):
                    return False
                idle_since = time.monotonic()
                continue
            texts = self.game.ocr(image, dismiss_popups=False)
            health = check_frame_health(self.game, image, texts, self.loading)
            if health in ("error", "loading_timeout"):
                if not self.recover(restart=True):
                    return False
                idle_since = time.monotonic()
                continue
            if health != "loading":
                result = self.step(image, texts)
                if result == "done":
                    return True
                if result == "continue":
                    idle_since = time.monotonic()
                    continue
            sleep(.6)
        self.log.err("未完成压制战次数检测或奖励检查，停止当前任务")
        return False


@busy_action("GroupCheck")
class GroupRun(CustomAction):
    def run(self, context, argv):
        return GroupCheck(Device(context), branch_teams(context), first_difficulty(context)).run()
