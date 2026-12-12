"""迷宫公共导航与外援界面处理：商店出口 / 外援选择 / 迷宫特征词。"""

import inspect
import re
from typing import Optional

from . import maze_vision as vision
from .device import Box
from .health import LoadingWatch, check_frame_health, is_network_or_internal_error, loading_screen
from .log import LOG
from .stop import check_stop, sleep, StopRequested

# 迷宫流程独有特征词（避免普通关卡结算的「战斗报告 / VICTORY / SKIP」误判）
MAZE_MARKERS = (
    "路线选择", "中断探索", "探索准备", "探索开始区域",
    "遗物选择", "探索状况", "正在编队", "进行阶层",
    "强化倍率", "今日购买次数",
)


def handle_maze_support(game, texts, log=None, pick_support_slot: bool = False) -> Optional[str]:
    """统一处理迷宫外援三连界面：外援属性 / 外援角色 / 外援编队。

    返回命中的状态名（'support' | 'support_unit' | 'team'），未命中返回 None。
    """
    info = log.inf if log is not None else (lambda msg: LOG.inf("Maze", msg))

    if game.has(texts, "请选择想要编入的外援属性", "请选择想要编入的外援类型"):
        game.tap(520, 380, 2.5)
        info("选择外援属性：勇猛")
        return "support"

    if game.has(texts, "正在编队") or game.has(texts, "一键解除") or (
        game.has(texts, "选择外援") and game.has(texts, "确定")
    ):
        if pick_support_slot:
            picked = False
            for text, box in texts:
                if "外援" in text and box.x > 650:
                    game.tap(box.x + box.w // 2, box.y - 30, 2.0)
                    info(f"选中外援角色 @({box.x},{box.y})")
                    picked = True
                    break
            if not picked:
                game.tap(740, 250, 1.5)
        game.tap(1160, 683, 2.5)
        info("外援编队 → 确定")
        return "team"

    if game.has(texts, "加入") and game.has(texts, "探索状况"):
        boxes = [b for t, b in texts if "加入" in t]
        box = sorted(boxes, key=lambda b: (b.y, b.x))[0]
        game.tap(*box.center(), 2.5)
        info("选择外援角色：第一个")
        return "support_unit"

    return None


def leave_shop(game, max_steps: int = 8) -> bool:
    for _ in range(max_steps):
        check_stop()
        texts = game.ocr(dismiss_popups=True)
        joined = "".join(vision.compact(text) for text, _ in texts)
        # 弹窗出现时仍能 OCR 到背后的商店，先处理弹窗再判断背景页面。
        # 游戏实机弹窗按钮文字为「OK」（也可能为「确定 / 确认 / 结束」），绝不掉回去狂点背后「完成」。
        if any(word in joined for word in ("确定要结束", "结束探索", "还有剩余", "剩余龙宫矿", "将被回收")):
            button = next((box for text, box in texts
                           if vision.compact(text).upper() in ("OK", "确定", "确认", "结束")
                           and box.x > 600 and 400 < box.y < 650), None)
            if button:
                LOG.inf("Shop", f"确认完成探索 @({button.center()})")
                game.tap(*button.center(), 2.0)
            else:
                LOG.inf("Shop", "确认完成探索（回退弹窗右侧确定坐标 (760, 547)）")
                game.tap(760, 547, 2.0)
            continue
        point = vision.shop_done_point(texts)
        if point:
            LOG.inf("Shop", f"商店出口 → 完成 {point}")
            game.tap(*point, 2.0)
            continue
        if game.has(texts, "探索准备", "探索开始区域") or game.on_main_page(texts):
            LOG.inf("Shop", "已确认离开商店并回到主页")
            return True
        if len([text for text, _ in texts if text.strip()]) <= 5:
            sleep(1.0)
            continue
        LOG.wrn("Shop", f"完成后仍未确认主页：{game.texts(texts)[:130]}")
        sleep(1.0)
    LOG.err("Shop", "商店完成流程未退出，不能计为探索成功")
    return False


BTN_EXPLORE_PREP = (1090, 595)    # 迷宫主页「探索准备」
BTN_START = (1165, 683)           # 关卡准备「探索」
BTN_AREA_SELECT = (1112, 163)     # 「区域选择」
BTN_AREA_CONFIRM = (760, 650)     # 区域弹窗「选择」
AREA_POPUP_WORDS = ("请选择想要开始探索的区域", "选择想要开始探索", "选择开始探索的区域")


def home_area(texts) -> Optional[int]:
    """从迷宫主页读取当前显示的区域号（无法唯一确定时返回 None）。"""
    if any(word in (text or "") for text, _ in texts for word in AREA_POPUP_WORDS):
        return None
    right_panel: set[int] = set()
    all_areas: set[int] = set()
    for text, box in texts:
        compact = (text or "").replace(" ", "")
        for match in re.finditer(r"区域(\d+)", compact):
            num = int(match.group(1))
            all_areas.add(num)
            if box.x >= 750 and 100 <= box.y <= 400:
                right_panel.add(num)
    if len(right_panel) == 1:
        return next(iter(right_panel))
    if len(right_panel) > 1:
        return None
    if len(all_areas) == 1 and any(
        kw in (text or "") for text, _ in texts for kw in ("探索准备", "探索开始区域", "区域选择")
    ):
        return next(iter(all_areas))
    if any(kw in (text or "") for text, _ in texts for kw in ("探索准备", "探索开始区域", "区域选择")):
        big_digits: set[int] = set()
        for text, box in texts:
            if box.x >= 800 and 180 <= box.y <= 330 and box.h >= 35:
                compact = (text or "").replace(" ", "").upper().replace("O", "0")
                if re.fullmatch(r"\d{1,3}", compact) and 1 <= int(compact) <= 999:
                    big_digits.add(int(compact))
        if len(big_digits) == 1:
            return next(iter(big_digits))
    return None


def _invoke_team_setup(team_setup, game) -> None:
    try:
        params = list(inspect.signature(team_setup).parameters.values())
    except (TypeError, ValueError):
        team_setup()
        return
    accepts_game = any(
        p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                   inspect.Parameter.VAR_POSITIONAL)
        for p in params
    )
    if accepts_game:
        team_setup(game)
    else:
        team_setup()


class MazeNavigation:
    def __init__(self, game, log, team, team_setup, shop):
        self.g = game
        self.log = log
        self.team = team
        self.team_setup = team_setup
        self.shop = shop

    def goto_maze_home(self) -> bool:
        """从主界面进入迷宫主页；过场 / 白屏时等待，长时间不动或断线则重启。"""
        loading = LoadingWatch()
        for i in range(24):
            check_stop()
            image = self.g.shot()
            blanking = self.g.is_blank(image)
            texts = [] if blanking else self.g.ocr(image, dismiss_popups=True)
            if not blanking and is_network_or_internal_error(texts):
                self.log.wrn("进入迷宫主页时检测到断线 / 错误弹窗 → 直接重启游戏")
                self.g.restart_game()
                loading.expired(False)
                continue
            meaningful = [t for t, _b in texts if t.strip()]
            in_load = blanking or (
                (len(meaningful) <= 3 or loading_screen(texts))
                and not self.g.on_title(texts, image)
                and not self.g.has(texts, "注意事项", "年满18", "关闭", "探索准备", "探索开始区域", "主线关卡")
            )
            if loading.expired(in_load):
                self.log.wrn("过场 / 加载画面持续超过 25 秒 → 直接重启游戏")
                self.g.restart_game()
                loading.expired(False)
                continue
            if in_load:
                sleep(1.5)
                continue

            joined = "|".join(meaningful)[:120]
            if self.g.has(texts, "日期已更新", "日期已变更", "日期变更", "已更新日期", "日期切换", "已跨日", "将返回标题界面"):
                box = self.g.find(texts, "OK", "确定", "确认", "返回标题", "关闭")
                point = box.center() if box is not None else (640, 480)
                self.log.wrn(f"跨日 / 日期更新弹窗 → 确认 @{point}")
                self.g.tap(*point, 2.5)
                continue
            if self.g.has(texts, "TOUCH", "点击开始", "TAP TO START") or self.g.title_ratio(image) > 0.30:
                self.log.inf("标题界面 → 点进入")
                self.g.title_enter(texts, delay=6.0)
                continue
            if self.g.has(texts, "注意事项", "年满18"):
                self.g.tap(640, 400, 3.0)
                continue
            if any(t.strip() == "公告" and b.y < 120 for t, b in texts):
                self.log.inf("登录公告弹窗 → 关闭")
                self.g.tap(1190, 61, 1.5)
                continue
            if self.g.has(texts, "获得了以下奖励"):
                self.log.inf("奖励确认弹窗 → 点击继续")
                self.g.tap(640, 652, 1.0)
                continue
            if self.g.has(texts, "关闭") and not self.g.has(texts, "中断探索", "调装", "探索准备"):
                self.log.inf("通用弹窗 → 关闭")
                self.g.tap_text(texts, "关闭", delay=1.2)
                continue
            if self.g.has(
                texts, "PICKUP", "精选登录奖励", "DAILY LOGIN", "LOGIN BONUS",
                "每月登录奖励", "累计登录", "每日签到", "签到奖励", "登录奖励",
                "活动登录奖励", "限时登录奖励", "连续登录奖励",
            ):
                self.log.inf("登录奖励 / 签到弹窗 → 关闭")
                self.g.tap(1235, 45, 1.5)
                continue
            if self.g.has(texts, "探索准备", "探索开始区域"):
                self.log.inf(f"已在迷宫主页（第 {i} 轮）")
                return True
            if self.g.has(texts, "主线关卡"):
                self.g.tap(1150, 215, 2.5)
                continue
            if self.g.on_main_page(texts):
                self.g.tap(755, 668, 2.0)
                continue
            if vision.optional_event(texts):
                self.log.inf("已在道中可选事件，交回探索状态机")
                return True
            # 迷宫内其它页面交回状态机
            if self.g.has(
                texts, "遗物选择", "路线选择", "中断探索", "TURN", "战斗报告",
                "SEARCH RESULTS", "购买倍率", "强化倍率", "关卡准备", "TRANSMISSION",
                "龙宫矿交换的遗物", "选择外援", "正在编队",
            ):
                self.log.inf("已在迷宫流程内，直接进入状态机")
                return True
            self.log.dbg(f"未知页面 → 返回：{joined}")
            self.g.back()
        return False

    def read_home_area(self, texts=None) -> Optional[int]:
        """读取迷宫主页当前区域号。"""
        data = texts if texts is not None else self.g.ocr(dismiss_popups=True)
        return home_area(data)

    def select_area(self, area: int) -> bool:
        """选择起始区域（难度）。area=0 表示沿用游戏内当前选择。

        自动识别列表升降序与当前可见范围，按需双向精准翻页（滑过自动反向回拉），
        选中后确认弹窗关闭并校验主页区域读数。
        """
        if not area:
            self.log.inf("区域：沿用游戏内当前选择")
            return True
        self.log.inf(f"选择区域 {area}")
        texts0 = self.g.ocr(dismiss_popups=True)
        if not self.g.has(texts0, "探索准备", "探索开始区域", "区域选择", "选择区域"):
            self.log.wrn("当前不在迷宫主页，禁止盲点区域选择按钮")
            return False
        if self.g.has(texts0, "探索准备", "探索开始区域") and home_area(texts0) == area:
            self.log.inf(f"迷宫主页已位于目标区域 {area}，无需重选")
            return True
        target = self.g.find(texts0, "区域选择", "选择区域")
        if target:
            self.g.tap(*target.center(), 1.8)
            self.log.inf(f"区域按钮 OCR 定位 @({target.x},{target.y})")
        else:
            self.g.tap(*BTN_AREA_SELECT, 1.8)
            self.log.inf(f"区域按钮用固定坐标 {BTN_AREA_SELECT}")

        popup_words = AREA_POPUP_WORDS
        list_order: Optional[int] = None  # +1: 上小下大；-1: 上大下小
        prev_nums: Optional[list[int]] = None
        prev_dir: int = 0
        same_dir_stuck = 0
        missing_checks = 0
        confirm_retries = 0

        for i in range(40):
            check_stop()
            texts = self.g.ocr(dismiss_popups=True)
            if i == 0:
                self.log.dbg(f"区域弹窗 OCR：{self.g.texts(texts)[:170]}")
            if not self.g.has(texts, *popup_words):
                self.log.wrn("区域选择弹窗未出现")
                return False

            box = self._find_area(texts, area)
            if box:
                # 列表停止惯性后再点，避免点偏到相邻区域
                sleep(0.35)
                settled = self.g.ocr(dismiss_popups=True)
                fresh = self._find_area(settled, area)
                if fresh is None or abs(fresh.y - box.y) > 6:
                    continue
                self.g.tap(*fresh.center(), 0.8)
                self.g.tap(*BTN_AREA_CONFIRM, 2.0)
                after = self.g.ocr(dismiss_popups=True)
                if self.g.has(after, *popup_words):
                    confirm_retries += 1
                    if confirm_retries < 2:
                        self.log.wrn(f"区域 {area} 确认后弹窗未关闭，重试一次")
                        continue
                    self.log.wrn(f"区域 {area} 没选中（可选档位不够或未解锁），取消并保持当前区域")
                    self.g.tap(520, 650, 1.0)
                    return False
                shown_area = home_area(after)
                if shown_area != area:
                    sleep(0.5)
                    after = self.g.ocr(dismiss_popups=True)
                    shown_area = home_area(after)
                shown = [t for t, b in after if 150 < b.y < 320 and b.x > 850 and t.strip()]
                if shown_area != area:
                    self.log.wrn(f"区域 {area} 确认后主页读数为 {shown_area}（{'|'.join(shown)[:50]}），与目标不符")
                    return False
                self.log.inf(f"已选择区域 {area}（主页读数：{'|'.join(shown)[:50]}）")
                return True

            rows = self._area_rows(texts)
            nums = [num for _y, num in rows]
            if len(rows) >= 2:
                if rows[-1][1] > rows[0][1]:
                    list_order = 1
                elif rows[-1][1] < rows[0][1]:
                    list_order = -1
            order = list_order if list_order is not None else -1

            if nums:
                lo, hi = min(nums), max(nums)
                if lo < area < hi:
                    missing_checks += 1
                    if missing_checks >= 2:
                        self.log.wrn(f"可见范围 {lo}~{hi} 内无区域 {area}（列表无此档位），取消并保持当前区域")
                        self.g.tap(520, 650, 1.0)
                        return False
                    sleep(0.5)
                    continue
                missing_checks = 0

                if area > hi:
                    # 目标比可见最大区域更大：上小下大则向上滑(+1)，上大下小则向下滑(-1)
                    direction = 1 if order == 1 else -1
                    dist = area - hi
                else:
                    # 目标比可见最小区域更小：上小下大则向下滑(-1)，上大下小则向上滑(+1)
                    direction = -1 if order == 1 else 1
                    dist = lo - area

                if prev_nums == nums and prev_dir == direction:
                    same_dir_stuck += 1
                    if same_dir_stuck >= 2:
                        self.log.wrn(f"列表已到尽头（可见 {lo}~{hi}），没有区域 {area}")
                        self.g.tap(520, 650, 1.0)
                        return False
                else:
                    same_dir_stuck = 0
                prev_nums = nums
                prev_dir = direction

                page_span = max(1, hi - lo) if len(rows) >= 2 else 5
                pages = dist / page_span
                if pages >= 2.5:
                    times = min(4, max(2, int(pages * 0.75)))
                    y_start, y_end, dur = (550, 210, 360) if direction > 0 else (210, 550, 360)
                elif pages >= 1.0:
                    times = 1
                    y_start, y_end, dur = (550, 210, 460) if direction > 0 else (210, 550, 460)
                else:
                    times = 1
                    y_start, y_end, dur = (500, 310, 460) if direction > 0 else (310, 500, 460)

                dir_label = "向下翻页" if direction > 0 else "向上翻页"
                self.log.dbg(
                    f"目标区域 {area} 不在视口（可见 {lo}~{hi}，序={order:+d}），{dir_label} ×{times}"
                )
            else:
                direction = prev_dir or 1
                times = 1
                y_start, y_end, dur = (550, 210, 460) if direction > 0 else (210, 550, 460)
                self.log.dbg("目标区域不在视口（未读出当前区域号），翻页 ×1")

            for _ in range(times):
                self.g.swipe(640, y_start, 640, y_end, dur)
            sleep(0.65)

        self.log.wrn(f"没找到区域 {area}（可选档位不够），保持当前区域")
        self.g.tap(520, 650, 1.0)
        return False

    @staticmethod
    def _area_rows(texts) -> list[tuple[int, int]]:
        """返回弹窗列表中可见的 (中心y, 区域号) 列表，按 y 从上到下排序。"""
        rows: list[tuple[int, int]] = []
        seen: set[int] = set()
        for text, box in texts:
            for m in re.finditer(r"区域\s*(\d+)", (text or "").replace(" ", "")):
                num = int(m.group(1))
                if num in seen:
                    continue
                seen.add(num)
                rows.append((box.center()[1], num))
        rows.sort(key=lambda item: item[0])
        return rows

    @staticmethod
    def _area_numbers(texts) -> list[int]:
        return [num for _y, num in MazeNavigation._area_rows(texts)]

    @staticmethod
    def _find_area(texts, area: int) -> Optional[Box]:
        """在 OCR 结果里找「区域N」（容忍空格，区域10 不会命中 区域100）。"""
        pat = re.compile(rf"区域\s*{area}(?!\d)")
        for text, box in texts:
            if pat.search((text or "").replace(" ", "")):
                return box
        return None

    def start_explore(self) -> bool:
        """迷宫主页 →（外援属性 → 外援角色 → 编队）→ 关卡准备 → 探索。"""
        loading = LoadingWatch()
        for _ in range(20):
            check_stop()
            image = self.g.shot()
            blank = self.g.is_blank(image)
            texts = [] if blank else self.g.ocr(image, dismiss_popups=True)
            health = check_frame_health(self.g, image, texts, loading)
            if health == "error":
                self.log.wrn("开始探索阶段检测到断线 / 错误弹窗")
                return False
            if health == "loading_timeout":
                self.log.wrn("开始探索阶段加载持续超过 25 秒")
                return False
            if health == "loading":
                sleep(1.5)
                continue

            if vision.optional_event(texts):
                return True
            if self.g.has(
                texts, "路线选择", "中断探索", "遗物选择", "TURN", "SKIP",
                "VICTORY", "CTORY", "战斗报告", "SEARCH RESULTS", "进行阶层",
            ):
                self.log.inf("已进入探索（路线选择 / 战斗界面）")
                return True

            if self.g.has(texts, "关卡准备", "一键编队"):
                # 关卡准备页：先一键配队（类型由界面的「一键配队」下拉决定，
                # 默认=不点任何按钮），再点「探索」
                if self.team_setup is not None:
                    try:
                        _invoke_team_setup(self.team_setup, self.g)
                    except StopRequested:
                        raise
                    except Exception as exc:
                        self.log.wrn(f"一键配队异常（继续出击）：{exc!r}")
                else:
                    try:
                        from .actions.team import apply_team

                        apply_team(self.g, self.team)
                    except StopRequested:
                        raise
                    except Exception as exc:
                        self.log.wrn(f"一键配队异常（继续出击）：{exc!r}")
                for attempt in range(4):
                    self.g.tap(*BTN_START, 3.0)
                    t3 = self.g.ocr(dismiss_popups=True)
                    if not self.g.has(t3, "关卡准备", "一键编队"):
                        self.log.inf(f"已开始探索（第 {attempt + 1} 次点击生效）")
                        return True
                self.log.wrn("探索按钮未生效")
                return False

            if handle_maze_support(self.g, texts, self.log):
                continue

            if self.g.has(texts, "调装") and self.g.has(texts, "今日购买次数"):
                self.log.inf("当前在调装商店，先购物")
                self.shop()
                return False

            if self.g.has(texts, "探索准备", "探索开始区域"):
                self.g.tap(*BTN_EXPLORE_PREP, 3.0)
                self.log.inf("点探索准备")
                continue

            self.log.dbg(f"准备阶段等待：{self.g.texts(texts)[:80]}")
            sleep(1.5)
        return False
