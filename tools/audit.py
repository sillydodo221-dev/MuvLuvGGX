#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""工程静态审计：JSONC 解析 / 节点引用 / 模板图 / 自定义动作 / interface 一致性。

用法：
    python tools/audit.py            # 全量检查，只打问题
    python tools/audit.py -v         # 附带统计

退出码：0 = 全部通过；1 = 有问题。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
from muv import __version__  # noqa: E402
from muv.env import _strip_jsonc  # noqa: E402
from muv.local_assets import TEMPLATES  # noqa: E402

PIPELINE_DIR = ROOT / "resource" / "pipeline"
IMAGE_DIR = ROOT / "resource" / "image"
INTERFACE = ROOT / "interface.json"

RECOGNITIONS = {
    "DirectHit", "TemplateMatch", "FeatureMatch", "ColorMatch", "OCR",
    "NeuralNetworkClassify", "NeuralNetworkDetect", "Custom", "And", "Or",
}
ACTIONS = {
    "DoNothing", "Click", "LongPress", "Swipe", "MultiSwipe", "Key",
    "Text", "StartApp", "StopApp", "StopTask", "Command", "Custom",
    "Scroll", "Shell",
}
NODE_KEYS = {
    # 通用
    "recognition", "action", "next", "on_error", "interrupt", "timeout",
    "pre_delay", "post_delay", "pre_wait_freezes", "post_wait_freezes",
    "focus", "enabled", "max_hit", "rate_limit", "repeat", "repeat_delay",
    "repeat_times", "until", "anchor", "reduce_other_times",
    # 识别
    "roi", "roi_offset", "template", "threshold", "method", "green_mask",
    "count", "order_by", "index", "expected", "lower", "upper", "connected",
    "all", "any", "all_of", "any_of", "box_index", "inverse", "sub_name",
    "custom_recognition", "custom_recognition_param",
    # 动作
    "target", "target_offset", "target_method", "begin", "end",
    "begin_offset", "end_offset", "begin_hold", "end_hold", "duration",
    "only_hover", "contact", "pressure", "auto_up", "key", "input_text",
    "package", "cmd", "shell_timeout", "exec", "args", "detach",
    "custom_action", "custom_action_param", "dx", "dy", "swipes",
    "filename", "format", "quality",
}
REF_KEYS = ("next", "on_error", "interrupt")


def load_jsonc(path: Path):
    """解析允许 // 与 /* */ 注释的 JSON（复用 muv.env._strip_jsonc）。"""
    return json.loads(_strip_jsonc(path.read_text(encoding="utf-8-sig")))


def agent_actions():
    """从 agent 源码里抽取注册的自定义动作名（支持装饰器与直接注册两种写法）。"""
    roots = [ROOT / "src" / "muv" / "actions", ROOT / "agent"]
    names: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            src = path.read_text(encoding="utf-8", errors="ignore")
            names |= set(re.findall(r'busy_action\(\s*"([^"]+)"\s*\)', src))
            names |= set(re.findall(r'custom_action\(\s*"([^"]+)"\s*\)', src))
    return names


def recognition_nodes(node):
    """包括 And / Or 内联的子识别，不能漏掉其中的模板和引用。"""
    yield node
    for key in ("all_of", "any_of"):
        for sub in node.get(key) or []:
            if isinstance(sub, dict):
                yield from recognition_nodes(sub)


def recognition_refs(node):
    for part in recognition_nodes(node):
        for key in ("all_of", "any_of"):
            for sub in part.get(key) or []:
                if isinstance(sub, str):
                    yield sub


def load_object(path, problems):
    try:
        data = load_jsonc(path)
    except (OSError, ValueError) as exc:
        problems.append(f"[JSON] {path.name} 解析失败：{exc}")
        return {}
    if not isinstance(data, dict):
        problems.append(f"[JSON] {path.name} 顶层不是对象")
        return {}
    return data


def load_nodes(problems):
    nodes, owners = {}, {}
    for path in sorted(PIPELINE_DIR.glob("*.json")):
        for name, node in load_object(path, problems).items():
            if name.startswith("$"):
                continue
            if not isinstance(node, dict):
                problems.append(f"[节点] {path.name}:{name} 不是对象")
                continue
            if name in nodes:
                problems.append(f"[重复] 节点 {name} 同时出现在 {owners[name]} 与 {path.name}")
            nodes[name], owners[name] = node, path.name
    if not nodes:
        problems.append("[pipeline] 没有解析到任何节点")
    return nodes


def check_refs(name, node, nodes, referenced, problems):
    for key in REF_KEYS:
        refs = node.get(key)
        if refs is None:
            continue
        if not isinstance(refs, list):
            problems.append(f"[引用] {name}.{key} 不是数组")
            continue
        for ref in refs:
            if not isinstance(ref, str):
                problems.append(f"[引用] {name}.{key} 含非字符串项 {ref!r}")
                continue
            plain = re.sub(r"^(?:\[JumpBack\]|\[Anchor\])+", "", ref)
            if plain not in nodes:
                problems.append(f"[引用] {name}.{key} → 不存在的节点 {ref}")
            elif plain != name:
                referenced.add(plain)


def check_recognition(name, node, nodes, referenced, templates, problems):
    for ref in recognition_refs(node):
        if ref not in nodes:
            problems.append(f"[识别引用] {name} → 不存在的节点 {ref}")
        elif ref != name:
            referenced.add(ref)
    for part in recognition_nodes(node):
        if part.get("recognition") not in ("TemplateMatch", "FeatureMatch"):
            continue
        value = part.get("template")
        items = value if isinstance(value, list) else [value]
        for item in items or [None]:
            if not isinstance(item, str) or not item:
                problems.append(f"[模板] {name} 缺有效 template")
                continue
            path = PurePosixPath(item.replace("\\", "/"))
            if path.is_absolute() or ".." in path.parts or (path.parts and ":" in path.parts[0]):
                problems.append(f"[模板] {name} 引用无效图片路径 {item}")
            elif not (IMAGE_DIR / path).is_file() and path.as_posix() not in TEMPLATES:
                problems.append(f"[模板] {name} 引用缺失图片 {item}")
            else:
                templates.add(path.as_posix())


def check_nodes(nodes, referenced, templates, declared, problems, notes):
    for name, node in nodes.items():
        rec = node.get("recognition", "DirectHit")
        act = node.get("action", "DoNothing")
        if not isinstance(rec, str) or rec not in RECOGNITIONS:
            problems.append(f"[识别] {name} 的 recognition={rec!r} 不是合法值")
        if not isinstance(act, str) or act not in ACTIONS:
            problems.append(f"[动作] {name} 的 action={act!r} 不是合法值")
        for key in node.keys() - NODE_KEYS:
            notes.append(f"[未知字段] {name}.{key}（可能拼错或被框架忽略）")
        check_refs(name, node, nodes, referenced, problems)
        check_recognition(name, node, nodes, referenced, templates, problems)
        if act == "Custom":
            action = node.get("custom_action")
            if action:
                declared.add(action)
            else:
                problems.append(f"[动作] {name} 是 Custom 但没写 custom_action")
        if rec == "OCR" and not node.get("expected"):
            notes.append(f"[OCR] {name} 没有 expected（识别任意文本）")


def check_interface(iface, nodes, referenced, templates, declared, problems):
    entries = set()
    for task in iface.get("task", []):
        entry = task.get("entry")
        if not entry:
            problems.append(f"[interface] 任务 {task.get('name')} 没有 entry")
            continue
        if entry not in nodes:
            problems.append(f"[interface] 任务 {task.get('name')} entry={entry} 不存在")
        entries.add(entry)

    options = iface.get("option") or {}
    for opt in options.values() if isinstance(options, dict) else ():
        for case in opt.get("cases", []):
            for target, override in (case.get("pipeline_override") or {}).items():
                if target not in nodes:
                    problems.append(f"[interface] 选项覆盖了不存在的节点 {target}")
                elif not isinstance(override, dict):
                    problems.append(f"[interface] 覆盖 {target} 的内容不是对象")
                else:
                    referenced.add(target)
                    check_refs(target, override, nodes, referenced, problems)
                    # 覆盖可能只改 template 或 custom_action，识别/动作类型由原节点继承。
                    if override.keys() & {"recognition", "template", "all_of", "any_of"}:
                        check_recognition(target, {**nodes[target], **override}, nodes,
                                          referenced, templates, problems)
                    if override.get("action", nodes[target].get("action")) == "Custom":
                        action = override.get("custom_action", nodes[target].get("custom_action"))
                        if action:
                            declared.add(action)
    for preset in iface.get("preset") or []:
        for opt_name in preset.get("option", []):
            if isinstance(options, dict) and opt_name not in options:
                problems.append(f"[interface] preset 引用了不存在的选项 {opt_name}")
    return entries


def runner_entries(path: Path) -> set[str]:
    """识别调度器直接提交的固定入口，包括 OCR 和无点击 Agent 探针。"""
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    return {
        call.args[0].value
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
        and call.func.attr == "post_task" and call.args
        and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str)
    }


def find_unused(nodes, referenced, templates, notes):
    for img in sorted(IMAGE_DIR.rglob("*")):
        if img.is_file() and (rel := img.relative_to(IMAGE_DIR).as_posix()) not in templates:
            notes.append(f"[资源] 图片 {rel} 没有被任何 pipeline 引用")
    dynamic_roots = {"Guard_Watch", "_OCRScanLow", "Home_TopButton",
                     "Sim_Finish", "Sim_ResultVictory", "Quest_ResultVictory", "Quest_BattlePrep_NoSkip", "Date_Story"}
    for name in sorted(nodes.keys() - referenced - dynamic_roots):
        notes.append(f"[节点] {name} 没有入边（可能是遗留节点）")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--local-assets", action="store_true", help="同时检查运行所需的本机截图模板")
    args = ap.parse_args(argv)

    problems, notes = [], []
    referenced, templates, declared = set(), set(), set()
    nodes = load_nodes(problems)
    check_nodes(nodes, referenced, templates, declared, problems, notes)

    iface = load_object(INTERFACE, problems)
    if iface and (INTERFACE == ROOT / "interface.json" or "version" in iface):
        from muv import _FALLBACK_VERSION

        iface_ver = str(iface.get("version", "")).strip()
        iface_title = str(iface.get("title", "")).strip()
        if not iface_ver:
            problems.append("[版本] interface.json 缺少 version 字段")
        else:
            if iface_ver != __version__:
                problems.append(f"[版本] interface.json({iface_ver}) 与 muv.__version__({__version__}) 不一致")
            if INTERFACE == ROOT / "interface.json" and iface_ver != _FALLBACK_VERSION:
                problems.append(f"[版本] interface.json({iface_ver}) 与 muv._FALLBACK_VERSION({_FALLBACK_VERSION}) 不一致")
            if iface_title and f"v{iface_ver}" not in iface_title:
                problems.append(f"[版本] interface.json title({iface_title!r}) 未包含 v{iface_ver}")
            readme_path = ROOT / "README.md"
            if INTERFACE == ROOT / "interface.json" and readme_path.is_file():
                readme_text = readme_path.read_text(encoding="utf-8", errors="ignore")
                expected_zip = f"MuvLuvGGX-v{iface_ver}-windows-x64.zip"
                if f"v{iface_ver}" not in readme_text or expected_zip not in readme_text:
                    problems.append(f"[版本] README.md 未同步版本号 v{iface_ver} / {expected_zip}")
    entries = check_interface(iface, nodes, referenced, templates, declared, problems)
    if PIPELINE_DIR == ROOT / "resource" / "pipeline":
        direct = runner_entries(ROOT / "src/app/runner.py")
        for name in sorted(direct - nodes.keys()):
            problems.append(f"[调度] runner.py 直接提交了不存在的节点 {name}")
        referenced.update(direct)
    find_unused(nodes, referenced | entries, templates, notes)
    for name in sorted(templates & TEMPLATES.keys()):
        if not (IMAGE_DIR / name).is_file():
            (problems if args.local_assets else notes).append(f"[本机模板] 尚未准备 {name}")

    action_names = agent_actions()
    for name in sorted(declared - action_names):
        problems.append(f"[动作] pipeline 调用了未注册的自定义动作 {name}")
    print(f"节点 {len(nodes)} 个 / 任务入口 {len(entries)} 个 / 自定义动作 "
          f"{len(declared)} 个（已注册 {len(action_names)} 个）")
    if args.verbose:
        for note in notes:
            print("  · " + note)
    else:
        print(f"提示 {len(notes)} 条（-v 查看）")
    if problems:
        print(f"\n发现 {len(problems)} 个问题：")
        for problem in problems:
            print("  ! " + problem)
        return 1
    print("\n语法 / 引用 / 模板 / 动作 / interface：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
