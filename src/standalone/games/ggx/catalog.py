"""Independent task catalog for Muv-Luv GG X.

Covers all 13 task keys (12 regular + recover), all 44 legacy interface.json
option definitions (286 total case entries), and 4 named presets.
All live execution permissions start disabled by default.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

CATALOG_VERSION = "1"

ALLOWED_MODES_INITIAL: tuple[str, ...] = ("replay", "observe")
ALL_MODES: tuple[str, ...] = ("replay", "observe", "live")

TEAM_MODES: tuple[str, ...] = (
    "default",
    "power",
    "defense",
    "balance",
    "preset_1",
    "preset_2",
    "preset_3",
    "preset_4",
    "preset_5",
    "preset_6",
    "preset_7",
    "preset_8",
    "preset_9",
)
QUEST_DIFFICULTIES: tuple[str, ...] = ("normal", "hard")
EVENT_DIFFICULTIES: tuple[str, ...] = ("normal", "hard", "both")

REGIONS: tuple[str, ...] = (
    "",
    "server:Asia",
    "server:US",
    "world:世界01-01",
    "world:世界01-02",
    "world:世界01-03",
    "world:世界01-04",
    "world:世界01-05",
    "world:世界02-01",
    "world:世界02-02",
    "world:世界02-03",
)

RECOVER_MODES: tuple[str, ...] = ("wait", "restart")
GROUP_BRANCHES: tuple[str, ...] = ("first", "challenge", "rescue")
GROUP_DIFFICULTIES: tuple[str, ...] = ("EASY", "NORMAL", "HARD")
SIM_BRANCHES: tuple[str, ...] = ("main", "aggressive", "smart", "shy", "cute")
DAILY_CHILD_TASKS = {"sim_main": "sim", "dig_normal": "dig", "activity": "activity", "enhance": "enhance"}
DAILY_CHILDREN: tuple[str, ...] = tuple(DAILY_CHILD_TASKS)
MAZE_MATERIALS: tuple[str, ...] = ("", "勇猛", "聪慧", "害羞", "可爱", "逗趣", "机敏")
MAZE_AREAS: tuple[int, ...] = tuple(range(0, 201, 10))

DATE_CHARACTERS: tuple[str, ...] = (
    "桃园梅露",
    "芙露特·梅尔维",
    "莉莉亚·奥利恩",
    "鸣泷七彩",
    "一条白奈",
    "刘翠兰",
    "菲·德雷泽",
    "凯特·福尼尔",
    "蕾拉·詹金斯",
    "莉莉·拉瓦",
    "埃维·莱纳哈特",
    "蕾薇尔·布莱特",
    "鉴纯夏",
    "珠瀬壬姬",
    "御剑冥夜",
    "黑森萝拉",
    "朱莉·史黛西",
    "樋向心香",
    "诺埃尔·阿鲁埃",
    "塔奇雅娜·德罗兹多娃",
    "哈丽特·米尔斯",
    "罗茜·修斯",
    "米莉亚姆·海沃德",
    "朽叶拉米",
    "月之濑千佑留",
    "芙露特·梅尔维尔",
    "西耶娜",
    "阿雅·莫诺维",
    "珠濑王姬",
)


def _freeze_value(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze_value(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_value(v) for v in value)
    return value


def _thaw_value(value: Any) -> Any:
    if isinstance(value, (dict, MappingProxyType)):
        return {k: _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(v) for v in value]
    return value


@dataclass(frozen=True)
class ParamSpec:
    name: str
    kind: str  # bool | int | positive_or_infinite | enum | multi_enum | team_map | char_slots | exchange_map
    default: Any
    label_key: str
    desc_key: str = ""
    choices: tuple[Any, ...] = ()
    quick_choices: tuple[Any, ...] = ()
    min_value: int | None = None
    max_value: int | None = None
    step: int | None = None
    allow_empty: bool = False
    ordered: bool = False
    max_items: int | None = None
    sub_keys: tuple[str, ...] = ()
    disabled_sub_keys: tuple[str, ...] = ()
    risk: str = "low"  # low | medium | high
    depends_on: str = ""
    legacy_default_note: str = ""

    def default_copy(self) -> Any:
        return _thaw_value(self.default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "default": _thaw_value(self.default),
            "label_key": self.label_key,
            "desc_key": self.desc_key,
            "choices": list(self.choices),
            "quick_choices": list(self.quick_choices),
            "min_value": self.min_value,
            "max_value": self.max_value,
            "step": self.step,
            "allow_empty": self.allow_empty,
            "ordered": self.ordered,
            "max_items": self.max_items,
            "sub_keys": list(self.sub_keys),
            "disabled_sub_keys": list(self.disabled_sub_keys),
            "risk": self.risk,
            "depends_on": self.depends_on,
            "legacy_default_note": self.legacy_default_note,
        }


@dataclass(frozen=True)
class CapabilitySpec:
    key: str
    task: str
    label_key: str
    risk: str  # low | medium | high
    live_enabled: bool = False
    disabled: bool = False
    reason_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "task": self.task,
            "label_key": self.label_key,
            "risk": self.risk,
            "live_enabled": self.live_enabled,
            "disabled": self.disabled,
            "reason_key": self.reason_key,
        }


@dataclass(frozen=True)
class TaskSpec:
    key: str
    label_key: str
    desc_key: str
    group: str
    risk: str
    params: tuple[ParamSpec, ...] = ()
    allowed_modes: tuple[str, ...] = ALLOWED_MODES_INITIAL
    live_enabled: bool = False
    is_recovery: bool = False
    beta: bool = False
    spend_kind: str = ""
    legacy_entry: str = ""

    def param_map(self) -> dict[str, ParamSpec]:
        return {p.name: p for p in self.params}

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label_key": self.label_key,
            "desc_key": self.desc_key,
            "group": self.group,
            "risk": self.risk,
            "allowed_modes": list(self.allowed_modes),
            "live_enabled": self.live_enabled,
            "is_recovery": self.is_recovery,
            "beta": self.beta,
            "spend_kind": self.spend_kind,
            "legacy_entry": self.legacy_entry,
            "params": [p.to_dict() for p in self.params],
        }


@dataclass(frozen=True)
class PresetSpec:
    key: str
    label_key: str
    mode: str
    queue: tuple[Mapping[str, Any], ...]
    note_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label_key": self.label_key,
            "mode": self.mode,
            "note_key": self.note_key,
            "queue": [_thaw_value(item) for item in self.queue],
        }


@dataclass(frozen=True)
class LegacyOptionMapping:
    index: int
    legacy_name: str
    legacy_cases_count: int
    target_task: str
    target_field: str
    disposition: str  # mapped | merged | disabled
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "legacy_name": self.legacy_name,
            "legacy_cases_count": self.legacy_cases_count,
            "target_task": self.target_task,
            "target_field": self.target_field,
            "disposition": self.disposition,
            "note": self.note,
        }


@dataclass(frozen=True)
class GameCatalog:
    game_id: str
    version: str
    tasks: tuple[TaskSpec, ...]
    capabilities: tuple[CapabilitySpec, ...]
    presets: tuple[PresetSpec, ...]
    legacy_option_map: tuple[LegacyOptionMapping, ...]
    strings: Mapping[str, str]
    _task_index: Mapping[str, TaskSpec] = field(init=False, repr=False)
    _cap_index: Mapping[str, CapabilitySpec] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        t_idx: dict[str, TaskSpec] = {}
        for task in self.tasks:
            if task.key in t_idx:
                raise ValueError(f"Duplicate task key: {task.key}")
            t_idx[task.key] = task
        c_idx: dict[str, CapabilitySpec] = {}
        for cap in self.capabilities:
            if cap.key in c_idx:
                raise ValueError(f"Duplicate capability key: {cap.key}")
            c_idx[cap.key] = cap
        object.__setattr__(self, "_task_index", MappingProxyType(t_idx))
        object.__setattr__(self, "_cap_index", MappingProxyType(c_idx))

    def get_task(self, key: str) -> TaskSpec | None:
        return self._task_index.get(key)

    def get_capability(self, key: str) -> CapabilitySpec | None:
        return self._cap_index.get(key)

    def text(self, key: str, *, strings: Mapping[str, str] | None = None) -> str:
        table = self.strings if strings is None else strings
        return table.get(key, key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "game_id": self.game_id,
            "version": self.version,
            "tasks": [t.to_dict() for t in self.tasks],
            "capabilities": [c.to_dict() for c in self.capabilities],
            "presets": [p.to_dict() for p in self.presets],
            "legacy_option_map": [m.to_dict() for m in self.legacy_option_map],
            "strings": dict(self.strings),
        }


ZH_CN_STRINGS: Mapping[str, str] = MappingProxyType(
    {
        "task.launch.label": "游戏启动",
        "task.launch.desc": "冷启动游戏、处理公告、核验目标区服并进入首页",
        "task.recover.label": "断线恢复",
        "task.recover.desc": "检测异常与冻结；默认等待模式，不擅自重启",
        "task.rank.label": "排行榜领取",
        "task.rank.desc": "从关卡页进入排行榜批量领取奖励并返回首页",
        "task.dig.label": "采掘领取",
        "task.dig.desc": "领取普通采掘收益；快速采掘默认关闭且独立授权",
        "task.activity.label": "课外活动",
        "task.activity.desc": "先领取已完成奖励，再按计划发起课外活动派遣",
        "task.enhance.label": "角色强化",
        "task.enhance.desc": "仅在等级链接页执行一次一键强化并核销",
        "task.exercise.label": "战术演习",
        "task.exercise.desc": "读取剩余次数执行演习，首战完整观看",
        "task.group.label": "压制战",
        "task.group.desc": "支持前半正式制压、挑战与救援分支独立配置",
        "task.quest.label": "主线推关",
        "task.quest.desc": "按指定次数或显式无限推进主线并核对关号",
        "task.sim.label": "模拟战",
        "task.sim.desc": "按分支布局顺序执行模拟战，空选不自动补全",
        "task.daily.label": "每日一键领取",
        "task.daily.desc": "领取每日、每周与成就奖励；补做子任务默认关闭",
        "task.date.label": "学园约会（测试版）",
        "task.date.desc": "按顺位定位角色并完成约会，默认不自动替换目标",
        "task.maze.label": "迷宫探索",
        "task.maze.desc": "探索迷宫并可选商店兑换；兑换与自动升级分开授权",
        "task.event.label": "活动一条龙",
        "task.event.desc": "自动进入当前活动，检测并通关未打关卡、挑战关卡与领取活动任务奖励",
        "param.launch.region": "区服选择",
        "param.recover.mode": "恢复策略",
        "param.recover.timeout_s": "恢复超时（秒）",
        "param.dig.rapid": "快速采掘（可能消耗钻石）",
        "param.dig.times": "快速采掘次数",
        "param.dig.max_diamonds": "快速采掘钻石预算上限",
        "param.exercise.team": "演习编队",
        "param.group.branches": "压制战分支",
        "param.group.difficulty": "压制战前半战难度",
        "param.group.teams": "压制战分支编队",
        "param.quest.times": "推关次数",
        "param.quest.difficulty": "主线难度",
        "param.quest.team": "主线编队",
        "param.sim.branches": "模拟战分支",
        "param.sim.main_limit": "模拟战主分支推关次数",
        "param.sim.teams": "模拟战分支编队",
        "param.event.do_story": "自动推活动剧情关卡",
        "param.event.difficulty": "活动关卡难度",
        "param.event.do_challenge": "自动打活动挑战关卡",
        "param.event.claim_missions": "自动领取活动任务奖励",
        "param.event.team": "活动编队",
        "param.event.max_stages": "单次最多推进关卡数",
        "param.daily.allow_children": "允许补做的子任务",
        "param.date.times": "约会次数",
        "param.date.characters": "约会角色顺位（最多 5 位）",
        "param.date.allow_fallback": "指定角色缺席时允许改选其他角色",
        "param.maze.area": "迷宫起始区域",
        "param.maze.loop": "探索次数",
        "param.maze.hp_threshold": "血量阈值（%）",
        "param.maze.team": "迷宫编队",
        "param.maze.exchange": "商店每日兑换",
        "param.maze.auto_upgrade": "自动基建升级",
        "cap.dig.rapid": "快速采掘钻石消耗",
        "cap.daily.allow_children": "每日任务自动补做",
        "cap.maze.exchange.report1": "迷宫商店兑换·技能报告I",
        "cap.maze.exchange.report2": "迷宫商店兑换·技能报告II",
        "cap.maze.exchange.disk": "迷宫商店兑换·磁盘（未开放）",
        "cap.maze.exchange.unit": "迷宫商店兑换·单元（未开放）",
        "cap.maze.auto_upgrade": "迷宫基建自动升级",
        "cap.recover.restart": "恢复性重启应用",
        "cap.reason.not_accepted": "尚未完成独立版实机验收，初始实跑权限关闭",
        "cap.reason.not_open": "游戏侧或独立版尚未开放此项",
        "preset.launch_replay": "仅启动预演",
        "preset.launch_replay.note": "首次默认预演方案，不授予任何实跑权限",
        "preset.daily_harvest": "日常收菜",
        "preset.daily_harvest.note": "沿用旧 MFA 默认 8 项，快速采掘保持关闭",
        "preset.maze_farm": "刷迷宫",
        "preset.maze_farm.note": "沿用当前区域、3 次、HP 30%，兑换与升级默认关闭",
        "preset.legacy_cli_daily": "旧 CLI 兼容日常",
        "preset.legacy_cli_daily.note": "对应旧 CLI 无参数顺序，仅作具名方案",
    }
)


GGX_TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        key="launch",
        label_key="task.launch.label",
        desc_key="task.launch.desc",
        group="system",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        legacy_entry="Game_Launch",
        params=(
            ParamSpec(
                name="region",
                kind="enum",
                default="",
                label_key="param.launch.region",
                choices=REGIONS,
                risk="medium",
            ),
        ),
    ),
    TaskSpec(
        key="recover",
        label_key="task.recover.label",
        desc_key="task.recover.desc",
        group="system",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        is_recovery=True,
        legacy_entry="Game_Recover",
        params=(
            ParamSpec(
                name="mode",
                kind="enum",
                default="wait",
                label_key="param.recover.mode",
                choices=RECOVER_MODES,
                risk="high",
                legacy_default_note="旧版默认 restart；独立版默认 wait",
            ),
            ParamSpec(
                name="timeout_s",
                kind="int",
                default=180,
                label_key="param.recover.timeout_s",
                min_value=10,
                max_value=600,
                risk="low",
            ),
        ),
    ),
    TaskSpec(
        key="rank",
        label_key="task.rank.label",
        desc_key="task.rank.desc",
        group="claim",
        risk="low",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        legacy_entry="Rank_Claim",
    ),
    TaskSpec(
        key="dig",
        label_key="task.dig.label",
        desc_key="task.dig.desc",
        group="claim",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        spend_kind="dig",
        legacy_entry="Dig_Claim",
        params=(
            ParamSpec(
                name="rapid",
                kind="bool",
                default=False,
                label_key="param.dig.rapid",
                risk="high",
            ),
            ParamSpec(
                name="times",
                kind="int",
                default=3,
                label_key="param.dig.times",
                min_value=1,
                max_value=3,
                quick_choices=(1, 2, 3),
                depends_on="rapid",
                risk="high",
            ),
            ParamSpec(
                name="max_diamonds",
                kind="int",
                default=0,
                label_key="param.dig.max_diamonds",
                min_value=0,
                quick_choices=(0, 50, 100),
                depends_on="rapid",
                risk="high",
            ),
        ),
    ),
    TaskSpec(
        key="activity",
        label_key="task.activity.label",
        desc_key="task.activity.desc",
        group="daily",
        risk="low",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        legacy_entry="Activity_Do",
    ),
    TaskSpec(
        key="enhance",
        label_key="task.enhance.label",
        desc_key="task.enhance.desc",
        group="daily",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        legacy_entry="Enhance_Char",
    ),
    TaskSpec(
        key="exercise",
        label_key="task.exercise.label",
        desc_key="task.exercise.desc",
        group="battle",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        legacy_entry="Exercise_Task",
        params=(
            ParamSpec(
                name="team",
                kind="enum",
                default="default",
                label_key="param.exercise.team",
                choices=TEAM_MODES,
                risk="low",
            ),
        ),
    ),
    TaskSpec(
        key="group",
        label_key="task.group.label",
        desc_key="task.group.desc",
        group="battle",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        legacy_entry="Group_Task",
        params=(
            ParamSpec(
                name="branches",
                kind="multi_enum",
                default=("first",),
                label_key="param.group.branches",
                choices=GROUP_BRANCHES,
                allow_empty=True,
                ordered=True,
                risk="medium",
            ),
            ParamSpec(
                name="difficulty",
                kind="enum",
                default="EASY",
                label_key="param.group.difficulty",
                choices=GROUP_DIFFICULTIES,
                risk="low",
            ),
            ParamSpec(
                name="teams",
                kind="team_map",
                default=_freeze_value({b: "default" for b in GROUP_BRANCHES}),
                label_key="param.group.teams",
                choices=TEAM_MODES,
                sub_keys=GROUP_BRANCHES,
                risk="low",
            ),
        ),
    ),
    TaskSpec(
        key="quest",
        label_key="task.quest.label",
        desc_key="task.quest.desc",
        group="battle",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        spend_kind="quest",
        legacy_entry="Quest_Main",
        params=(
            ParamSpec(
                name="times",
                kind="positive_or_infinite",
                default=1,
                label_key="param.quest.times",
                quick_choices=(1, 2, 3, -1),
                risk="medium",
            ),
            ParamSpec(
                name="difficulty",
                kind="enum",
                default="normal",
                label_key="param.quest.difficulty",
                choices=QUEST_DIFFICULTIES,
                risk="low",
            ),
            ParamSpec(
                name="team",
                kind="enum",
                default="default",
                label_key="param.quest.team",
                choices=TEAM_MODES,
                risk="low",
            ),
        ),
    ),
    TaskSpec(
        key="sim",
        label_key="task.sim.label",
        desc_key="task.sim.desc",
        group="battle",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        spend_kind="sim",
        legacy_entry="Sim_Run",
        params=(
            ParamSpec(
                name="branches",
                kind="multi_enum",
                default=("main",),
                label_key="param.sim.branches",
                choices=SIM_BRANCHES,
                allow_empty=True,
                ordered=True,
                risk="medium",
            ),
            ParamSpec(
                name="main_limit",
                kind="int",
                default=1,
                label_key="param.sim.main_limit",
                min_value=1,
                max_value=20,
                quick_choices=tuple(range(1, 21)),
                risk="medium",
            ),
            ParamSpec(
                name="teams",
                kind="team_map",
                default=_freeze_value({b: "default" for b in SIM_BRANCHES}),
                label_key="param.sim.teams",
                choices=TEAM_MODES,
                sub_keys=SIM_BRANCHES,
                risk="low",
            ),
        ),
    ),
    TaskSpec(
        key="daily",
        label_key="task.daily.label",
        desc_key="task.daily.desc",
        group="claim",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        legacy_entry="Daily_ClaimAll",
        params=(
            ParamSpec(
                name="allow_children",
                kind="multi_enum",
                default=(),
                label_key="param.daily.allow_children",
                choices=DAILY_CHILDREN,
                allow_empty=True,
                ordered=True,
                risk="high",
            ),
        ),
    ),
    TaskSpec(
        key="date",
        label_key="task.date.label",
        desc_key="task.date.desc",
        group="daily",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        beta=True,
        legacy_entry="Date_Task",
        params=(
            ParamSpec(
                name="times",
                kind="int",
                default=1,
                label_key="param.date.times",
                min_value=1,
                max_value=5,
                quick_choices=(1, 2, 3, 4, 5),
                risk="medium",
                legacy_default_note="旧 CLI/MFA 默认 5 次；独立版新方案默认 1 次",
            ),
            ParamSpec(
                name="characters",
                kind="char_slots",
                default=("", "", "", "", ""),
                label_key="param.date.characters",
                choices=("", *DATE_CHARACTERS),
                max_items=5,
                allow_empty=True,
                risk="low",
            ),
            ParamSpec(
                name="allow_fallback",
                kind="bool",
                default=False,
                label_key="param.date.allow_fallback",
                risk="medium",
            ),
        ),
    ),
    TaskSpec(
        key="maze",
        label_key="task.maze.label",
        desc_key="task.maze.desc",
        group="maze",
        risk="high",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        spend_kind="maze_shop",
        legacy_entry="Maze_Task",
        params=(
            ParamSpec(
                name="area",
                kind="int",
                default=0,
                label_key="param.maze.area",
                min_value=0,
                max_value=200,
                step=1,
                quick_choices=MAZE_AREAS,
                risk="low",
            ),
            ParamSpec(
                name="loop",
                kind="positive_or_infinite",
                default=1,
                label_key="param.maze.loop",
                quick_choices=(1, 2, 3, 5, 10, 20, -1),
                risk="medium",
            ),
            ParamSpec(
                name="hp_threshold",
                kind="int",
                default=30,
                label_key="param.maze.hp_threshold",
                min_value=0,
                max_value=100,
                quick_choices=(20, 30, 50),
                risk="low",
            ),
            ParamSpec(
                name="team",
                kind="enum",
                default="default",
                label_key="param.maze.team",
                choices=TEAM_MODES,
                risk="low",
            ),
            ParamSpec(
                name="exchange",
                kind="exchange_map",
                default=_freeze_value({"report1": "", "report2": ""}),
                label_key="param.maze.exchange",
                choices=MAZE_MATERIALS,
                sub_keys=("report1", "report2"),
                disabled_sub_keys=("disk", "unit"),
                risk="high",
            ),
            ParamSpec(
                name="auto_upgrade",
                kind="bool",
                default=False,
                label_key="param.maze.auto_upgrade",
                risk="high",
            ),
        ),
    ),
    TaskSpec(
        key="event",
        label_key="task.event.label",
        desc_key="task.event.desc",
        group="battle",
        risk="medium",
        allowed_modes=("replay", "observe", "live"),
        live_enabled=True,
        spend_kind="event",
        params=(
            ParamSpec(
                name="do_story",
                kind="bool",
                default=True,
                label_key="param.event.do_story",
                risk="low",
            ),
            ParamSpec(
                name="difficulty",
                kind="enum",
                default="both",
                label_key="param.event.difficulty",
                choices=EVENT_DIFFICULTIES,
                risk="low",
            ),
            ParamSpec(
                name="do_challenge",
                kind="bool",
                default=True,
                label_key="param.event.do_challenge",
                risk="low",
            ),
            ParamSpec(
                name="claim_missions",
                kind="bool",
                default=True,
                label_key="param.event.claim_missions",
                risk="low",
            ),
            ParamSpec(
                name="team",
                kind="enum",
                default="default",
                label_key="param.event.team",
                choices=TEAM_MODES,
                risk="low",
            ),
            ParamSpec(
                name="max_stages",
                kind="int",
                default=20,
                label_key="param.event.max_stages",
                min_value=1,
                max_value=50,
                quick_choices=(5, 10, 20, 50),
                risk="medium",
            ),
        ),
    ),
)


GGX_CAPABILITIES: tuple[CapabilitySpec, ...] = (
    CapabilitySpec("dig.rapid", "dig", "cap.dig.rapid", "high", live_enabled=False, reason_key="cap.reason.not_accepted"),
    CapabilitySpec("daily.allow_children", "daily", "cap.daily.allow_children", "high", live_enabled=True),
    CapabilitySpec("maze.exchange.report1", "maze", "cap.maze.exchange.report1", "high", live_enabled=False, reason_key="cap.reason.not_accepted"),
    CapabilitySpec("maze.exchange.report2", "maze", "cap.maze.exchange.report2", "high", live_enabled=False, reason_key="cap.reason.not_accepted"),
    CapabilitySpec("maze.exchange.disk", "maze", "cap.maze.exchange.disk", "high", live_enabled=False, disabled=True, reason_key="cap.reason.not_open"),
    CapabilitySpec("maze.exchange.unit", "maze", "cap.maze.exchange.unit", "high", live_enabled=False, disabled=True, reason_key="cap.reason.not_open"),
    CapabilitySpec("maze.auto_upgrade", "maze", "cap.maze.auto_upgrade", "high", live_enabled=False, reason_key="cap.reason.not_accepted"),
    CapabilitySpec("recover.restart", "recover", "cap.recover.restart", "high", live_enabled=False, reason_key="cap.reason.not_accepted"),
)


GGX_PRESETS: tuple[PresetSpec, ...] = (
    PresetSpec(
        key="launch_replay",
        label_key="preset.launch_replay",
        mode="replay",
        note_key="preset.launch_replay.note",
        queue=(
            {"item_id": "p1", "task": "launch", "params": {"region": ""}},
        ),
    ),
    PresetSpec(
        key="daily_harvest",
        label_key="preset.daily_harvest",
        mode="replay",
        note_key="preset.daily_harvest.note",
        queue=(
            {"item_id": "p1", "task": "launch", "params": {}},
            {"item_id": "p2", "task": "dig", "params": {"rapid": False, "max_diamonds": 0}},
            {"item_id": "p3", "task": "activity", "params": {}},
            {"item_id": "p4", "task": "enhance", "params": {}},
            {"item_id": "p5", "task": "sim", "params": {"branches": ["main"], "main_limit": 1}},
            {"item_id": "p6", "task": "rank", "params": {}},
            {"item_id": "p7", "task": "group", "params": {"branches": ["first"]}},
            {"item_id": "p8", "task": "daily", "params": {"allow_children": []}},
        ),
    ),
    PresetSpec(
        key="maze_farm",
        label_key="preset.maze_farm",
        mode="replay",
        note_key="preset.maze_farm.note",
        queue=(
            {"item_id": "p1", "task": "launch", "params": {}},
            {"item_id": "p2", "task": "maze", "params": {"area": 0, "loop": 3, "hp_threshold": 30, "auto_upgrade": False}},
            {"item_id": "p3", "task": "daily", "params": {"allow_children": []}},
        ),
    ),
    PresetSpec(
        key="legacy_cli_daily",
        label_key="preset.legacy_cli_daily",
        mode="replay",
        note_key="preset.legacy_cli_daily.note",
        queue=(
            {"item_id": "p1", "task": "dig", "params": {"rapid": False, "max_diamonds": 0}},
            {"item_id": "p2", "task": "activity", "params": {}},
            {"item_id": "p3", "task": "enhance", "params": {}},
            {"item_id": "p4", "task": "sim", "params": {"branches": ["main"], "main_limit": 1}},
            {"item_id": "p5", "task": "rank", "params": {}},
            {"item_id": "p6", "task": "group", "params": {"branches": ["first"]}},
            {"item_id": "p7", "task": "date", "params": {"times": 5}},
            {"item_id": "p8", "task": "exercise", "params": {}},
            {"item_id": "p9", "task": "daily", "params": {"allow_children": []}},
        ),
    ),
)


# Exact 44 legacy options from interface.json (total legacy_cases_count == 286).
LEGACY_OPTION_MAP: tuple[LegacyOptionMapping, ...] = (
    LegacyOptionMapping(1, "压制战分支", 3, "group", "group.branches", "mapped"),
    LegacyOptionMapping(2, "压制战编队·first", 1, "group", "group.teams.first", "merged"),
    LegacyOptionMapping(3, "压制战编队方式·first", 3, "group", "group.teams.first", "merged"),
    LegacyOptionMapping(4, "压制战编队·challenge", 1, "group", "group.teams.challenge", "merged"),
    LegacyOptionMapping(5, "压制战编队方式·challenge", 3, "group", "group.teams.challenge", "merged"),
    LegacyOptionMapping(6, "压制战编队·rescue", 1, "group", "group.teams.rescue", "merged"),
    LegacyOptionMapping(7, "压制战编队方式·rescue", 3, "group", "group.teams.rescue", "merged"),
    LegacyOptionMapping(8, "压制战前半战难度", 3, "group", "group.difficulty", "mapped"),
    LegacyOptionMapping(9, "约会次数", 5, "date", "date.times", "mapped"),
    LegacyOptionMapping(10, "约会角色1", 26, "date", "date.characters[0]", "mapped"),
    LegacyOptionMapping(11, "约会角色2", 26, "date", "date.characters[1]", "mapped"),
    LegacyOptionMapping(12, "约会角色3", 26, "date", "date.characters[2]", "mapped"),
    LegacyOptionMapping(13, "约会角色4", 26, "date", "date.characters[3]", "mapped"),
    LegacyOptionMapping(14, "约会角色5", 26, "date", "date.characters[4]", "mapped"),
    LegacyOptionMapping(15, "模拟战分支", 5, "sim", "sim.branches", "mapped"),
    LegacyOptionMapping(16, "模拟战编队·main", 1, "sim", "sim.teams.main", "merged"),
    LegacyOptionMapping(17, "模拟战编队方式·main", 3, "sim", "sim.teams.main", "merged"),
    LegacyOptionMapping(18, "模拟战编队·aggressive", 1, "sim", "sim.teams.aggressive", "merged"),
    LegacyOptionMapping(19, "模拟战编队方式·aggressive", 3, "sim", "sim.teams.aggressive", "merged"),
    LegacyOptionMapping(20, "模拟战编队·smart", 1, "sim", "sim.teams.smart", "merged"),
    LegacyOptionMapping(21, "模拟战编队方式·smart", 3, "sim", "sim.teams.smart", "merged"),
    LegacyOptionMapping(22, "模拟战编队·shy", 1, "sim", "sim.teams.shy", "merged"),
    LegacyOptionMapping(23, "模拟战编队方式·shy", 3, "sim", "sim.teams.shy", "merged"),
    LegacyOptionMapping(24, "模拟战编队·cute", 1, "sim", "sim.teams.cute", "merged"),
    LegacyOptionMapping(25, "模拟战编队方式·cute", 3, "sim", "sim.teams.cute", "merged"),
    LegacyOptionMapping(26, "模拟战主分支推关次数", 20, "sim", "sim.main_limit", "mapped"),
    LegacyOptionMapping(27, "主线一键编队", 1, "quest", "quest.team", "merged"),
    LegacyOptionMapping(28, "主线配队方式", 3, "quest", "quest.team", "merged"),
    LegacyOptionMapping(29, "迷宫一键编队", 1, "maze", "maze.team", "merged"),
    LegacyOptionMapping(30, "迷宫配队方式", 3, "maze", "maze.team", "merged"),
    LegacyOptionMapping(31, "演习一键编队", 1, "exercise", "exercise.team", "merged"),
    LegacyOptionMapping(32, "演习配队方式", 3, "exercise", "exercise.team", "merged"),
    LegacyOptionMapping(33, "区服选择", 11, "launch", "launch.region", "mapped"),
    LegacyOptionMapping(34, "领取钻石采掘", 2, "dig", "dig.rapid", "mapped"),
    LegacyOptionMapping(35, "钻石采掘次数", 3, "dig", "dig.times", "mapped"),
    LegacyOptionMapping(36, "快速领取钻石预算", 3, "dig", "dig.max_diamonds", "mapped"),
    LegacyOptionMapping(37, "推关次数", 4, "quest", "quest.times", "mapped"),
    LegacyOptionMapping(38, "迷宫难度", 21, "maze", "maze.area", "mapped"),
    LegacyOptionMapping(39, "探索次数", 13, "maze", "maze.loop", "mapped"),
    LegacyOptionMapping(40, "血量阈值", 3, "maze", "maze.hp_threshold", "mapped"),
    LegacyOptionMapping(41, "每日兑换·技能报告I", 7, "maze", "maze.exchange.report1", "mapped"),
    LegacyOptionMapping(42, "每日兑换·技能报告II", 7, "maze", "maze.exchange.report2", "mapped"),
    LegacyOptionMapping(43, "每日兑换·磁盘（未开放）", 1, "maze", "maze.exchange.disk", "disabled"),
    LegacyOptionMapping(44, "每日兑换·单元（未开放）", 1, "maze", "maze.exchange.unit", "disabled"),
)


GGX_CATALOG = GameCatalog(
    game_id="ggx",
    version=CATALOG_VERSION,
    tasks=GGX_TASKS,
    capabilities=GGX_CAPABILITIES,
    presets=GGX_PRESETS,
    legacy_option_map=LEGACY_OPTION_MAP,
    strings=ZH_CN_STRINGS,
)
