"""主线每轮的页面核验、返回列表与剧情控制。有限次数由 Quest_Round.max_hit 控制，无限模式直接进入下一轮。"""
import time

import numpy as np
from maa.custom_action import CustomAction

from .. import state
from ..device import Device
from ..diagnostics import save_frame
from ..health import LoadingWatch, check_frame_health, is_network_or_internal_error, loading_screen
from ..home import close_blocker
from ..log import LOG
from ..params import parse_cfg
from ..quest import level_page, detail_page, prep_page, story_page, story_choices, stage_id, stage_advances, stage_node
from ..sim import detect_battle_result
from ..spending import spend_record
from ..stop import check_stop, sleep
from . import busy_action

class _BoundedDict(dict):
    """按插入顺序淘汰最旧键的有界字典，防止 task_id 状态无限增长。"""

    def __init__(self, maxlen: int = 64) -> None:
        super().__init__()
        self._maxlen = maxlen

    def __setitem__(self, key, value) -> None:
        if key in self:
            del self[key]
        super().__setitem__(key, value)
        while len(self) > self._maxlen:
            self.pop(next(iter(self)), None)

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]


STORY_UNKNOWN = _BoundedDict()
STORY_LOADING = _BoundedDict()
STORY_STATIC_SINCE = _BoundedDict()
STORY_LAST_THUMB = _BoundedDict()
STORY_TRIED_SKIP = _BoundedDict()
QUEST_TARGET = _BoundedDict()
QUEST_REFRESH_RETRIES = _BoundedDict()
QUEST_SELECTED = _BoundedDict()


def quest_finish_without_sortie(context) -> bool:
    return (context.set_anchor("Quest_BattleEnd", "Quest_Finish")
            and context.set_anchor("Quest_BattleSkip", "Quest_BattlePrep_NoSkip"))

STORY_FREEZE_SKIP_TRY = 5.0
STORY_FREEZE_TIMEOUT = 12.0
STORY_UNKNOWN_LIMIT = 12


def _frame_thumb(image):
    if isinstance(image, np.ndarray) and image.ndim == 3 and image.size:
        return image[::16, ::16, :3].astype(np.int16)
    return None


def _clear_story_freeze(task) -> None:
    STORY_UNKNOWN[task] = 0
    STORY_STATIC_SINCE.pop(task, None)
    STORY_LAST_THUMB.pop(task, None)
    STORY_TRIED_SKIP.pop(task, None)


def frame(game):
    image = game.shot()
    texts = game.ocr(image, dismiss_popups=False)
    return image, texts


@busy_action("QuestRefreshMain")
class QuestRefreshMain(CustomAction):
    def run(self, context, argv):
        game = Device(context)
        confirmed = 0
        phase = parse_cfg(argv).get('phase', 'level')
        task = argv.task_detail.task_id
        stale = 0
        loading = LoadingWatch()
        for _ in range(18):
            check_stop()
            image, texts = frame(game)
            if close_blocker(game, image, texts):
                confirmed = 0
                loading.expired(False)
                continue
            health = check_frame_health(game, image, texts, loading)
            if health == "error":
                LOG.wrn('Quest', '主线切换时检测到断线 / 错误弹窗 → 交由恢复重启')
                return False
            if health == "loading_timeout":
                LOG.wrn('Quest', '主线切换时加载超时 → 交由恢复重启')
                return False
            if health == "loading":
                sleep(1.5)
                continue
            if level_page(texts):
                confirmed += 1
                if confirmed >= 2:
                    LOG.inf('Quest', '已确认关卡列表')
                    return phase != 'round' or context.set_anchor('Quest_OnLevelPage', 'Quest_OnLevelPage')
                sleep(.5)
                continue
            confirmed = 0
            if detail_page(texts) and phase in ('round', 'after'):
                current = stage_id(texts)
                previous = QUEST_TARGET.get(task)
                if phase == 'round' or stage_advances(current, previous):
                    if phase == 'after' and QUEST_SELECTED.get(task) != current:
                        node = stage_node(texts, current)
                        if node is not None:
                            LOG.inf('Quest', f'页内选中下一关节点 {current}，刷新关卡信息')
                            game.tap(node.center()[0], node.y - 25, 1)
                            QUEST_SELECTED[task] = current
                            continue
                    LOG.inf('Quest', f'主线页已就绪 {current or "关卡号未识别"}，直接继续')
                    return phase != 'round' or context.set_anchor('Quest_OnLevelPage', 'Quest_CheckType')
                stale += 1
                if stale <= 3:
                    sleep(.6)
                    continue
                LOG.wrn('Quest', f'主线页未确认已推进（当前 {current or "未识别"}），退出重进刷新')
            if detail_page(texts) or prep_page(texts):
                LOG.inf('Quest', '离开主线页面 → 左上返回')
                game.back(1.5)
            elif game.on_main_page(texts):
                LOG.inf('Quest', '首页 → 底部关卡页')
                game.tap(755, 668, 1.5)
            else:
                LOG.err('Quest', f'不能确认主线/关卡列表，不盲点菜单：{game.texts(texts)}')
                sleep(.8)
        return False


@busy_action("QuestStart")
class QuestStart(CustomAction):
    def run(self, context, argv):
        game = Device(context)
        texts = game.ocr(dismiss_popups=True)
        kind = parse_cfg(argv).get('kind', 'battle')
        if kind == "go":
            record = spend_record(context, argv, "quest")
            if record.pending is not None:
                LOG.err("Quest", "Quest_BattlePrep 上次出击未确认，暂停推关")
                return False
        wanted = {'battle':'开始关卡', 'story':'播放剧情', 'go':'出击'}[kind]
        valid = prep_page(texts) if kind == 'go' else detail_page(texts)
        button = next((box for text, box in texts if text.strip() == wanted and box.y >= 600), None)
        if not valid or button is None:
            LOG.err('Quest', f'当前页面不允许{wanted}，取消点击：{game.texts(texts)}')
            return False
        task = argv.task_detail.task_id
        stage = stage_id(texts, prep=kind == 'go')
        expected = QUEST_TARGET.get(task)
        if kind == 'go' and expected and stage and stage != expected:
            retry = QUEST_REFRESH_RETRIES.get((task, expected), 0) + 1
            QUEST_REFRESH_RETRIES[task, expected] = retry
            LOG.wrn('Quest', f'准备页 {stage} 与目标 {expected} 不符，刷新主线（{retry}/2）')
            if retry > 2:
                return False
            game.back(1.2)
            game.back(1.2)
            return (context.set_anchor('Quest_BattleEnd', 'Quest_ToLevel')
                    and context.set_anchor('Quest_BattleSkip', 'Quest_BattlePrep_NoSkip'))
        if kind == 'go':
            stage = stage or expected
            getter = getattr(context, "get_node_data", None)
            limit = ((getter("Quest_Round") or {}) if getter else {}).get("max_hit") or 1
            unlimited = parse_cfg(argv).get("unlimited") is True
            if record.exhausted or (not unlimited and record.count >= limit) or stage in record.completed:
                return quest_finish_without_sortie(context)
            if not stage:
                LOG.err("Quest", "Quest_BattlePrep 未确认准备页关卡号，取消出击")
                return False
            if not (context.set_anchor("Quest_BattleEnd", "Quest_BattleEnd")
                    and context.set_anchor("Quest_BattleSkip", "Quest_BattleSkip")):
                return False
            check_stop()
            record.pending = (stage, 0, None)
        QUEST_TARGET[task] = stage
        LOG.inf('Quest', f'主线 {stage or "关卡号未识别"} → {wanted}')
        game.tap(*button.center(), 4 if kind != 'go' else 6)
        return True


@busy_action("QuestSettle")
class QuestSettle(CustomAction):
    def run(self, context, argv):
        game = Device(context)
        image = game.clear_popups(game.shot())
        result, image, texts = detect_battle_result(game, context, 'Quest_ResultVictory', image=image)
        record = spend_record(context, argv, "quest")
        if result in ("win", "loss"):
            record.confirm()
            record.exhausted = result == "loss"
        if getattr(getattr(game, "settings", None), "step_shots", False):
            save_frame(image, "quest_result.png", LOG.tagged("Quest"))
        LOG.inf('Quest', f'本关战斗结算：{result}')
        wanted = '下一步' if result == 'win' else '返回主页'
        button = next((box for text, box in texts if text.strip() == wanted and box.y > 600), None)
        if button is None:
            LOG.err('Quest', f'没有识别到{wanted}，不点击再战/菜单')
            return False
        target = 'Quest_BackToList' if result == 'win' else 'Quest_Finish'
        if not context.set_anchor('Quest_BackToList', target):
            return False
        game.tap(*button.center(), 2.5)
        return True


@busy_action("QuestStoryControl")
class QuestStoryControl(CustomAction):
    def run(self, context, argv):
        game = Device(context)
        loading = LoadingWatch()
        for _ in range(12):
            image, texts = frame(game)
            if close_blocker(game, image, texts):
                loading.expired(False)
                continue
            health = check_frame_health(game, image, texts, loading)
            if health == "error":
                LOG.wrn('Quest', '剧情控制条阶段检测到断线 / 错误弹窗 → 交由恢复重启')
                return False
            if health == "loading_timeout":
                LOG.wrn('Quest', '剧情控制条阶段加载超时 → 交由恢复重启')
                return False
            if health == "loading":
                sleep(1.5)
                continue
            if prep_page(texts):
                return context.set_anchor('Quest_StoryWait', 'Quest_TeamSetup')
            if story_page(image, texts):
                STORY_UNKNOWN[argv.task_detail.task_id] = 0
                if sum(game.has(texts, word) for word in ('跳过', '自动', '记录', '隐藏')) < 2:
                    LOG.inf('Quest', '确认剧情画面 → 打开剧情控制条')
                    game.tap(1250, 38, 1)
                    image, texts = frame(game)
                if not story_page(image, texts):
                    LOG.err('Quest', '打开控制条后画面不符，不点击加速')
                    return False
                button = next((box for text, box in texts if '跳过' in text and box.y < 150), None)
                if button:
                    game.tap(*button.center(), 1)
                else:
                    # 只在已确认的剧情控制条中使用双箭头的实测坐标。
                    game.tap(836, 42, 1)
                return context.set_anchor('Quest_StoryWait', 'Quest_StoryWait')
            sleep(.8)
        LOG.err('Quest', '未确认剧情画面，禁止点击普通页面右上菜单')
        return False


@busy_action("QuestStoryAdvance")
class QuestStoryAdvance(CustomAction):
    def run(self, context, argv):
        game = Device(context)
        image, texts = frame(game)
        task = argv.task_detail.task_id
        watch = STORY_LOADING.setdefault(task, LoadingWatch())
        blank = getattr(game, "is_blank", lambda _img: False)(image)
        if not blank and is_network_or_internal_error(texts):
            watch.expired(False)
            LOG.wrn('Quest', '剧情推进中检测到断线 / 错误弹窗 → 交由恢复重启')
            return False
        if close_blocker(game, image, texts):
            watch.expired(False)
            return True
        if watch.expired(blank or loading_screen(texts)):
            watch.expired(False)
            LOG.wrn('Quest', '剧情推进中加载持续超过 25 秒 → 交由恢复重启')
            return False
        if game.has(texts, '跳过剧情', '跳过此剧情'):
            button = next((box for text, box in texts if text.strip() in ('确定','确认','是')), None)
            if button:
                game.tap(*button.center(), 1.5)
                return True
        options = story_choices(image, texts)
        if options:
            content, box = options[0]
            LOG.inf('Quest', f'剧情选项 → {content}')
            game.tap(*box.center(), 1)
            return True
        if not story_page(image, texts):
            # 加载/淡入阶段等待；已知页面由外层识别节点分流，不能在此盲点右上菜单。
            STORY_UNKNOWN[task] = STORY_UNKNOWN.get(task, 0) + 1
            if STORY_UNKNOWN[task] >= STORY_UNKNOWN_LIMIT:
                _clear_story_freeze(task)
                state.put("force_restart_next", True)
                LOG.err('Quest', '剧情页面连续无法识别，停止等待并立即触发重启恢复')
                return False

            now = time.monotonic()
            thumb = _frame_thumb(image)
            prev = STORY_LAST_THUMB.get(task)
            if thumb is not None and prev is not None and thumb.shape == prev.shape and float(np.abs(thumb - prev).mean()) < 1.5:
                static_sec = now - STORY_STATIC_SINCE.setdefault(task, now)
                if static_sec >= STORY_FREEZE_TIMEOUT:
                    _clear_story_freeze(task)
                    state.put("force_restart_next", True)
                    LOG.err('Quest', f'剧情画面静止卡死超过 {static_sec:.0f}s，立即触发重启恢复')
                    return False
                if static_sec >= STORY_FREEZE_SKIP_TRY and not STORY_TRIED_SKIP.get(task):
                    STORY_TRIED_SKIP[task] = True
                    if hasattr(game, 'tap'):
                        LOG.wrn('Quest', f'剧情画面已静止 {static_sec:.0f}s，尝试点快进键与画面中心解除卡顿')
                        game.tap(836, 42, 0.8)
                        game.tap(640, 500, 0.6)
                        return True
            else:
                STORY_LAST_THUMB[task] = thumb
                STORY_STATIC_SINCE[task] = now
                STORY_TRIED_SKIP[task] = False
            sleep(.6)
            return True
        _clear_story_freeze(task)
        game.tap(640, 500, .6)
        return True
