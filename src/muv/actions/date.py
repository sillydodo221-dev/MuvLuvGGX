"""学园约会（每日 5 次）。

操作顺序：

    首页 → 底部「学员」→ 学员浮层菜单 → 「学园场景」→ DATE AREA
    → 扫描学园场景「登场学员」头像，定位前端预设角色所在校区
    → 进入校区地图 → 头像模板/气泡检测定位角色坐标 → 点击 → 确认 → 剧情
    → 「LEVEL UP 好感度」与 Tweety 弹窗（支持「请选择留言」与纯浏览两版）
    → 回地图/列表继续，次数用完为止
"""

from __future__ import annotations

import math
import random
import re
from collections.abc import Generator, Iterable
from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional

from maa.context import Context
from maa.custom_action import CustomAction

from .. import date_vision, env
from ..date_school import (
    CAMPUS_NAMES,
    DateSchool,
    dismiss_date_popups,
    is_tweety_popup,
)
from ..date_school import POPUP_WORDS as POPUP_WORDS  # 兼容引用
from ..device import CaptureError, Device
from ..health import LoadingWatch, is_network_or_internal_error, loading_screen
from ..log import LOG
from ..params import parse_cfg, parse_node_param
from ..recover import recover_task
from ..stop import check_stop, sleep
from . import busy_action

TAG = "Date"

# ---------------------------------------------------------------- 界面坐标
CONFIRM_WORDS = ("是否与所选学员进行约会", "进行约会", "跳过剧情")
CHOOSE_WORDS = ("请选择想要约会的角色",)
CHOOSE_BUTTONS = ((490, 647), (875, 647))
CONFIRM_OK = (760, 545)
CONFIRM_CANCEL = (530, 545)
BLOCK_WORDS = ("好感度已达上限", "无法继续提升", "预约中", "今日已约会", "已约会")

STORY_BTN = (1235, 38)            # 剧情右上（开 / 关控制条）
STORY_FAST = (833, 42)            # 控制条「快进」
STORY_ADVANCE = (640, 400)        # 点画面推进
OPTION_SKIP = ("跳过", "自动", "记录", "设置", "隐藏", "关闭", "SKIP", "AUTO", "LOG", "全屏")

SETTLE_WORDS = ("LEVEL UP", "好感度")

REMAIN_RE = re.compile(r"剩余次数\s*[:：]?\s*(\d+)")
FRACTION_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
DIGIT_RE = re.compile(r"(\d+)")


@dataclass(frozen=True)
class VisitTarget:
    campus: str
    point: tuple[int, int]
    character_name: str = ""


def parse_remaining(texts) -> Optional[int]:
    """读剩余次数：列表页「今日剩余次数 0/5」、确认弹窗「剩余次数 0」都认。"""
    items = [((text or "").replace(" ", ""), box) for text, box in texts]

    for text, _box in items:
        match = REMAIN_RE.search(text)
        if match:
            return int(match.group(1))

    for text, box in items:
        if "次数" not in text:
            continue
        for other, box2 in items:
            if other == text and box2 is box:
                continue
            if abs(box2.y - box.y) > 40 or box2.x < box.x:
                continue
            match = FRACTION_RE.search(other) or DIGIT_RE.search(other)
            if match:
                return int(match.group(1))

    for text, box in items:
        if box.y > 200:
            continue
        match = FRACTION_RE.search(text)
        if match and int(match.group(2)) == 5:
            return int(match.group(1))
    return None


class VisitResult(Enum):
    MISS = auto()
    SKIP = auto()
    ZERO = auto()
    STORY = auto()
    WAIT = auto()
    SETTLE = auto()
    DONE = auto()
    RECOVER = auto()


def _parse_characters(raw) -> list[str]:
    """解析角色配置列表或逗号分隔字符串（保序、去空、最多 5 个）。"""
    if not raw:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        for part in str(item or "").replace("，", ",").split(","):
            cleaned = part.strip()
            if cleaned:
                out.append(cleaned)
    return out[:5]


class DateRunner:
    def __init__(
        self,
        game: Device,
        times: int = 5,
        character: str = "",
        characters: Optional[Iterable[str]] = None,
        seed: Optional[int] = None,
        selfcheck: bool = False,
    ) -> None:
        self.g = game
        self.log = LOG.tagged(TAG)
        self.school = DateSchool(game, self.log)
        self.limit = max(1, min(5, times))
        chars = _parse_characters(list(characters) if characters is not None else [])
        for single in _parse_characters(character):
            if single not in chars and len(chars) < 5:
                chars.append(single)
        self.characters: list[str] = chars
        self.rng = random.Random(seed) if seed is not None else random
        self.selfcheck = selfcheck
        self.visits = self.plan_visits()
        self.visit_result: VisitResult | None = None
        self.visit_name = ""
        self.story_loading = LoadingWatch()
        self.story_rounds = 0
        self.finished = False
        self.done: list[str] = []
        self.visited: list[tuple[str, tuple[int, int]]] = []
        self.no_remain = False                  # 确认弹窗里读到「剩余次数 0」→ 整体收尾

    @property
    def character(self) -> str:
        return self.characters[0] if self.characters else ""

    # ---------------------------------------------------------------- 定位
    def bind(self, game: Device) -> None:
        # 每个 Maa 回调获得新的 Context，跨节点只保留任务状态。
        self.g = self.school.g = game

    def _already_visited(self, campus: str, point: tuple[int, int]) -> bool:
        return any(
            vc == campus and math.hypot(point[0] - vp[0], point[1] - vp[1]) < 24
            for vc, vp in self.visited
        )

    def _pick_choose_button(self, texts, target_name: str) -> tuple[int, int]:
        """在「请选择想要约会的角色」页面，按目标角色名称挑选对应的「约会」按钮。"""
        buttons = sorted(
            ((b.x + b.w // 2, b.y + b.h // 2) for t, b in texts if "约会" in (t or "") and b.y > 540),
            key=lambda item: item[0],
        )
        if not buttons:
            return CHOOSE_BUTTONS[0]
        if not target_name:
            return self.rng.choice(buttons)

        entry = date_vision.resolve_character_entry(target_name)
        aliases = entry.aliases if entry is not None else (target_name,)
        compact_aliases = [a.replace("·", "").replace(" ", "") for a in aliases if a]

        matched_xs: list[int] = []
        for text, box in texts:
            if box.y > 520 or box.y < 120:
                continue
            compact = (text or "").replace(" ", "").replace("·", "")
            if any(alias in compact for alias in compact_aliases):
                matched_xs.append(box.center()[0])

        if matched_xs:
            # 寻找与匹配到的角色名水平中心最近的那张卡片的「约会」按钮
            best_btn = min(
                buttons,
                key=lambda btn: min(abs(btn[0] - mx) for mx in matched_xs),
            )
            if min(abs(best_btn[0] - mx) for mx in matched_xs) <= 160:
                return best_btn

        return buttons[0]

    # ---------------------------------------------------------------- 单次约会
    def open_visit(self, target: VisitTarget | tuple[int, int], *, confirm: bool = True) -> VisitResult:
        if isinstance(target, VisitTarget):
            point = target.point
            target_name = target.character_name
        else:
            point = target
            target_name = self.character

        dismiss_date_popups(self.g, self.log)
        self.g.tap(*point, 2.0)
        texts = self.g.ocr(dismiss_popups=True)

        # ① 地图上点多头像气泡后，出「请选择想要约会的角色」
        if self.g.has(texts, *CHOOSE_WORDS):
            buttons = sorted(
                ((b.x + b.w // 2, b.y + b.h // 2) for t, b in texts if "约会" in (t or "") and b.y > 540),
                key=lambda item: item[0],
            )
            picked = self._pick_choose_button(texts, target_name)
            # 若同屏超过 3 张卡片且当前未匹配到目标角色，右滑一屏再匹配一次
            if target_name and len(buttons) >= 3 and callable(getattr(self.g, "swipe", None)):
                entry = date_vision.resolve_character_entry(target_name)
                aliases = entry.aliases if entry is not None else (target_name,)
                already_visible = any(
                    a.replace("·", "") in (t or "").replace(" ", "").replace("·", "")
                    for t, _b in texts
                    for a in aliases
                )
                if not already_visible:
                    self.g.swipe(980, 420, 320, 420, 350)
                    sleep(0.8)
                    texts = self.g.ocr(dismiss_popups=True)
                    picked = self._pick_choose_button(texts, target_name)

            self.log.inf(
                f"角色选择页（目标={target_name or '随机'}）→ 点「约会」@{picked}"
            )
            self.g.tap(*picked, 2.5)
            texts = self.g.ocr(dismiss_popups=True)

        # ② 确认弹窗（是否与所选学员进行约会）
        for _ in range(3):
            if self.g.has(texts, *CONFIRM_WORDS):
                break
            texts = self.g.ocr(dismiss_popups=True)
            sleep(1.0)
        if not self.g.has(texts, *CONFIRM_WORDS):
            return VisitResult.MISS

        if self.g.has(texts, *BLOCK_WORDS):
            self.log.inf(f"{point} 该角色今日不可约（好感度上限 / 已预约），取消")
            self.g.tap(*CONFIRM_CANCEL, 1.5)
            return VisitResult.SKIP

        remain = parse_remaining(texts)
        if not confirm or (remain is not None and remain <= 0):
            self.log.inf("剩余次数为 0（确定按钮不可点），关闭弹窗")
            self.g.tap(*CONFIRM_CANCEL, 1.5)
            return VisitResult.ZERO

        self.visit_name = self._character_name(texts) or target_name or str(point)
        self.log.inf(f"开始约会：{self.visit_name}（剩余 {remain}）")
        self.g.tap(*CONFIRM_OK, 4.0)
        self.g.tap(*STORY_BTN, 1.0)
        self.g.tap(*STORY_FAST, 1.5)
        self.story_loading = LoadingWatch()
        self.story_rounds = 0
        return VisitResult.STORY

    @staticmethod
    def _character_name(texts) -> str:
        for text, box in texts:
            content = (text or "").strip()
            if 220 < box.y < 380 and box.x < 900 and 2 <= len(content) <= 14:
                return content
        return ""

    # ---------------------------------------------------------------- 剧情
    def _options(self, texts) -> list[tuple[str, int, int]]:
        out = []
        for text, box in texts:
            content = (text or "").strip()
            if not content or len(content) > 24:
                continue
            if box.x < 600 or not (230 < box.y < 470):
                continue
            if box.x > 1150 and box.y < 400:      # 右下角 EROLABS 水印
                continue
            if len(content) <= 2:                 # 背景噪声（单个字母 / 符号）
                continue
            if any(word in content.upper() for word in (w.upper() for w in OPTION_SKIP)):
                continue
            out.append((content, box.x + box.w // 2, box.y + box.h // 2))
        out.sort(key=lambda item: item[2])
        return out

    def story_step(self) -> VisitResult:
        """推进一帧剧情，交给 Pipeline 决定等待、结算或进入恢复。"""
        if self.story_rounds >= 80:
            self.log.wrn(f"约会剧情未正常结束：{self.visit_name}")
            return VisitResult.MISS
        self.story_rounds += 1
        check_stop()
        image = self.g.shot()
        blank = self.g.is_blank(image)
        texts = [] if blank else self.g.ocr(image, dismiss_popups=True)
        if not blank and is_network_or_internal_error(texts):
            self.log.wrn("约会剧情中检测到断线 / 连接超时弹窗 → 中断并交由恢复重启")
            return VisitResult.RECOVER
        waiting = blank or loading_screen(texts)
        if self.story_loading.expired(waiting):
            self.log.wrn("约会剧情加载持续超过 25 秒 → 中断并交由恢复重启")
            return VisitResult.RECOVER
        if waiting:
            sleep(1.5)
            return VisitResult.WAIT
        if (
            (self.g.has(texts, *SETTLE_WORDS) and self.g.has(texts, "HP", "ATK", "DEF", "好感度"))
            or is_tweety_popup(texts)
            or self.g.has(texts, "区域详情", "登场学员")
        ):
            return VisitResult.SETTLE
        options = self._options(texts)
        if options:
            content, x, y = self.rng.choice(options)
            self.g.tap(x, y, 2.0)
            self.log.inf(f"剧情选项 → {content} ({x},{y})")
        else:
            if self.g.has(texts, "跳过", "自动"):
                self.g.tap(*STORY_FAST, 1.0)
            self.g.tap(*STORY_ADVANCE, 0.8)
        return VisitResult.WAIT

    def settle(self) -> None:
        # 好感度结算后可能弹出 Tweety（互动留言版或浏览版），全部清理后再记次数。
        dismiss_date_popups(self.g, self.log)
        self.done.append(self.visit_name)
        self.log.inf(f"约会完成（今日第 {len(self.done)} 次）：{self.visit_name}")

    # ---------------------------------------------------------------- 主流程
    def _build_campus_schedule(self) -> list[tuple[str, str, int]]:
        """扫描学园场景列表，生成 (校区名, 目标角色, 槽位次数上限) 调度列表。

        * 预设角色按 1~5 顺位各自占 1 次上限（同校区相邻预设角色可直接复用同一张地图）；
        * 剩余未指定名额（上限 0 = 直到当日上限）按粉心优先自动检测其他登场角色补足。
        """
        campuses = self.school.scan_campuses()
        if not campuses:
            self.log.wrn("主页未扫描到任何校区行，回退按默认校区列表顺序查找")
            preset = [(name, ch, 1) for ch in self.characters for name in CAMPUS_NAMES]
            return preset + [(name, "", 0) for name in CAMPUS_NAMES]

        if self.characters:
            schedule: list[tuple[str, str, int]] = []
            for raw_char in self.characters:
                entry = date_vision.resolve_character_entry(raw_char)
                canonical = entry.name if entry is not None else raw_char
                hits = [c for c in campuses if any(a.name == canonical for a in c.avatars)]
                hits.sort(
                    key=lambda c: (
                        any(a.has_heart and a.name == canonical for a in c.avatars),
                        len(c.avatars),
                    ),
                    reverse=True,
                )
                if hits:
                    self.log.inf(
                        f"主页检测到预设角色「{canonical}」位于：{'、'.join(c.name for c in hits)}"
                    )
                    for hc in hits:
                        schedule.append((hc.name, canonical, 1))
                else:
                    self.log.inf(
                        f"主页未检测到预设角色「{canonical}」今日登场，将由其他角色补足次数"
                    )

            others = [c for c in campuses if c.avatars]
            others.sort(key=lambda c: (c.has_heart, len(c.avatars)), reverse=True)
            schedule.extend((c.name, "", 0) for c in others)
            return schedule

        active = [c for c in campuses if c.avatars]
        active.sort(key=lambda c: (c.has_heart, len(c.avatars)), reverse=True)
        return [(c.name, "", 0) for c in active]

    def _detect_targets_on_map(self, image, target_char: str) -> list[date_vision.AvatarMatch]:
        if target_char:
            matches = date_vision.locate_character_on_map(image, target_char)
            if matches:
                return matches
            self.log.wrn(f"地图未定位到目标角色「{target_char}」头像，跳过精准匹配")
            return []
        return date_vision.detect_map_avatars(image)

    def plan_visits(self) -> Generator[VisitTarget, VisitResult | None, bool]:
        """进入学园场景 → 扫描头像 → 按预设顺位1~5匹配与地图点击 → 逐个发起约会。"""
        if not self.school.open_school():
            self.log.err("没能进入学园场景")
            return False
        texts = self.g.ocr(dismiss_popups=True)
        remaining = parse_remaining(texts)
        preset_desc = "、".join(self.characters) if self.characters else "自动（全部）"
        self.log.inf(
            f"今日剩余约会次数：{remaining if remaining is not None else '未识别'}"
            f"（本次上限 {self.limit}，预设角色：{preset_desc}）"
        )
        if remaining is not None and remaining <= 0:
            if self.selfcheck:
                self.log.inf("今天已经没有约会次数了，改为只做链路自检（不点确定）")
                self._selfcheck_zero()
            else:
                self.log.inf("今天已经没有约会次数（0/5），本任务直接收尾")
            return True
        target = min(self.limit, remaining if remaining is not None else self.limit)
        if target <= 0:
            self.log.inf("今天已经没有约会次数了")
            return True

        schedule = self._build_campus_schedule()
        current_campus = ""
        for campus_name, target_char, slot_limit in schedule:
            if len(self.done) >= target or self.no_remain:
                break
            if campus_name != current_campus:
                if current_campus:
                    self.school.back_to_school()
                    remain = parse_remaining(self.g.ocr(dismiss_popups=True))
                    if remain is not None and remain <= 0:
                        self.no_remain = True
                        break
                if not self.school.open_area(campus_name):
                    self.log.wrn(f"{campus_name} 没能打开地图，跳过")
                    current_campus = ""
                    continue
                current_campus = campus_name
                self.log.inf(
                    f"进入 {campus_name}（模式={'指定:' + target_char if target_char else '自动检测头像'}）"
                )
            elif target_char:
                self.log.inf(f"留在 {campus_name} 继续寻找下一位预设角色「{target_char}」")

            done_in_slot = 0
            for _attempt in range(8):
                check_stop()
                if len(self.done) >= target or self.no_remain:
                    break
                if slot_limit > 0 and done_in_slot >= slot_limit:
                    break
                cur_texts = self.g.ocr(dismiss_popups=True)
                if self.g.has(cur_texts, "登场学员") and not self.g.has(cur_texts, "区域详情"):
                    if not self.school.open_area(campus_name):
                        current_campus = ""
                        break

                image = self.g.shot()
                matches = [
                    m
                    for m in self._detect_targets_on_map(image, target_char)
                    if not self._already_visited(campus_name, m.point)
                ]
                if not matches:
                    break

                match = matches[0]
                self.visited.append((campus_name, match.point))
                label = target_char or match.name or "气泡角色"
                self.log.inf(
                    f"{campus_name} 定位到「{label}」@{match.point}"
                    f"（相似度 {match.score:.2f}，粉心={match.has_heart}）"
                )
                result = yield VisitTarget(campus_name, match.point, target_char or match.name)
                if result is VisitResult.ZERO:
                    self.no_remain = True
                    break
                if result is VisitResult.DONE:
                    done_in_slot += 1
                    after_texts = self.g.ocr(dismiss_popups=True)
                    remain = parse_remaining(after_texts)
                    if remain is not None and remain <= 0:
                        self.log.inf("今日约会次数已用完")
                        self.no_remain = True
                        break

        if current_campus:
            self.school.back_to_school()
        if self.no_remain:
            self.log.inf("今日约会次数已用完，结束本任务")

        self.log.inf(f"约会任务结束：完成 {len(self.done)} 次 {self.done}")
        return True

    def _selfcheck_zero(self) -> None:
        """次数为 0 时的链路自检：主页扫头像 → 进校区地图 → 识别角色位置 → 选择/确认弹窗取消（0 消耗）。"""
        schedule = self._build_campus_schedule()
        for campus_name, target_char, _slot_limit in schedule:
            if not self.school.open_area(campus_name):
                continue
            image = self.g.shot()
            matches = self._detect_targets_on_map(image, target_char)
            if not matches and target_char:
                matches = date_vision.detect_map_avatars(image)
            if not matches:
                self.school.back_to_school()
                continue
            pick = matches[0]
            self.log.inf(
                f"自检：{campus_name} 定位到「{target_char or pick.name or '角色'}」"
                f"@{pick.point}（相似度 {pick.score:.2f}）"
            )
            result = self.open_visit(
                VisitTarget(campus_name, pick.point, target_char or pick.name),
                confirm=False,
            )
            self.log.inf(f"自检结果：{campus_name} → {result.name.lower()}（zero=次数不足，正常）")
            self.school.back_to_school()
            return


_DATE_RUNS: dict[int, DateRunner] = {}


@busy_action("DateRun")
class DateRun(CustomAction):
    """学园约会入口。参数：times（次数）/ characters（顺位角色 1~5）/ seed（随机种子）。"""

    @staticmethod
    def _node_characters(context: Context) -> list[str]:
        chars: list[str] = []
        for idx in range(1, 6):
            node_name = f"Date_Character_{idx}"
            try:
                param = parse_node_param(context.get_node_data(node_name))
                val = str(param.get("character", "") or "").strip()
                if val:
                    chars.append(val)
            except (AttributeError, RuntimeError) as exc:
                LOG.tagged(TAG).wrn(f"读取 {node_name} 配置失败：{exc!r}")
        if not chars:
            try:
                legacy = str(parse_node_param(context.get_node_data("Date_Character")).get("character", "") or "").strip()
                if legacy:
                    chars.append(legacy)
            except (AttributeError, RuntimeError):
                pass
        return chars

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        cfg = parse_cfg(argv)
        settings = env.Settings.load()
        times = int(cfg.get("times", 5) or 5)
        characters = (
            _parse_characters(cfg.get("characters"))
            or _parse_characters(cfg.get("character"))
            or self._node_characters(context)
            or _parse_characters(settings.date_character)
        )
        seed = cfg.get("seed")
        seed = int(seed) if seed not in (None, "") else None
        selfcheck = bool(cfg.get("selfcheck", False))
        task_id = argv.task_detail.task_id
        _DATE_RUNS.pop(task_id, None)
        game = Device(context)
        if not recover_task(game, timeout=150):
            LOG.tagged(TAG).err("未能回到主界面")
            return False
        if len(_DATE_RUNS) >= 32:
            _DATE_RUNS.pop(next(iter(_DATE_RUNS)))
        _DATE_RUNS[task_id] = DateRunner(
            game, times=times, characters=characters, seed=seed, selfcheck=selfcheck
        )
        return True


class _DateAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        task_id = argv.task_detail.task_id
        runner = _DATE_RUNS.get(task_id)
        if runner is None:
            return False
        success = False
        try:
            runner.bind(Device(context))
            success = self.advance(runner, context)
            return success
        except CaptureError as exc:
            LOG.tagged(TAG).wrn(f"学园约会截图失败：{exc!r} → 交由 Resume_Date 重连")
            return False
        finally:
            if runner.finished or not success:
                _DATE_RUNS.pop(task_id, None)


@busy_action("DateVisit")
class DateVisit(_DateAction):
    def advance(self, runner: DateRunner, context: Context) -> bool:
        try:
            target = runner.visits.send(runner.visit_result)
        except StopIteration as completed:
            runner.finished = True
            return bool(completed.value) and context.set_anchor("Date_Finish", "Date_Finish")
        runner.visit_result = runner.open_visit(target)
        target_node = "Date_Story" if runner.visit_result is VisitResult.STORY else "Date_Visit"
        return context.set_anchor("Date_Finish", target_node)


@busy_action("DateStory")
class DateStory(_DateAction):
    def advance(self, runner: DateRunner, context: Context) -> bool:
        result = runner.story_step()
        if result is VisitResult.RECOVER:
            return False
        if result is VisitResult.WAIT:
            return context.set_anchor("Date_Settle", "Date_Story")
        runner.visit_result = result
        if result is VisitResult.SETTLE:
            return context.set_anchor("Date_Settle", "Date_Settle")
        return context.set_anchor("Date_Settle", "Date_Visit")


@busy_action("DateSettle")
class DateSettle(_DateAction):
    def advance(self, runner: DateRunner, context: Context) -> bool:
        if runner.visit_result is VisitResult.DONE:
            return True
        if runner.visit_result is not VisitResult.SETTLE:
            return False
        runner.settle()
        runner.visit_result = VisitResult.DONE
        return True
