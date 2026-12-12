"""迷宫探索状态机。

坐标基于 1280x720。路线列通过 SELECT 标题与蓝色光带动态定位，
可选事件按识别到的「离开」退出，避免把静态按钮位置当成当前路线。

状态机分两段：
* :meth:`MazeRun` 负责「一层一层推进」（start / floor / shop / wrap）；
* :class:`Maze` 负责单帧决策（:meth:`Maze.step`）与商店采购（:meth:`Maze.shop`）。
"""

from __future__ import annotations

from typing import Optional

from .device import Box, Device, ocr_crop
from .diagnostics import save_frame
from .log import LOG
from .health import LoadingWatch, is_network_or_internal_error, loading_screen
from . import maze_vision as vision
from .maze_navigation import BTN_START, MazeNavigation, handle_maze_support
from .maze_shop import MazeShop
from .stop import check_stop, sleep

# 固定坐标
BTN_ROUTE_CONFIRM = (1150, 662)   # 路线选择右下「路线选择」
BTN_VICTORY_NEXT = (1160, 668)    # VICTORY「下一步」
BTN_RESULT_NEXT = (1160, 675)     # SEARCH RESULTS「下一步」
BTN_SKIP = (1200, 68)             # 战斗「SKIP」
RELIC_FIRST = (287, 380)          # 遗物三选一的第一张

NEXT_WORDS = ("下一步", "继续进行", "继续前进")


class Maze:
    """推进迷宫单帧状态，导航和采购交由各自的流程。"""

    def __init__(self, game: Device, hp_threshold: int = 30,
                 exchange: Optional[dict[str, str]] = None,
                 step_shots: bool = False, team: str = "default",
                 team_setup=None, shop_spending=None) -> None:
        self.g = game
        self.hp_threshold = hp_threshold
        # 保留无效项交由商店拒绝，不能静默变成“未选兑换”。
        self.exchange = {} if exchange is None else dict(exchange)
        self.step_shots = step_shots
        self.team = (team or "default").lower()
        self.team_setup = team_setup      # 由 MazeRun 提供：走 pipeline 的 Maze_Team 节点
        self.log = LOG.tagged("Maze")
        self.shop_log = LOG.tagged("Shop")
        self.shop_spending = shop_spending
        self._loading = LoadingWatch()
        self._step_no = 0

    def reset_loading(self) -> None:
        self._loading.expired(False)

    def _navigation(self) -> MazeNavigation:
        return MazeNavigation(self.g, self.log, self.team, self.team_setup, self.shop)

    def goto_maze_home(self) -> bool:
        return self._navigation().goto_maze_home()

    def select_area(self, area: int) -> bool:
        return self._navigation().select_area(area)

    def read_home_area(self, texts=None) -> int | None:
        return self._navigation().read_home_area(texts)

    def start_explore(self) -> bool:
        return self._navigation().start_explore()

    # ---------------------------------------------------------------- 单帧决策
    def read_party_hp(self, image, texts) -> int | None:
        # 普通全屏 OCR 容易漏掉头像下方的小字，放大 HP 这一行后单独识别。
        values = vision.hp_values(texts)
        if len(values) < 5:
            enlarged_texts = ocr_crop(self.g, image, [270, 663, 525, 25], scale=4, threshold=0.2)
            if enlarged_texts:
                # 补扫可能只读出部分角色，保留全屏已识别到的低血量。
                values.extend(vision.hp_values(enlarged_texts))
        return min(values) if values else None

    def handle_optional_event(self, texts) -> str | None:
        kind = vision.optional_event(texts)
        if kind is None:
            return None
        point = vision.event_exit_point(texts)
        self.log.inf(f"道中可选事件 {kind} → 离开 {point}")
        self.g.tap(*point, 1.5)
        return kind

    def read_route_choices(self, image, texts, column):
        # 全屏 OCR 会漏掉卡片左上角的发光字体；只放大当前列补扫，
        # 让 REST 等路线不会因为识别漏字而被其它列 / 详情面板干扰。
        focused = ocr_crop(
            self.g, image,
            [column.left, 50, column.right - column.left, 535],
            scale=2, threshold=0.2,
        )
        return vision.route_choices(image, focused + list(texts), column)

    def _select_confirmed(self, column, y: int) -> bool:
        """确认 SELECT 标签落在目标行：同帧全屏 OCR + 同帧放大目标行补扫（无弹窗时仅截图 1 次）。"""
        shot = getattr(self.g, "shot", None)
        if callable(shot):
            image = shot()
            clear = getattr(self.g, "clear_popups", None)
            if callable(clear):
                image = clear(image)
                selected = self.g.ocr(image, dismiss_popups=False)
            else:
                selected = self.g.ocr(image, dismiss_popups=True)
        else:
            image = None
            selected = self.g.ocr(dismiss_popups=True)
        if any(vision.is_select_label(text)
               and column.left <= box.x + box.w // 2 <= column.right
               and abs(box.y + box.h // 2 - y) < 60
               for text, box in selected):
            return True
        if image is None or getattr(self.g, "context", None) is None:
            return False
        # 发光 SELECT 小字在全屏 OCR 中仍可能整行漏掉，直接裁剪同一帧放大补扫。
        top = max(50, y - 50)
        focused = ocr_crop(
            self.g, image,
            [column.left, top, column.right - column.left, (y + 50) - top],
            scale=3, threshold=0.2,
        )
        return any(
            vision.is_select_label(text)
            and abs(box.y + box.h / 2 - y) < 45
            for text, box in focused
        )

    def _tap_default_cards(self, column) -> bool:
        """本列一张路线名都没 OCR 出来时，按卡片带的固定纵坐标逐张试选。"""
        for y in vision.DEFAULT_CARD_Y:
            self.g.tap(column.center, y, 0.8)
            if self._select_confirmed(column, y):
                self.log.inf(f"路线名全部漏读 → 选中默认卡片 @({column.center},{y})")
                self.g.tap(*BTN_ROUTE_CONFIRM, 2.0)
                return True
        self.log.wrn("默认卡片带都没能选中，本帧不点击路线确认")
        return False

    def choose_route(self, image, texts) -> bool:
        check_stop()
        column = vision.select_column(image, texts)
        if column is None:
            self.log.wrn("未确认 SELECT 蓝色列，本帧不点击路线")
            return False
        hp = self.read_party_hp(image, texts)
        choices = self.read_route_choices(image, texts, column)
        if hp is None and len(choices) != 1:
            self.log.wrn(f"当前列 x={column.left}~{column.right}（{column.source}），队伍最低 HP 未识别，"
                         f"候选={[item.kind for item in choices]}，返回 route_wait 等待重读（不选卡、不确认路线）")
            return False
        choice = vision.choose_route(choices, hp, self.hp_threshold)
        hp_label = f"{hp}%" if hp is not None else "未知"
        self.log.inf(f"当前列 x={column.left}~{column.right}（{column.source}），最低 HP={hp_label}，"
                     f"阈值={self.hp_threshold}%，候选={[item.kind for item in choices]}")
        if hp is None and choice is not None:
            self.log.inf(f"当前列仅 1 条可选路线 {choice.kind}，忽略未识别的 HP 直接选择")
        if choice is None:
            self.log.wrn("当前 SELECT 列没有识别到可选卡片")
            # 血量已知且安全时按卡片带兜底；低血量时没有 REST 信息就不乱点。
            if hp is not None and hp > self.hp_threshold:
                return self._tap_default_cards(column)
            return False
        if hp is not None and hp <= self.hp_threshold and choice.kind != "rest":
            self.log.wrn(f"当前列没有 REST，使用本列可选路线 {choice.kind}，不点击其它列")
        # 点卡片后确认 SELECT 标签确实移动到目标行，防止点空后沿原路线出发。
        for _ in range(2):
            self.g.tap(choice.x, choice.y, 0.8)
            if self._select_confirmed(column, choice.y):
                self.log.inf(f"已选择当前列 {choice.kind} @({choice.x},{choice.y})，最低 HP={hp_label}")
                self.g.tap(*BTN_ROUTE_CONFIRM, 2.0)
                return True
        self.log.wrn("未确认目标卡片的 SELECT 标记，本帧不点击路线确认")
        return False

    def pick_relic(self) -> None:
        self.g.tap(*RELIC_FIRST, 2.5)
        self.log.inf("遗物三选一：取第一张")

    def tap_next(self, texts=None, fallback=None) -> bool:
        """点「下一步」：优先 OCR 定位，认不出才回退固定坐标。"""
        texts = texts if texts is not None else self.g.ocr(dismiss_popups=True)
        for word in NEXT_WORDS:
            box = self.g.find(texts, word)
            if box is None:
                continue
            if box.y > 690 or box.y < 40:      # 底部说明栏 / 顶部标题
                continue
            self.g.tap(*box.center(), 2.5)
            self.log.inf(f"点「{word}」@({box.center()})")
            return True
        target = fallback or BTN_VICTORY_NEXT
        self.g.tap(*target, 2.5)
        self.log.dbg(f"未识别到「下一步」，回退固定坐标 {target}")
        return False

    def step(self) -> str:
        result = self._step()
        if self._loading.expired(result == "loading"):
            self.log.wrn("加载画面持续超过 25 秒，判定卡死")
            return "stalled"
        return result

    def _step(self) -> str:
        """看一帧 → 做一件最该做的事 → 返回状态名。图像与 OCR 文字始终来自同一帧。"""
        check_stop()
        image = self.g.shot()
        if self.g.is_blank(image):
            sleep(1.2)
            return "loading"
        clear = getattr(self.g, "clear_popups", None)
        if callable(clear):
            image = clear(image)
            if self.g.is_blank(image):
                sleep(1.2)
                return "loading"
            texts = self.g.ocr(image, dismiss_popups=False)
        else:
            texts = self.g.ocr(image, dismiss_popups=True)
        if self.step_shots:
            self._step_no += 1
            self._save_shot(image, self._step_no)

        if is_network_or_internal_error(texts):
            return "network"

        on_title = getattr(self.g, "on_title", None)
        on_main = getattr(self.g, "on_main_page", None)
        if (
            self.g.has(texts, "日期已更新", "日期已变更", "日期变更", "已更新日期", "日期切换", "已跨日", "将返回标题界面")
            or (callable(on_title) and on_title(texts, image))
            or (callable(on_main) and on_main(texts))
            or self.g.has(texts, "注意事项", "年满18")
            or any(t.strip() == "公告" and b.y < 120 for t, b in texts)
        ):
            return "daily_reset"

        event = self.handle_optional_event(texts)
        if event:
            return event

        # 商店（基建）：调装页有「今日购买次数」，强化页签显示「强化倍率」
        if vision.is_shop(texts):
            return "shop"

        outcome = self._battle_step(texts) or self._exploration_step(image, texts) or self._support_step(texts)
        if outcome:
            return outcome

        if (
            loading_screen(texts)
            or len([t for t, _ in texts if t.strip()]) <= 5
            or self.g.has(texts, "BATTLE", "LOADING", "LOAD")
        ):
            sleep(2.0)
            return "loading"

        self._save_shot(image, 0, "unknown")
        return "unknown"

    def _battle_step(self, texts) -> str | None:
        if self.g.has(texts, "SEARCH RESULTS", "进行阶层"):
            self.tap_next(texts, BTN_RESULT_NEXT)
            return "result"

        if self.g.has(texts, "战斗报告", "VICTORY", "CTORY", "GTORY"):
            self.tap_next(texts, BTN_VICTORY_NEXT)
            return "victory"

        if self.g.has(texts, "TURN", "SKIP"):
            self.g.tap(*BTN_SKIP, 2.5)
            self.log.dbg("战斗中 → SKIP")
            return "battle"
        return None

    def _exploration_step(self, image, texts) -> str | None:
        if self.g.has(texts, "遗物选择"):
            self.pick_relic()
            return "relic"

        if self.g.has(texts, "中断探索"):
            return "route" if self.choose_route(image, texts) else "route_wait"

        for keyword in ("进行休息", "继续前进", "上前查看", "触碰"):
            if self.g.has(texts, keyword):
                self.g.tap_text(texts, keyword, delay=2.0)
                self.log.inf(f"事件 → {keyword}")
                return "event"

        if self.g.has(texts, "下一步"):
            self.tap_next(texts)
            return "event_next"
        return None

    def _support_step(self, texts) -> str | None:
        support_state = handle_maze_support(self.g, texts, self.log, pick_support_slot=True)
        if support_state:
            return support_state

        if self.g.has(texts, "关卡准备", "一键编队"):
            self.g.tap(*BTN_START, 3.0)
            self.log.wrn("回到关卡准备页 → 重新点探索")
            return "prep"
        return None

    def _save_shot(self, image, index: int, tag: str = "") -> None:
        name = f"maze_{index:03d}{('_' + tag) if tag else ''}.png"
        save_frame(image, name, self.log)

    def run_floor(self, max_steps: int = 500) -> bool:
        """一直推进到商店（返回 True）或中断（False）。"""
        last, same = None, 0
        for _ in range(max_steps):
            check_stop()
            state = self.step()
            self.log.inf(f"界面状态: {state}")
            if state == "shop":
                return True
            if state in ("network", "stalled"):
                return False
            if state in ("loading", "prep"):
                last, same = None, 0          # 过场动画不算卡死
                continue
            if state == last:
                same += 1
                if same > 60:
                    self.log.wrn("状态长时间不变，放弃本层")
                    return False
            else:
                last, same = state, 0
        return False

    def shop(self, exchange: Optional[dict[str, str]] = None) -> bool:
        return MazeShop(self.g, self.exchange, self.shop_log, self.shop_spending).shop(exchange)
