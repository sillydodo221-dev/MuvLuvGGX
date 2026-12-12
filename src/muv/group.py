"""压制战前半、后半的页面和次数判定。"""

import re

import numpy as np

BRANCHES = {"first": "前半战正式制压", "challenge": "后半战发起挑战", "rescue": "后半战救援"}
TEAM_MODES = ("power", "defense", "balance")
FIRST_DIFFICULTIES = ("EASY", "NORMAL", "HARD")


def branch_teams(context):
    plan = {}
    for key in BRANCHES:
        node = context.get_node_data(f"Group_Branch_{key}") or {}
        if node.get("enabled"):
            # Agent 端读取节点时可可靠取得 enabled。每种配队用独立标记，
            # 避免自定义参数在前端覆盖或跨进程读取时丢失。
            modes = [kind for kind in TEAM_MODES
                     if (context.get_node_data(f"Group_Team_{key}_{kind}") or {}).get("enabled")]
            if len(modes) > 1:
                raise ValueError(f"{BRANCHES[key]}只能选一种编队方式")
            enabled = (context.get_node_data(f"Group_Team_{key}") or {}).get("enabled")
            plan[key] = modes[0] if modes else ("power" if enabled else "default")
    return plan


def first_difficulty(context):
    selected = [kind for kind in FIRST_DIFFICULTIES
                if (context.get_node_data(f"Group_Difficulty_{kind}") or {}).get("enabled")]
    if len(selected) > 1:
        raise ValueError("前半战只能选择一个难度")
    return selected[0] if selected else "EASY"


def difficulty_card(texts, difficulty):
    """只用弹窗内匹配的难度文字定位卡片。"""
    for text, box in texts:
        x, y = box.center()
        if 75 <= x < 1205 and 155 <= y < 605 and re.sub(r"\s+", "", text).upper() == difficulty:
            return box
    return None


def label(texts, words, region):
    left, top, right, bottom = region
    for text, box in texts:
        x, y = box.center()
        if text.strip() in words and left <= x < right and top <= y < bottom:
            return box
    return None


def remaining(texts, left, right):
    parts = sorted((box.center()[0], text) for text, box in texts
                   if left <= box.center()[0] < right and 575 <= box.center()[1] < 659)
    text = re.sub(r"\s+", "", "".join(text for _, text in parts)).replace("O", "0")
    match = re.search(r"(?:今日|每日)(?:还剩|剩余|剩下|还剩余|还剰)(\d{1,2})次", text)
    return int(match[1]) if match else None


def rescue_entries(texts):
    for text, box in texts:
        x, y = box.center()
        if 815 <= x < 1050 and 649 <= y < 720:
            match = re.search(r"(\d+)\s*件", text.replace("O", "0"))
            if match:
                return int(match[1])
    return None


def active_pink_button(image, center):
    """当前版本启用的粉色按钮明显比禁用态亮。"""
    x, y = center
    patch = image[max(y - 14, 0):y + 15, max(x - 72, 0):x + 73, :3].astype(np.int16)
    if not patch.size:
        return False
    blue, green, red = patch.transpose(2, 0, 1)
    return float(((red >= 205) & (red - green > 65) & (blue - green > 20)).mean()) > .35
