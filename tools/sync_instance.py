#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""同步新增任务，并迁移 MFAAvalonia 实例中的压制战分支配置。

为什么需要它：
    MFAAvalonia 的任务列表不是直接读 interface.json 渲染的，
    而是用 `config/instances/*.json` 里保存的任务快照。只改 interface.json，
    旧实例里就不会出现新任务（「前端没有约会任务」就是这么来的）。

用法：
    python tools/sync_instance.py            # 同步所有实例
    python tools/sync_instance.py --dry-run  # 只看会加什么
    python tools/sync_instance.py --branches-only  # 只同步压制战分支设置
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
from muv.env import _strip_jsonc, configure_stdio_utf8  # noqa: E402

INSTANCE_DIR = ROOT / "config" / "instances"


def load_jsonc(path: Path) -> dict:
    return json.loads(_strip_jsonc(path.read_text(encoding="utf-8-sig")))


def task_stub(task: dict) -> dict:
    """按 MFA 实例文件的结构生成任务项。"""
    return {
        "name": task.get("name"),
        "label": task.get("label") or task.get("name"),
        "display_name_override": None,
        "remark": None,
        "entry": task.get("entry"),
        "default_check": bool(task.get("default_check", False)),
        "description": task.get("description") or "",
        "icon": task.get("icon"),
        "resource": None,
        "controller": None,
        "group": None,
        "doc": None,
        "repeatable": None,
        "repeat_count": None,
        "advanced": None,
        "option": [{"name": name} for name in (task.get("option") or [])],
        "pipeline_override": None,
        "ResolvedIcon": None,
        "HasIcon": False,
    }


def _queue_name(task: dict) -> str:
    return f"{task.get('name')}<|||>{task.get('entry')}"


def migrate_group_options(items: list[dict]) -> bool:
    """把旧的四项配队下拉框转换为开关和三项配队下拉框。"""
    task = next((item for item in items if item.get("name") == "压制战"), None)
    if task is None:
        return False
    changed = False
    if task.get("option") is None:
        task["option"] = []
        changed = True
    root = next((item for item in task["option"] if item.get("name") == "压制战分支"), None)
    if root is None:
        root = {"name": "压制战分支"}
        task["option"].append(root)
        changed = True
    children = root.get("sub_options") or []
    if not any(item.get("name") == "压制战前半战难度" for item in children):
        children.append({"name": "压制战前半战难度"})
        changed = True

    modes = ("power", "defense", "balance")
    for key in ("first", "challenge", "rescue"):
        name = f"压制战编队·{key}"
        mode_name = f"压制战编队方式·{key}"
        toggle = next((item for item in children if item.get("name") == name), None)
        if toggle is None:
            toggle = {"name": name}
            children.append(toggle)
        if any(item.get("name") == mode_name for item in (toggle.get("sub_options") or [])):
            continue
        mode = toggle.pop("selected_case", None)
        toggle.pop("index", None)
        enabled = mode in modes or "enabled" in (toggle.get("selected_cases") or [])
        toggle["selected_cases"] = ["enabled"] if enabled else []
        toggle["sub_options"] = [{"name": mode_name, "selected_case": mode if mode in modes else "power"}]
        changed = True
    root["sub_options"] = children
    return changed


def migrate_unified_ui(items: list[dict], tasks: list[dict]) -> bool:
    """同步任务图标、说明，并将旧的「一键配队」和「采掘次数」迁移到统一模板。"""
    changed = False
    by_name = {t.get("name"): t for t in tasks if t.get("name")}
    team_map = {
        "主线推关": ("主线一键编队", "主线配队方式"),
        "迷宫探索": ("迷宫一键编队", "迷宫配队方式"),
        "战术演习": ("演习一键编队", "演习配队方式"),
    }
    label_to_mode = {"火力": "power", "防御": "defense", "平衡": "balance"}

    for item in items:
        name = item.get("name")
        spec = by_name.get(name)
        if not spec:
            continue
        if spec.get("icon") and item.get("icon") != spec.get("icon"):
            item["icon"] = spec.get("icon")
            changed = True
        if spec.get("description") and item.get("description") != spec.get("description"):
            item["description"] = spec.get("description")
            changed = True

        opts = item.get("option")
        if name == "采掘领取" and isinstance(opts, list):
            times_opt = next((o for o in opts if o.get("name") == "钻石采掘次数"), None)
            toggle_opt = next((o for o in opts if o.get("name") == "领取钻石采掘"), None)
            if times_opt is not None and toggle_opt is not None:
                opts.remove(times_opt)
                subs = toggle_opt.get("sub_options") or []
                if not any(s.get("name") == "钻石采掘次数" for s in subs):
                    subs.append(times_opt)
                toggle_opt["sub_options"] = subs
                changed = True

        if name == "学园约会" and isinstance(opts, list):
            by_opt = {o.get("name"): o for o in opts if isinstance(o, dict) and o.get("name")}
            slot_names = [f"约会角色{i}" for i in range(1, 6)]
            if (
                "约会校区" in by_opt
                or "约会角色" in by_opt
                or any(s not in by_opt for s in slot_names)
            ):
                legacy_single = by_opt.get("约会角色") or {}
                carried = legacy_single.get("selected_case")
                if carried in ("自动（全部角色）", "自动（不指定）", "", None):
                    carried = None
                times_opt = by_opt.get("约会次数") or {"name": "约会次数"}
                new_opts = [times_opt]
                for idx, sname in enumerate(slot_names, start=1):
                    existing = by_opt.get(sname)
                    if existing is not None:
                        new_opts.append(existing)
                    else:
                        new_opts.append({
                            "name": sname,
                            "selected_case": carried if (idx == 1 and carried) else "自动（不指定）",
                        })
                item["option"] = new_opts
                changed = True

        if name in team_map and isinstance(opts, list):
            new_toggle, new_mode = team_map[name]
            legacy = next((o for o in opts if o.get("name") == "一键配队"), None)
            has_new = any(o.get("name") == new_toggle for o in opts)
            if legacy is not None and not has_new:
                raw_case = legacy.get("selected_case")
                mode = label_to_mode.get(raw_case)
                entry = {
                    "name": new_toggle,
                    "selected_cases": ["enabled"] if mode else [],
                    "sub_options": [{"name": new_mode, "selected_case": mode or "power"}],
                }
                idx = opts.index(legacy)
                opts[idx] = entry
                changed = True
            elif not has_new:
                opts.append({"name": new_toggle, "selected_cases": [], "sub_options": [{"name": new_mode}]})
                changed = True
    return changed


def sync_file(path: Path, tasks: list[dict], *, dry_run: bool = False, branches_only: bool = False) -> None:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    items = data.get("TaskItems") or []
    if branches_only:
        migrated = migrate_group_options(items)
        if migrated and not dry_run:
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak-sync"))
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{path.name}: {'将迁移' if dry_run else '已迁移'}压制战分支设置" if migrated
              else f"{path.name}: 压制战分支设置无需迁移")
        return
    group_migrated = migrate_group_options(items)
    ui_migrated = migrate_unified_ui(items, tasks)
    migrated = group_migrated or ui_migrated
    have = {item.get("name") for item in items}
    added: list[str] = []
    for task in tasks:
        name = task.get("name")
        if name and name not in have:
            items.append(task_stub(task))
            added.append(name)

    # 顺序与 interface 对齐（MFA 用实例顺序渲染）
    order = {task.get("name"): index for index, task in enumerate(tasks)}
    entry_order = {task.get("entry"): index for index, task in enumerate(tasks)}
    items.sort(key=lambda item: order.get(item.get("name"), 999))
    data["TaskItems"] = items
    data["DeletedTaskNames"] = [
        name for name in (data.get("DeletedTaskNames") or []) if name not in order
    ]

    # 同步 CurrentTasks 队列（若实例包含该字段）
    queue_added: list[str] = []
    if isinstance(data.get("CurrentTasks"), list):
        queue: list[str] = list(data["CurrentTasks"])
        have_entries = {q.split("<|||>")[-1] for q in queue if isinstance(q, str)}
        for task in tasks:
            entry = task.get("entry")
            if entry and entry not in have_entries:
                queue.append(_queue_name(task))
                queue_added.append(str(task.get("name") or entry))
        queue.sort(key=lambda q: entry_order.get(q.split("<|||>")[-1], 999))
        data["CurrentTasks"] = queue

    if dry_run:
        print(f"{path.name}: 将新增 TaskItems={added} CurrentTasks={queue_added}，迁移压制战：{migrated}")
        return

    shutil.copy2(path, path.with_suffix(path.suffix + ".bak-sync"))
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{path.name}: 新增 TaskItems={added or '无'} CurrentTasks={queue_added or '无'}，共 {len(items)} 个任务")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="同步 interface 任务到 MFA 实例")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--branches-only", action="store_true", help="只迁移已有压制战分支设置")
    parser.add_argument("--instance", default="", help="只同步指定实例 JSON（默认同步 config/instances/*.json）")
    args = parser.parse_args(argv)

    iface = load_jsonc(ROOT / "interface.json")
    tasks = iface.get("task") or []
    if not tasks:
        print("interface.json 里没有任务")
        return 1

    if args.instance:
        target = Path(args.instance)
        if not target.is_file():
            print(f"实例文件不存在：{target}")
            return 1
        files = [target]
    else:
        files = sorted(INSTANCE_DIR.glob("*.json"))
        if not files:
            print("没有实例配置（config/instances/*.json），无需同步")
            return 0

    for path in files:
        sync_file(path, tasks, dry_run=args.dry_run, branches_only=args.branches_only)
    print("重启 MFAAvalonia 后即可看到新任务")
    return 0


if __name__ == "__main__":
    configure_stdio_utf8()
    sys.exit(main())
