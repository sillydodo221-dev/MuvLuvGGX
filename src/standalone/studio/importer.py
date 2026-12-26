"""Read-only legacy instance JSONC importer (U09).

Reads ONLY the explicitly specified file copy. NEVER modifies the source file,
never imports legacy credentials/paths/arbitrary pipeline overrides, and always
outputs a `replay`-mode plan draft with explicit diff_report entries.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from ..contracts import SCHEMA_VERSION
from ..games.ggx.catalog import (
    DATE_CHARACTERS,
    GGX_CATALOG,
    GROUP_BRANCHES,
    MAZE_MATERIALS,
    SIM_BRANCHES,
    TEAM_MODES,
)

_ENTRY_TO_TASK: dict[str, str] = {
    "Game_Launch": "launch",
    "Game_Recover": "recover",
    "Rank_Claim": "rank",
    "Dig_Claim": "dig",
    "Activity_Do": "activity",
    "Enhance_Char": "enhance",
    "Exercise_Task": "exercise",
    "Group_Task": "group",
    "Quest_Main": "quest",
    "Sim_Run": "sim",
    "Daily_ClaimAll": "daily",
    "Date_Task": "date",
    "Maze_Task": "maze",
}

_SENSITIVE_OR_ISOLATED_KEYS = frozenset(
    {
        "adb_path",
        "serial",
        "device",
        "instance_name",
        "command",
        "update_url",
        "pipeline_override",
        "password",
        "account",
        "token",
        "secret",
    }
)


def strip_jsonc(text: str) -> str:
    """Strip // line comments, /* block comments */, and trailing commas safely."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    esc = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    no_comments = "".join(out)
    # Remove trailing commas before } or ] outside strings
    return re.sub(r",(\s*[}\]])", r"\1", no_comments)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class ImportPreview:
    ok: bool
    source_path: str
    source_sha256: str
    plan: dict[str, Any] | None = None
    pending_selection: list[str] = field(default_factory=list)
    diff_report: list[dict[str, str]] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "source_path": self.source_path,
            "source_sha256": self.source_sha256,
            "plan": self.plan,
            "pending_selection": list(self.pending_selection),
            "diff_report": list(self.diff_report),
            "errors": list(self.errors),
        }


def _extract_entry(raw_name: str) -> str:
    if "<|||>" in raw_name:
        return raw_name.split("<|||>", 1)[1].strip()
    return raw_name.strip()


def _parse_int_from_text(raw: Any) -> int | None:
    if type(raw) is int:
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if "无限" in s:
            return -1
        if "沿用" in s or "零" in s:
            return 0
        m = re.search(r"-?\d+", s)
        if m:
            return int(m.group(0))
    return None


def _convert_team(enabled_raw: Any, mode_raw: Any, fallback_dropdown: Any = None) -> str:
    if fallback_dropdown is not None and isinstance(fallback_dropdown, str):
        v = fallback_dropdown.strip().lower()
        if v in TEAM_MODES:
            return v
    if enabled_raw in (True, "enabled", ["enabled"]):
        mode_str = str(mode_raw or "power").strip().lower()
        return mode_str if mode_str in TEAM_MODES else "default"
    return "default"


def _flatten_options(option_list: Any, diff_report: list[dict[str, str]]) -> dict[str, Any]:
    """Flatten nested legacy option/sub_options structures while preserving explicit empty lists."""
    flat: dict[str, Any] = {}
    if not isinstance(option_list, list):
        if option_list is not None:
            diff_report.append({"field": "option", "note": f"未知选项容器格式 {type(option_list).__name__}，已忽略"})
        return flat
    for opt in option_list:
        if not isinstance(opt, dict):
            diff_report.append({"field": "option[]", "note": "非对象选项记录已忽略"})
            continue
        name = str(opt.get("name", "")).strip()
        if not name:
            continue
        if "selected_cases" in opt:
            val = opt["selected_cases"]
            if isinstance(val, list):
                flat[name] = list(val)
            else:
                diff_report.append({"field": name, "note": "selected_cases 非数组，已记入差异报告"})
        elif "selected_case" in opt:
            flat[name] = opt["selected_case"]
        sub = opt.get("sub_options")
        if isinstance(sub, list):
            flat.update(_flatten_options(sub, diff_report))
        elif isinstance(sub, dict):
            for sk, sv in sub.items():
                if isinstance(sv, dict) and "selected_cases" in sv:
                    flat[sk] = list(sv["selected_cases"]) if isinstance(sv["selected_cases"], list) else sv["selected_cases"]
                elif isinstance(sv, dict) and "selected_case" in sv:
                    flat[sk] = sv["selected_case"]
                else:
                    flat[sk] = sv
        elif sub is not None:
            diff_report.append({"field": f"{name}.sub_options", "note": "未知 sub_options 类型已忽略"})
    return flat


def _convert_task_params(
    task_key: str,
    opts: dict[str, Any],
    diff_report: list[dict[str, str]],
    errors: list[dict[str, str]],
) -> dict[str, Any]:
    params: dict[str, Any] = {}

    if task_key == "launch":
        reg = opts.get("区服选择")
        if isinstance(reg, str) and reg and "默认" not in reg:
            if reg.startswith("服务器 "):
                params["region"] = "server:" + reg.split(" ", 1)[1].strip()
            elif reg.startswith("世界"):
                params["region"] = "world:" + reg.strip()
            else:
                errors.append({"field": "launch.region", "message": f"无法识别的区服值: {reg}"})

    elif task_key == "dig":
        rapid_raw = opts.get("领取钻石采掘")
        rapid = rapid_raw == "是" or rapid_raw is True
        params["rapid"] = rapid
        cnt = _parse_int_from_text(opts.get("钻石采掘次数"))
        if cnt is not None:
            if cnt in (1, 2, 3):
                params["times"] = cnt
            else:
                errors.append({"field": "dig.times", "message": f"采掘次数越界: {cnt}"})
        if "快速领取钻石预算" in opts:
            budget = _parse_int_from_text(opts["快速领取钻石预算"])
            if budget is None or budget < 0:
                errors.append({"field": "dig.max_diamonds", "message": f"无效预算: {opts['快速领取钻石预算']}"})
            else:
                params["max_diamonds"] = budget
        else:
            params["max_diamonds"] = 0
            if rapid:
                diff_report.append({"field": "dig.max_diamonds", "note": "旧配置缺失预算，按安全默认 0 处理"})
        if rapid:
            diff_report.append({"field": "dig.rapid", "note": "旧配置启用快速采掘，导入仅作预览，不授予付费权限"})

    elif task_key == "sim":
        if "模拟战分支" in opts:
            raw_b = opts["模拟战分支"]
            if isinstance(raw_b, list):
                params["branches"] = [b for b in SIM_BRANCHES if b in raw_b]
        if "模拟战主分支推关次数" in opts:
            lim = _parse_int_from_text(opts["模拟战主分支推关次数"])
            if lim is None or not (1 <= lim <= 20):
                errors.append({"field": "sim.main_limit", "message": f"越界: {opts['模拟战主分支推关次数']}"})
            else:
                params["main_limit"] = lim
        teams: dict[str, str] = {}
        for br in SIM_BRANCHES:
            teams[br] = _convert_team(opts.get(f"模拟战编队·{br}"), opts.get(f"模拟战编队方式·{br}"))
        params["teams"] = teams

    elif task_key == "group":
        if "压制战分支" in opts:
            raw_b = opts["压制战分支"]
            if isinstance(raw_b, list):
                params["branches"] = [b for b in GROUP_BRANCHES if b in raw_b]
        diff = opts.get("压制战前半战难度")
        if isinstance(diff, str) and diff in ("EASY", "NORMAL", "HARD"):
            params["difficulty"] = diff
        teams = {}
        for br in GROUP_BRANCHES:
            teams[br] = _convert_team(opts.get(f"压制战编队·{br}"), opts.get(f"压制战编队方式·{br}"))
        params["teams"] = teams

    elif task_key == "quest":
        if "推关次数" in opts:
            qt = _parse_int_from_text(opts["推关次数"])
            if qt is None or (qt != -1 and qt <= 0):
                errors.append({"field": "quest.times", "message": f"越界: {opts['推关次数']}"})
            else:
                params["times"] = qt
        params["team"] = _convert_team(opts.get("主线一键编队"), opts.get("主线配队方式"), opts.get("主线配队"))

    elif task_key == "exercise":
        params["team"] = _convert_team(opts.get("演习一键编队"), opts.get("演习配队方式"), opts.get("演习配队"))

    elif task_key == "daily":
        params["allow_children"] = []
        diff_report.append({"field": "daily.allow_children", "note": "默认仅领取，不自动补做子任务"})

    elif task_key == "date":
        if "约会次数" in opts:
            dt = _parse_int_from_text(opts["约会次数"])
            if dt is None or not (1 <= dt <= 5):
                errors.append({"field": "date.times", "message": f"越界: {opts['约会次数']}"})
            else:
                params["times"] = dt
        if "约会校区" in opts:
            diff_report.append({"field": "date.campus", "note": "旧校区选项不再作为独立执行条件，已记录并跳过"})
        slots = ["", "", "", "", ""]
        has_new_slots = any(f"约会角色{i}" in opts for i in range(1, 6))
        if has_new_slots:
            for idx in range(5):
                raw_c = opts.get(f"约会角色{idx + 1}", "")
                if isinstance(raw_c, str) and raw_c and "自动" not in raw_c:
                    if raw_c in DATE_CHARACTERS:
                        slots[idx] = raw_c
                    else:
                        diff_report.append({"field": f"date.characters[{idx}]", "note": f"未知角色 '{raw_c}' 已跳过"})
        elif isinstance(opts.get("约会角色"), str):
            raw_single = opts["约会角色"].strip()
            if raw_single and "自动" not in raw_single and raw_single in DATE_CHARACTERS:
                slots[0] = raw_single
                diff_report.append({"field": "date.characters[0]", "note": f"旧单角色 '{raw_single}' 已映射至第一顺位"})
        params["characters"] = slots
        params["allow_fallback"] = False

    elif task_key == "maze":
        if "迷宫难度" in opts:
            area = _parse_int_from_text(opts["迷宫难度"])
            if area is None or area < 0 or area > 200:
                errors.append({"field": "maze.area", "message": f"越界: {opts['迷宫难度']}"})
            else:
                params["area"] = area
        if "探索次数" in opts:
            loop = _parse_int_from_text(opts["探索次数"])
            if loop is None or (loop != -1 and loop <= 0):
                errors.append({"field": "maze.loop", "message": f"越界: {opts['探索次数']}"})
            else:
                params["loop"] = loop
        if "血量阈值" in opts:
            hp = _parse_int_from_text(opts["血量阈值"])
            if hp is None or not (0 <= hp <= 100):
                errors.append({"field": "maze.hp_threshold", "message": f"越界: {opts['血量阈值']}"})
            else:
                params["hp_threshold"] = hp
        params["team"] = _convert_team(opts.get("迷宫一键编队"), opts.get("迷宫配队方式"), opts.get("迷宫配队"))
        ex: dict[str, str] = {"report1": "", "report2": ""}
        for label, slot in (("每日兑换·技能报告I", "report1"), ("每日兑换·技能报告II", "report2")):
            val = opts.get(label)
            if isinstance(val, str) and val and "不兑换" not in val:
                if val in MAZE_MATERIALS:
                    ex[slot] = val
                else:
                    diff_report.append({"field": f"maze.exchange.{slot}", "note": f"未知兑换材料 '{val}' 已忽略"})
        params["exchange"] = ex
        for disabled_label in ("每日兑换·磁盘（未开放）", "每日兑换·单元（未开放）"):
            if disabled_label in opts:
                diff_report.append({"field": disabled_label, "note": "未开放兑换项不会转为可执行项"})
        params["auto_upgrade"] = False
        diff_report.append({"field": "maze.auto_upgrade", "note": "新方案默认关闭自动基建升级，需单独授权"})

    return params


def import_legacy_instance(file_path: Path | str) -> ImportPreview:
    """Strictly read-only import of a single explicitly selected legacy instance file."""
    path = Path(file_path)
    if not path.is_file():
        return ImportPreview(
            ok=False,
            source_path=str(path),
            source_sha256="",
            errors=[{"field": "file", "message": f"文件不存在: {path}"}],
        )

    sha_before = _sha256_file(path)
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
        data = json.loads(strip_jsonc(raw_text))
    except (OSError, json.JSONDecodeError) as exc:
        return ImportPreview(
            ok=False,
            source_path=str(path),
            source_sha256=sha_before,
            errors=[{"field": "jsonc", "message": f"破损 JSONC: {exc}"}],
        )

    if not isinstance(data, dict):
        return ImportPreview(
            ok=False,
            source_path=str(path),
            source_sha256=sha_before,
            errors=[{"field": "root", "message": "实例根节点必须是对象"}],
        )

    diff_report: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []
    pending_selection: list[str] = []

    if "version" in data and str(data["version"]).split(".")[0] not in ("0", "1", "2"):
        return ImportPreview(
            ok=False,
            source_path=str(path),
            source_sha256=sha_before,
            errors=[{"field": "version", "message": f"未知实例版本: {data['version']}"}],
        )

    # Isolate sensitive / legacy runtime keys
    for key in list(data.keys()):
        if key.lower() in _SENSITIVE_OR_ISOLATED_KEYS:
            diff_report.append({"field": key, "note": "出于隔离原则，未导入设备路径/命令/口令/旧覆盖字段"})

    if data.get("dry_run"):
        diff_report.append({"field": "dry_run", "note": "旧局部 dry_run 仅限制迷宫商店，独立版统一设为 replay 模式"})

    # Map TaskItems metadata by entry
    task_items_meta: dict[str, dict[str, Any]] = {}
    raw_items = data.get("TaskItems")
    if isinstance(raw_items, list):
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            entry = _extract_entry(str(item.get("entry") or item.get("name") or ""))
            if entry in task_items_meta:
                diff_report.append({"field": f"TaskItems.{entry}", "note": "检测到重复条目，保留首次出现"})
                continue
            task_items_meta[entry] = item

    # Determine explicit order from CurrentTasks if present, else TaskItems
    ordered_entries: list[str] = []
    seen_entries: set[str] = set()
    raw_current = data.get("CurrentTasks")
    if isinstance(raw_current, list):
        for raw_c in raw_current:
            entry = _extract_entry(str(raw_c))
            if entry and entry not in seen_entries:
                seen_entries.add(entry)
                ordered_entries.append(entry)
    else:
        for entry in task_items_meta:
            if entry not in seen_entries:
                seen_entries.add(entry)
                ordered_entries.append(entry)

    queue: list[dict[str, Any]] = []
    for idx, entry in enumerate(ordered_entries):
        task_key = _ENTRY_TO_TASK.get(entry)
        if task_key is None:
            diff_report.append({"field": entry, "note": "未识别的旧任务入口，已跳过"})
            continue
        meta = task_items_meta.get(entry, {})
        # Separate selection state from presence: if uncertain, add to pending_selection
        if "is_checked" in meta:
            selected = bool(meta["is_checked"])
        elif "enabled" in meta:
            selected = bool(meta["enabled"])
        elif isinstance(raw_current, list):
            selected = False
            pending_selection.append(task_key)
            diff_report.append({"field": entry, "note": "缺少明确选中标记，已列为待确认而非默认勾选"})
        else:
            selected = False
            pending_selection.append(task_key)

        if not selected:
            continue

        opts = _flatten_options(meta.get("option"), diff_report)
        params = _convert_task_params(task_key, opts, diff_report, errors)
        queue.append({"item_id": f"imp_{task_key}_{idx + 1}", "task": task_key, "params": params})

    if errors:
        return ImportPreview(
            ok=False,
            source_path=str(path),
            source_sha256=sha_before,
            pending_selection=pending_selection,
            diff_report=diff_report,
            errors=errors,
        )

    plan_draft = {
        "schema": SCHEMA_VERSION,
        "mode": "replay",
        "case": f"imported_{path.stem}",
        "recovery": {"mode": "wait", "max_retries": 2, "timeout_s": 180},
        "queue": queue,
    }
    return ImportPreview(
        ok=True,
        source_path=str(path),
        source_sha256=sha_before,
        plan=plan_draft,
        pending_selection=pending_selection,
        diff_report=diff_report,
        errors=[],
    )
