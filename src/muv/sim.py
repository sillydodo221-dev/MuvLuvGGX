"""模拟战分支、开放状态与前端选择；顺序与游戏入口布局一致。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Branch:
    key: str
    label: str
    roi: tuple[int, int, int, int]

    @property
    def point(self):
        x, y, w, h = self.roi
        return x + w // 2, y + h // 2

    @property
    def option_node(self):
        return "Sim_Option_" + self.key


BRANCHES = (
    Branch("main", "全属性（主分支）", (30, 145, 1220, 210)),
    Branch("aggressive", "勇猛 AGGRESSIVE（左上）", (30, 370, 600, 112)),
    Branch("smart", "聪慧 SMART（右上）", (650, 370, 600, 112)),
    Branch("shy", "害羞 SHY（左下）", (30, 498, 600, 112)),
    Branch("cute", "可爱 CUTE（右下）", (650, 498, 600, 112)),
)
BY_KEY = {branch.key: branch for branch in BRANCHES}
OPTION_NAME = "模拟战分支"
TEAM_LABELS = {"power": "火力", "defense": "防御", "balance": "平衡"}
MAIN_LIMIT_OPTION = "模拟战主分支推关次数"


def validate_main_limit(value):
    if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value)) or not 1 <= int(value) <= 20:
        raise ValueError("模拟战主分支推关次数必须为 1～20")
    return int(value)


from . import params
from .params import find_option, parse_node_param, selected_value


def resolve_main_limit(context, cfg):
    if cfg.get("force_param") or "main_limit" in cfg:
        return validate_main_limit(cfg.get("main_limit", 1))
    param = parse_node_param(context.get_node_data("Sim_Limit")) if context else {}
    task = instance_sim_task(cfg.get("instance") or "") if "main_limit" not in param else {}
    option = find_option(task.get("option", []), MAIN_LIMIT_OPTION)
    value = param.get("main_limit", selected_value(option, 1))
    return validate_main_limit(value)


def daily_remaining(texts):
    """只读取出击准备页右下角次数，避免把关卡号、战力当次数。"""
    joined = "".join(text for text, box in texts if box.x >= 900 and 580 <= box.y < 690)
    match = re.search(r"今日(?:还剩|剩余|剩下)(\d+)次", re.sub(r"\s+", "", joined))
    return int(match[1]) if match else None


def battle_result(texts):
    joined = re.sub(r"\s+", "", "".join(t.upper() for t, _ in texts))
    # 实机 DEFEAT 背景文字也可能漏读；败北结算右下的「再战」是稳定特征。
    if any(t in joined for t in ("DEFEAT", "FAILED", "LOSE", "败北", "失败", "战败", "全灭", "TIMEUP", "再战", "再次挑战")):
        return "loss"
    if any(t in joined for t in ("VICTORY", "VIGTORY", "CTORY", "胜利")):
        return "win"
    return "unknown"


def team_option(key):
    return f"模拟战编队·{key}"


def team_type_option(key):
    return f"模拟战编队方式·{key}"


def detect_battle_result(game, context, victory_node: str, texts=None, image=None, *, dismiss_popups: bool = False):
    """统一的战斗结算判定（单帧 OCR + 模板兜底），返回 (result, image, texts)。"""
    if image is None:
        image = game.shot()
    if texts is None:
        try:
            texts = game.ocr(image, dismiss_popups=dismiss_popups)
        except TypeError:
            texts = game.ocr()
    result = battle_result(texts)
    if result == "unknown" and victory_node and context is not None:
        victory = context.run_recognition(victory_node, image)
        if victory and victory.hit:
            result = "win"
    return result, image, texts


def validate_team(kind):
    aliases = {label: key for key, label in TEAM_LABELS.items()}
    kind = aliases.get(kind, kind)
    if kind not in (*TEAM_LABELS, "default"):
        raise ValueError(f"未知模拟战配队方式：{kind!r}")
    return kind


def resolve_team_settings(context, cfg):
    if cfg.get("force_param") or "teams" in cfg:
        fallback = validate_team(cfg.get("team") or "default")
        given = cfg.get("teams") or {}
        if not isinstance(given, dict) or set(given) - set(BY_KEY):
            raise ValueError("模拟战分支配队配置无效")
        return {branch.key: validate_team(given.get(branch.key, fallback)) for branch in BRANCHES}
    task = instance_sim_task(cfg.get("instance") or "")
    read = context.get_node_data if context is not None else (lambda _name: None)
    teams = {}
    for branch in BRANCHES:
        name = "Sim_Team_" + branch.key
        modes = [kind for kind in TEAM_LABELS
                 if (read(f"{name}_{kind}") or {}).get("enabled")]
        if len(modes) > 1:
            raise ValueError(f"{branch.label}只能选一种编队方式")
        if modes:
            teams[branch.key] = modes[0]
            continue
        node = read(name) or {}
        enabled = node.get("enabled", False)
        if not enabled and (read(branch.option_node) or {}).get("enabled"):
            teams[branch.key] = "default"
            continue
        param = parse_node_param(node)
        kind = param.get("type", "power")
        option = find_option(task.get("option", []), team_option(branch.key))
        if not node and option is not None:
            enabled = "enabled" in selected_value(option, [])
            kind = selected_value(find_option(option, team_type_option(branch.key)), "power")
        teams[branch.key] = validate_team(kind) if enabled else "default"
    return teams


def normalize_selection(values) -> list[str]:
    if isinstance(values, str):
        raw = values.strip()
        values = json.loads(raw) if raw.startswith("[") else ([raw] if raw else [])
    if not isinstance(values, (list, tuple)):
        raise ValueError("模拟战分支应为多选列表")
    aliases = {branch.label: branch.key for branch in BRANCHES}
    aliases.update({branch.key: branch.key for branch in BRANCHES})
    aliases.update({"ALL ATTRIBUTES": "main", "主分支": "main", "全属性": "main"})
    selected = set()
    for value in values:
        if value == "all":
            selected.update(BY_KEY)
        elif value in aliases:
            selected.add(aliases[value])
        else:
            raise ValueError(f"未知模拟战分支：{value!r}")
    return [branch.key for branch in BRANCHES if branch.key in selected]


def instance_sim_task(instance: str) -> dict:
    data = params.instance_config(instance) or {}
    return next((task for task in data.get("TaskItems") or []
                 if task.get("name") == "模拟战" or task.get("entry") == "Sim_Run"), {})


def instance_selection(instance: str = "") -> list[str] | None:
    option = find_option(instance_sim_task(instance).get("option") or [], OPTION_NAME)
    value = selected_value(option)
    return normalize_selection(value) if value is not None else None


def resolve_selection(context, cfg) -> list[str]:
    if cfg.get("force_param") or "branches" in cfg:
        return normalize_selection(cfg.get("branches", ["main"]))
    if context is not None:
        nodes = [context.get_node_data(branch.option_node) for branch in BRANCHES]
        if any(isinstance(node, dict) and "enabled" in node for node in nodes):
            return [branch.key for branch, node in zip(BRANCHES, nodes)
                    if isinstance(node, dict) and node.get("enabled")]
    selected = instance_selection(cfg.get("instance") or "")
    return selected if selected is not None else []


def on_branch_page(texts) -> bool:
    title = any("模拟战斗" in text and box.y < 80 for text, box in texts)
    # 关卡列表也有「模拟战斗 / ALL ATTRIBUTES」，必须检查下方四张入口卡。
    lower = "".join(text.upper() for text, box in texts if 350 <= box.y < 620)
    labels = sum(word in lower for word in ("AGGRESS", "SMART", "SHY", "CUTE"))
    schedules = sum("解锁" in text for text, box in texts if 350 <= box.y < 620)
    main_banner = any("ATTRIBUTES" in text.upper() and 140 <= box.y < 350 for text, box in texts)
    return title and (labels >= 2 or schedules >= 2 or (main_banner and labels >= 1))


def on_stage_page(texts) -> bool:
    return not on_branch_page(texts) and any("出击准备" in text and box.y > 600 for text, box in texts)


def party_power(texts):
    for text, box in texts:
        if 160 <= box.x < 330 and 345 <= box.y < 405:
            raw = re.sub(r"[,，\s]", "", text).replace("O", "0")
            match = re.search(r"\d+", raw)
            if match:
                return int(match.group())
    return None


def team_empty(texts):
    power = party_power(texts)
    if power is not None:
        return power == 0
    return sum("EMPTY" in text.upper() for text, box in texts if box.x < 700 and 400 < box.y < 630) >= 6


def branch_status(image, texts, branch: Branch) -> tuple[str, str]:
    x, y, w, h = branch.roi
    words = [text for text, box in texts
             if x <= box.x + box.w // 2 < x + w and y <= box.y + box.h // 2 < y + h]
    joined = re.sub(r"\s+", "", "".join(words))
    if any(word in joined for word in ("解锁", "未开放", "未开启", "将在", "开放时间")):
        return "closed", joined
    # 开放时右侧箭头发亮；锁定时整张卡与箭头变暗。OCR 漏字时也不能误点锁定卡。
    arrow = image[y + 25:y + h - 20, x + w - 45:x + w - 17, :3].astype(np.int16)
    if arrow.size:
        high, low = arrow.max(axis=2), arrow.min(axis=2)
        if ((high > 185) & (high - low > 65)).mean() >= 0.06:
            return "open", "入口箭头已点亮"
    return "unknown", "未确认开放，入口箭头未点亮"
