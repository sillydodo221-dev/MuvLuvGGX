"""读取当前任务节点及显式绑定实例的参数。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

from . import env
from .log import LOG

TAG = "Param"

AREA_RE = re.compile(r"区域\s*(\d+)")
HP_RE = re.compile(r"(-?\d+)\s*%")
LOOP_WORDS = {"无限循环": -1}

MAZE_TASK_NAME = "迷宫探索"
OPTION_AREA = "迷宫难度"
OPTION_LOOP = "探索次数"
OPTION_HP = "血量阈值"
PAGE_NAMES = ("技能报告II", "技能报告I", "磁盘", "单元")


def parse_cfg(argv) -> dict[str, Any]:
    """读取 CustomAction 参数（Maa 可能给 str 或 dict）。"""
    raw = getattr(argv, "custom_action_param", None)
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            LOG.wrn(TAG, f"custom_action_param 不是合法 JSON：{raw[:80]!r}")
            return {}
        return data if isinstance(data, dict) else {}
    if isinstance(raw, dict):
        return raw
    return {}


def page_from_option(name: str) -> Optional[str]:
    """兼容旧实例页签后缀，避免将拼错的页签当作合法前缀。"""
    if "每日兑换·" not in (name or ""):
        return None
    return name.split("每日兑换·", 1)[1].removesuffix("（未开放）").strip()


def instances_dir() -> Path:
    return env.INSTANCES_DIR


_INSTANCE_CACHE: tuple[str, int, int, Optional[dict]] = ("", -1, -1, None)


def parse_node_param(node: Optional[dict]) -> dict[str, Any]:
    """安全解析节点 dict 中的 custom_action_param（兼容 dict / JSON 字符串）。"""
    if not isinstance(node, dict):
        return {}
    raw = node.get("custom_action_param")
    if raw is None:
        action = node.get("action")
        param = action.get("param") if isinstance(action, dict) else None
        if isinstance(param, dict):
            raw = param.get("custom_action_param")
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            LOG.wrn(TAG, f"节点 custom_action_param 不是合法 JSON：{raw[:80]!r}")
            return {}
        return data if isinstance(data, dict) else {}
    return raw if isinstance(raw, dict) else {}


def find_option(data: Any, name: str) -> Optional[dict]:
    """兼容 MFA 的嵌套 sub_options（含列表及 case 名字典）。"""
    if isinstance(data, dict):
        if data.get("name") == name:
            return data
        for value in data.values():
            found = find_option(value, name)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data:
            found = find_option(value, name)
            if found is not None:
                return found
    return None


def selected_value(option: Optional[dict], default: Any = None) -> Any:
    if option is not None:
        for key in ("selected_cases", "selected_case"):
            if option.get(key) is not None:
                return option[key]
    return default


def instance_config(instance: str = "") -> Optional[dict]:
    """Read only the instance explicitly identified by the current task."""
    global _INSTANCE_CACHE
    if not instance or not re.fullmatch(r"[\w-]+", instance):
        return None
    path = instances_dir() / f"{instance}.json"
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if _INSTANCE_CACHE[:3] == key:
        return _INSTANCE_CACHE[3]
    data = env.read_json(path)
    if not isinstance(data, dict):
        return None
    _INSTANCE_CACHE = (*key, data)
    return data


def maze_params_from_instance(instance: str = "") -> Optional[dict[str, Any]]:
    """读指定实例的迷宫配置。"""
    data = instance_config(instance)
    if not data:
        return None
    for item in data.get("TaskItems") or []:
        if item.get("name") != MAZE_TASK_NAME:
            continue
        opts = {o.get("name"): o.get("selected_case") for o in (item.get("option") or [])}
        out: dict[str, Any] = {"area": 0, "loop": None, "hp_threshold": None, "exchange": {}}
        m = AREA_RE.search(str(opts.get(OPTION_AREA) or ""))
        if m:
            out["area"] = int(m.group(1))
        times = str(opts.get(OPTION_LOOP) or "")
        if times in LOOP_WORDS:
            out["loop"] = LOOP_WORDS[times]
        else:
            m2 = re.fullmatch(r"(-?\d+)\s*次?", times.strip())
            if m2:
                out["loop"] = int(m2.group(1))
            elif times:
                raise ValueError("无法识别实例探索次数")
        hp = str(opts.get(OPTION_HP) or "").strip()
        m3 = HP_RE.fullmatch(hp)
        if m3:
            out["hp_threshold"] = int(m3.group(1))
        elif hp:
            raise ValueError("无法识别实例血量阈值")
        for opt_name, case in opts.items():
            page = page_from_option(opt_name)
            if page is None:
                continue
            material = str(case or "").strip()
            if not material or material in ("不兑换", "不兑换（跳过）"):
                continue
            out["exchange"][page] = material
        validate_exchange(out["exchange"])
        return out
    return None


# 六种属性 × 技能报告
DAILY_MATERIALS = ("勇猛", "聪慧", "害羞", "可爱", "逗趣", "机敏")
EXCHANGE_NODES = (
    ("技能报告I", "Maze_Exchange_Report1"),
    ("技能报告II", "Maze_Exchange_Report2"),
)


def validate_exchange(raw: Any) -> dict[str, str]:
    """空字典代表主动跳过兑换，任何错误都不能降级为空字典。"""
    if not isinstance(raw, dict):
        raise ValueError("迷宫兑换应为页签与材料的对应表")
    for page, material in raw.items():
        if page not in PAGE_NAMES or material not in DAILY_MATERIALS:
            raise ValueError(f"无效兑换 {page}={material}，页签可选 {'、'.join(PAGE_NAMES)}，"
                             f"材料可选 {'、'.join(DAILY_MATERIALS)}")
    return dict(raw)


def maze_number(key: str, value: Any) -> int:
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        value = int(value)
    if type(value) is not int:
        raise ValueError(f"迷宫参数 {key} 必须是整数")
    if key == "loop" and value != -1 and value <= 0:
        raise ValueError("探索次数 --loop 必须是正整数或 -1（无限循环）")
    if key == "hp_threshold" and not 0 <= value <= 100:
        raise ValueError("血量阈值 --hp 必须在 0 到 100 之间")
    return value


def exchange_from_context(context) -> Optional[dict[str, str]]:
    """优先从当前任务下发的独立布尔标记节点读取兑换选项（enabled 跨进程可靠，互不覆盖）。"""
    if context is None or not hasattr(context, "get_node_data"):
        return None
    seen = False
    out: dict[str, str] = {}
    for page, prefix in EXCHANGE_NODES:
        for material in DAILY_MATERIALS:
            node = context.get_node_data(f"{prefix}_{material}")
            if not isinstance(node, dict):
                continue
            seen = True
            if node.get("enabled"):
                out[page] = material
                break
    return out if seen else None


def maze_force_override() -> dict[str, Any]:
    """调试：`MAA_MUV_MAZE_FORCE='{"loop":1,"area":10}'` 临时压过界面选项。"""
    raw = os.environ.get("MAA_MUV_MAZE_FORCE", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("MAA_MUV_MAZE_FORCE 不是合法 JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("MAA_MUV_MAZE_FORCE 必须是 JSON 对象")
    return data


def resolve_maze_params(cfg: dict, context=None) -> tuple[int, int, int, dict[str, str], str]:
    """当前任务的显式参数和独立设置节点优先。"""
    forced = bool(cfg.get("force_param"))
    saved = {} if forced else maze_params_from_instance(cfg.get("instance") or "") or {}
    source = "命令行参数" if forced else "当前任务"
    values = {}
    for key, suffix, default in (("loop", "Loop", 1), ("area", "Area", 0), ("hp_threshold", "HP", 30)):
        node = parse_node_param(context.get_node_data(f"Maze_Setting_{suffix}")) if context and not forced else {}
        value = node.get(key, cfg.get(key, saved.get(key)))
        values[key] = maze_number(key, default if value is None or value == "" else value)

    from_ctx = None if forced or "exchange" in cfg or "exchange_daily" in cfg else exchange_from_context(context)
    raw = from_ctx if from_ctx is not None else cfg.get("exchange", cfg.get("exchange_daily", saved.get("exchange", {})))
    exchange = validate_exchange(raw)
    if os.getenv("MFA_INSTANCE_ID"):
        # Discard legacy GUI choices even if a saved instance still contains them.
        exchange = {k: v for k, v in exchange.items() if k in ("技能报告I", "技能报告II")}
    force = maze_force_override()
    if force.keys() - values.keys():
        raise ValueError("MAA_MUV_MAZE_FORCE 仅支持 loop、area 和 hp_threshold")
    values.update({key: maze_number(key, force[key]) for key in values if key in force})
    if force:
        source = "环境覆盖"
    return values["loop"], values["area"], values["hp_threshold"], exchange, source
