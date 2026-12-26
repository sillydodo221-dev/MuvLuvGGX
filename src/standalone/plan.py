"""Unified plan validator and freezer shared by CLI and UI entries."""

from __future__ import annotations

import hashlib
from typing import Any, Mapping, Sequence

from .contracts import (
    SCHEMA_VERSION,
    AuthorizationScope,
    DeviceBinding,
    PlanValidationError,
    QueueItem,
    RecoveryPolicy,
    RunPlan,
    ValidationIssue,
    canonical_json,
)
from .games.ggx.catalog import DAILY_CHILD_TASKS, ALL_MODES, GGX_CATALOG, RECOVER_MODES, GameCatalog, ParamSpec, TaskSpec

_ALLOWED_TOP_KEYS = frozenset(
    {"schema", "mode", "case", "recovery", "queue", "device", "authorization"}
)
_ALLOWED_RECOVERY_KEYS = frozenset({"mode", "max_retries", "timeout_s"})
_ALLOWED_ITEM_KEYS = frozenset({"item_id", "task", "params"})
_ALLOWED_DEVICE_KEYS = frozenset({"serial", "adb_path", "label"})
_ALLOWED_AUTH_KEYS = frozenset(
    {"confirmed", "account_confirmed", "allowed_tasks", "allowed_capabilities", "anon_account_id", "region"}
)
_FORBIDDEN_CREDENTIAL_KEYS = frozenset(
    {"account", "password", "passwd", "token", "secret", "credential", "credentials"}
)


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _check_unknown_keys(
    obj: Mapping[str, Any],
    allowed: frozenset[str],
    prefix: str,
    issues: list[ValidationIssue],
) -> None:
    for key in obj:
        path = f"{prefix}.{key}" if prefix else str(key)
        if str(key).lower() in _FORBIDDEN_CREDENTIAL_KEYS:
            issues.append(
                ValidationIssue(
                    path=path,
                    code="forbidden_credential_field",
                    message=f"禁止在计划中包含凭据或旧账号参数 '{key}'",
                )
            )
        elif key not in allowed:
            issues.append(
                ValidationIssue(
                    path=path,
                    code="unknown_field",
                    message=f"未知字段 '{key}'",
                )
            )


def _validate_param(
    spec: ParamSpec,
    value: Any,
    path: str,
    issues: list[ValidationIssue],
    *,
    catalog: GameCatalog,
    task_key: str,
    mode: str,
) -> Any:
    kind = spec.kind

    if kind == "bool":
        if type(value) is not bool:
            issues.append(ValidationIssue(path, "invalid_type", "必须是布尔值"))
            return spec.default_copy()
        if mode == "live" and value:
            cap_key = f"{task_key}.{spec.name}"
            cap = catalog.get_capability(cap_key)
            if cap is not None and not cap.live_enabled:
                issues.append(
                    ValidationIssue(path, "live_not_enabled", f"子能力 '{cap_key}' 尚未开放实跑")
                )
        return value

    if kind == "int":
        if not _is_strict_int(value):
            issues.append(ValidationIssue(path, "invalid_type", "必须是整数（不接受布尔值）"))
            return spec.default_copy()
        if spec.min_value is not None and value < spec.min_value:
            issues.append(ValidationIssue(path, "out_of_range", f"不能小于 {spec.min_value}"))
        if spec.max_value is not None and value > spec.max_value:
            issues.append(ValidationIssue(path, "out_of_range", f"不能大于 {spec.max_value}"))
        if spec.step is not None and spec.step > 0 and value % spec.step != 0:
            issues.append(ValidationIssue(path, "invalid_step", f"必须是 {spec.step} 的整数倍"))
        return value

    if kind == "positive_or_infinite":
        if not _is_strict_int(value):
            issues.append(ValidationIssue(path, "invalid_type", "必须是整数（不接受布尔值）"))
            return spec.default_copy()
        if value != -1 and value <= 0:
            issues.append(ValidationIssue(path, "out_of_range", "必须是正整数或 -1（无限）"))
        return value

    if kind == "enum":
        if not isinstance(value, str):
            issues.append(ValidationIssue(path, "invalid_type", "必须是字符串枚举值"))
            return spec.default_copy()
        if value not in spec.choices:
            issues.append(
                ValidationIssue(
                    path,
                    "invalid_enum",
                    f"非法取值 '{value}'，可选：{list(spec.choices)}",
                )
            )
        return value

    if kind == "multi_enum":
        if not isinstance(value, list):
            issues.append(ValidationIssue(path, "invalid_type", "必须是字符串数组"))
            return spec.default_copy()
        if not value:
            if not spec.allow_empty:
                issues.append(ValidationIssue(path, "empty_selection", "不允许为空数组"))
            return []
        seen: set[str] = set()
        normalized: list[str] = []
        for idx, item in enumerate(value):
            item_path = f"{path}[{idx}]"
            if not isinstance(item, str):
                issues.append(ValidationIssue(item_path, "invalid_type", "元素必须是字符串"))
                continue
            if item not in spec.choices:
                issues.append(
                    ValidationIssue(
                        item_path,
                        "invalid_enum",
                        f"非法取值 '{item}'，可选：{list(spec.choices)}",
                    )
                )
                continue
            if item in seen:
                issues.append(ValidationIssue(item_path, "duplicate_value", f"重复选项 '{item}'"))
                continue
            seen.add(item)
            normalized.append(item)
        if spec.ordered:
            order_idx = {choice: i for i, choice in enumerate(spec.choices)}
            normalized.sort(key=lambda x: order_idx.get(x, 0))
        if mode == "live" and normalized:
            cap_key = f"{task_key}.{spec.name}"
            cap = catalog.get_capability(cap_key)
            if cap is not None and not cap.live_enabled:
                issues.append(
                    ValidationIssue(path, "live_not_enabled", f"子能力 '{cap_key}' 尚未开放实跑")
                )
        return normalized

    if kind == "team_map":
        if not isinstance(value, Mapping):
            issues.append(ValidationIssue(path, "invalid_type", "必须是分支到编队方式的映射对象"))
            return spec.default_copy()
        result = spec.default_copy()
        for k, v in value.items():
            sub_path = f"{path}.{k}"
            if k not in spec.sub_keys:
                issues.append(ValidationIssue(sub_path, "unknown_field", f"未知分支 '{k}'"))
                continue
            if not isinstance(v, str) or v not in spec.choices:
                issues.append(
                    ValidationIssue(
                        sub_path,
                        "invalid_enum",
                        f"非法编队方式 '{v}'，可选：{list(spec.choices)}",
                    )
                )
                continue
            result[k] = v
        return result

    if kind == "char_slots":
        if not isinstance(value, list):
            issues.append(ValidationIssue(path, "invalid_type", "必须是角色名数组"))
            return spec.default_copy()
        if spec.max_items is not None and len(value) > spec.max_items:
            issues.append(
                ValidationIssue(
                    path,
                    "out_of_range",
                    f"最多允许 {spec.max_items} 个角色槽位，实际收到 {len(value)}",
                )
            )
            return spec.default_copy()
        result_slots: list[str] = []
        seen_chars: set[str] = set()
        for idx, item in enumerate(value):
            slot_path = f"{path}[{idx}]"
            if not isinstance(item, str):
                issues.append(ValidationIssue(slot_path, "invalid_type", "槽位值必须是字符串"))
                continue
            if item not in spec.choices:
                issues.append(
                    ValidationIssue(slot_path, "invalid_enum", f"未知约会角色 '{item}'")
                )
                continue
            if item:
                if item in seen_chars:
                    issues.append(
                        ValidationIssue(slot_path, "duplicate_value", f"重复的约会角色 '{item}'")
                    )
                    continue
                seen_chars.add(item)
            result_slots.append(item)
        # Pad trailing empty slots only to keep canonical 5-slot length, never reordering explicit items
        while spec.max_items is not None and len(result_slots) < spec.max_items:
            result_slots.append("")
        return result_slots

    if kind == "exchange_map":
        if not isinstance(value, Mapping):
            issues.append(ValidationIssue(path, "invalid_type", "必须是兑换槽位到材料的映射对象"))
            return spec.default_copy()
        result_ex = spec.default_copy()
        for k, v in value.items():
            sub_path = f"{path}.{k}"
            if k in spec.disabled_sub_keys:
                issues.append(
                    ValidationIssue(
                        sub_path,
                        "disabled_capability",
                        f"兑换项 '{k}' 尚未开放，禁止配置为可执行项",
                    )
                )
                continue
            if k not in spec.sub_keys:
                issues.append(ValidationIssue(sub_path, "unknown_field", f"未知兑换项 '{k}'"))
                continue
            if not isinstance(v, str) or v not in spec.choices:
                issues.append(
                    ValidationIssue(
                        sub_path,
                        "invalid_enum",
                        f"非法兑换材料 '{v}'，可选：{list(spec.choices)}",
                    )
                )
                continue
            if mode == "live" and v:
                cap_key = f"{task_key}.{spec.name}.{k}"
                cap = catalog.get_capability(cap_key)
                if cap is not None and not cap.live_enabled:
                    issues.append(
                        ValidationIssue(sub_path, "live_not_enabled", f"子能力 '{cap_key}' 尚未开放实跑")
                    )
            result_ex[k] = v
        return result_ex

    issues.append(ValidationIssue(path, "unsupported_param_kind", f"不支持的参数类型 '{kind}'"))
    return spec.default_copy()


def _validate_task_params(
    task: TaskSpec,
    raw_params: Any,
    prefix: str,
    issues: list[ValidationIssue],
    *,
    catalog: GameCatalog,
    mode: str,
) -> dict[str, Any]:
    if raw_params is None:
        raw_params = {}
    if not isinstance(raw_params, Mapping):
        issues.append(ValidationIssue(prefix, "invalid_type", "params 必须是对象"))
        return {}

    param_map = task.param_map()
    _check_unknown_keys(raw_params, frozenset(param_map.keys()), prefix, issues)

    normalized: dict[str, Any] = {}
    for pname, pspec in param_map.items():
        if pname in raw_params:
            normalized[pname] = _validate_param(
                pspec,
                raw_params[pname],
                f"{prefix}.{pname}",
                issues,
                catalog=catalog,
                task_key=task.key,
                mode=mode,
            )
        else:
            normalized[pname] = pspec.default_copy()
    return normalized


def validate_and_freeze(
    raw: Mapping[str, Any],
    *,
    catalog: GameCatalog = GGX_CATALOG,
    insert_launch: bool = False,
) -> RunPlan:
    issues: list[ValidationIssue] = []

    if not isinstance(raw, Mapping):
        raise PlanValidationError([ValidationIssue("", "invalid_type", "计划根节点必须是 JSON 对象")])

    _check_unknown_keys(raw, _ALLOWED_TOP_KEYS, "", issues)

    schema = raw.get("schema")
    if not _is_strict_int(schema) or schema != SCHEMA_VERSION:
        issues.append(
            ValidationIssue("schema", "unsupported_schema", f"仅支持 schema={SCHEMA_VERSION}")
        )

    mode = raw.get("mode")
    if not isinstance(mode, str) or mode not in ALL_MODES:
        issues.append(
            ValidationIssue("mode", "invalid_enum", f"mode 必须是 {list(ALL_MODES)} 之一")
        )
        mode = "replay"

    case = raw.get("case", "")
    if not isinstance(case, str):
        issues.append(ValidationIssue("case", "invalid_type", "case 必须是字符串"))
        case = ""
    elif mode == "replay" and not case.strip():
        issues.append(ValidationIssue("case", "required", "replay 模式必须提供非空 case 名称"))

    # Recovery policy
    raw_recovery = raw.get("recovery", {})
    rec_mode = "wait"
    rec_retries = 0 if mode == "live" else 2
    rec_timeout = 180
    if not isinstance(raw_recovery, Mapping):
        issues.append(ValidationIssue("recovery", "invalid_type", "recovery 必须是对象"))
    else:
        _check_unknown_keys(raw_recovery, _ALLOWED_RECOVERY_KEYS, "recovery", issues)
        if "mode" in raw_recovery:
            val = raw_recovery["mode"]
            if not isinstance(val, str) or val not in RECOVER_MODES:
                issues.append(
                    ValidationIssue("recovery.mode", "invalid_enum", f"可选：{list(RECOVER_MODES)}")
                )
            else:
                rec_mode = val
                if mode == "live" and rec_mode == "restart":
                    cap = catalog.get_capability("recover.restart")
                    if cap is not None and not cap.live_enabled:
                        issues.append(
                            ValidationIssue(
                                "recovery.mode",
                                "live_not_enabled",
                                "恢复性重启尚未开放实跑",
                            )
                        )
        if "max_retries" in raw_recovery:
            val = raw_recovery["max_retries"]
            if not _is_strict_int(val) or not (0 <= val <= 5):
                issues.append(
                    ValidationIssue("recovery.max_retries", "out_of_range", "必须是 0~5 的整数")
                )
            elif mode == "live" and val > 0:
                issues.append(
                    ValidationIssue(
                        "recovery.max_retries",
                        "live_unsupported_param",
                        "实跑模式不支持自动重试（仅允许 max_retries=0），防止重复提交",
                    )
                )
            else:
                rec_retries = val
        if "timeout_s" in raw_recovery:
            val = raw_recovery["timeout_s"]
            if not _is_strict_int(val) or not (10 <= val <= 600):
                issues.append(
                    ValidationIssue("recovery.timeout_s", "out_of_range", "必须是 10~600 的整数")
                )
            else:
                rec_timeout = val

    # Optional device binding
    device: DeviceBinding | None = None
    if "device" in raw and raw["device"] is not None:
        raw_dev = raw["device"]
        if not isinstance(raw_dev, Mapping):
            issues.append(ValidationIssue("device", "invalid_type", "device 必须是对象"))
        else:
            _check_unknown_keys(raw_dev, _ALLOWED_DEVICE_KEYS, "device", issues)
            serial = raw_dev.get("serial", "")
            adb_path = raw_dev.get("adb_path", "")
            label = raw_dev.get("label", "")
            if not all(isinstance(x, str) for x in (serial, adb_path, label)):
                issues.append(ValidationIssue("device", "invalid_type", "device 字段必须都是字符串"))
            else:
                device = DeviceBinding(serial=serial, adb_path=adb_path, label=label)

    # Optional authorization scope
    authorization: AuthorizationScope | None = None
    if "authorization" in raw and raw["authorization"] is not None:
        raw_auth = raw["authorization"]
        if not isinstance(raw_auth, Mapping):
            issues.append(ValidationIssue("authorization", "invalid_type", "authorization 必须是对象"))
        else:
            _check_unknown_keys(raw_auth, _ALLOWED_AUTH_KEYS, "authorization", issues)
            confirmed = raw_auth.get("confirmed", False)
            account_confirmed = raw_auth.get("account_confirmed", False)
            allowed_tasks = raw_auth.get("allowed_tasks", [])
            allowed_caps = raw_auth.get("allowed_capabilities", [])
            anon_account_id = ""
            region = ""
            if "anon_account_id" in raw_auth:
                raw_acct = raw_auth["anon_account_id"]
                if not isinstance(raw_acct, str):
                    issues.append(ValidationIssue("authorization.anon_account_id", "invalid_type", "必须是字符串"))
                else:
                    cand = raw_acct.strip()
                    low = cand.lower()
                    if len(cand) > 64 or "@" in cand or any(tok in low for tok in ("password", "passwd", "token", "secret")):
                        issues.append(
                            ValidationIssue("authorization.anon_account_id", "invalid_value", "匿名账号标识过长或包含敏感凭据片段")
                        )
                    else:
                        anon_account_id = cand
            if "region" in raw_auth:
                raw_reg = raw_auth["region"]
                if not isinstance(raw_reg, str):
                    issues.append(ValidationIssue("authorization.region", "invalid_type", "必须是字符串"))
                else:
                    cand_r = raw_reg.strip()
                    low_r = cand_r.lower()
                    if len(cand_r) > 64 or "@" in cand_r or any(tok in low_r for tok in ("password", "passwd", "token", "secret")):
                        issues.append(
                            ValidationIssue("authorization.region", "invalid_value", "目标区服标识过长或包含敏感凭据片段")
                        )
                    else:
                        region = cand_r
            if type(confirmed) is not bool or type(account_confirmed) is not bool:
                issues.append(
                    ValidationIssue("authorization", "invalid_type", "confirmed / account_confirmed 必须是布尔值")
                )
            if not isinstance(allowed_tasks, list) or not all(isinstance(x, str) for x in allowed_tasks):
                issues.append(
                    ValidationIssue("authorization.allowed_tasks", "invalid_type", "必须是字符串数组")
                )
                allowed_tasks = []
            if not isinstance(allowed_caps, list) or not all(isinstance(x, str) for x in allowed_caps):
                issues.append(
                    ValidationIssue("authorization.allowed_capabilities", "invalid_type", "必须是字符串数组")
                )
                allowed_caps = []
            authorization = AuthorizationScope(
                confirmed=bool(confirmed),
                account_confirmed=bool(account_confirmed),
                allowed_tasks=tuple(allowed_tasks),
                allowed_capabilities=tuple(allowed_caps),
                anon_account_id=anon_account_id,
                region=region,
            )

    if mode == "live":
        if device is None or not device.serial.strip():
            issues.append(ValidationIssue("device.serial", "required", "live 模式必须指定唯一设备序列号"))
        if authorization is None or not authorization.confirmed:
            issues.append(ValidationIssue("authorization.confirmed", "required", "live 模式必须先完成运行前确认"))
        elif not authorization.account_confirmed:
            issues.append(ValidationIssue("authorization.account_confirmed", "required", "live 模式必须先确认账号身份"))

    # Queue validation
    raw_queue = raw.get("queue")
    items: list[QueueItem] = []
    if not isinstance(raw_queue, list) or not raw_queue:
        issues.append(ValidationIssue("queue", "empty_queue", "queue 必须是非空数组"))
    else:
        seen_ids: set[str] = set()
        for idx, raw_item in enumerate(raw_queue):
            item_prefix = f"queue[{idx}]"
            if not isinstance(raw_item, Mapping):
                issues.append(ValidationIssue(item_prefix, "invalid_type", "队列项必须是对象"))
                continue
            _check_unknown_keys(raw_item, _ALLOWED_ITEM_KEYS, item_prefix, issues)

            item_id = raw_item.get("item_id")
            if not isinstance(item_id, str) or not item_id.strip():
                issues.append(ValidationIssue(f"{item_prefix}.item_id", "required", "必须是非空字符串"))
                item_id = f"invalid_{idx}"
            elif item_id in seen_ids:
                issues.append(
                    ValidationIssue(f"{item_prefix}.item_id", "duplicate_item_id", f"重复的 item_id '{item_id}'")
                )
            else:
                seen_ids.add(item_id)

            task_key = raw_item.get("task")
            if not isinstance(task_key, str) or not task_key:
                issues.append(ValidationIssue(f"{item_prefix}.task", "required", "必须指定任务键"))
                continue

            task_spec = catalog.get_task(task_key)
            if task_spec is None:
                issues.append(
                    ValidationIssue(f"{item_prefix}.task", "unknown_task", f"未知任务键 '{task_key}'")
                )
                continue

            if mode == "live" and (not task_spec.live_enabled or "live" not in task_spec.allowed_modes):
                issues.append(
                    ValidationIssue(
                        f"{item_prefix}.task",
                        "live_not_enabled",
                        f"任务 '{task_key}' 尚未开放实跑（allowed_modes={list(task_spec.allowed_modes)}）",
                    )
                )
            elif mode == "live" and authorization is not None and task_key not in authorization.allowed_tasks:
                issues.append(
                    ValidationIssue(
                        f"{item_prefix}.task",
                        "unauthorized_task",
                        f"任务 '{task_key}' 不在本次授权 allowed_tasks 中",
                    )
                )
            elif mode != "live" and mode not in task_spec.allowed_modes:
                issues.append(
                    ValidationIssue(
                        f"{item_prefix}.task",
                        "mode_not_allowed",
                        f"任务 '{task_key}' 不允许在 '{mode}' 模式下执行",
                    )
                )

            norm_params = _validate_task_params(
                task_spec,
                raw_item.get("params", {}),
                f"{item_prefix}.params",
                issues,
                catalog=catalog,
                mode=mode,
            )
            if mode == "live" and authorization is not None:
                # Check enabled high-risk capabilities against authorization.allowed_capabilities
                if task_key == "recover" and norm_params.get("mode") == "restart":
                    cap = catalog.get_capability("recover.restart")
                    if cap is not None and not cap.live_enabled:
                        issues.append(ValidationIssue(f"{item_prefix}.params.mode", "live_not_enabled", "子能力 'recover.restart' 尚未开放实跑"))
                    if "recover.restart" not in authorization.allowed_capabilities:
                        issues.append(ValidationIssue(f"{item_prefix}.params.mode", "unauthorized_capability", "子能力 'recover.restart' 不在 allowed_capabilities 中"))
                if task_key == "dig" and norm_params.get("rapid") is True and "dig.rapid" not in authorization.allowed_capabilities:
                    issues.append(ValidationIssue(f"{item_prefix}.params.rapid", "unauthorized_capability", "子能力 'dig.rapid' 不在 allowed_capabilities 中"))
                if task_key == "daily":
                    for child in norm_params.get("allow_children") or ():
                        target = DAILY_CHILD_TASKS.get(child)
                        if target not in authorization.allowed_tasks:
                            issues.append(ValidationIssue(f"{item_prefix}.params.allow_children", "unauthorized_task", f"补做任务 {target} 未获授权"))
                if task_key == "daily" and norm_params.get("allow_children") and "daily.allow_children" not in authorization.allowed_capabilities:
                    issues.append(ValidationIssue(f"{item_prefix}.params.allow_children", "unauthorized_capability", "子能力 'daily.allow_children' 不在 allowed_capabilities 中"))
                if task_key == "maze":
                    ex = norm_params.get("exchange") or {}
                    for slot in ("report1", "report2"):
                        if ex.get(slot) and f"maze.exchange.{slot}" not in authorization.allowed_capabilities:
                            issues.append(ValidationIssue(f"{item_prefix}.params.exchange.{slot}", "unauthorized_capability", f"子能力 'maze.exchange.{slot}' 不在 allowed_capabilities 中"))
                    if norm_params.get("auto_upgrade") is True and "maze.auto_upgrade" not in authorization.allowed_capabilities:
                        issues.append(ValidationIssue(f"{item_prefix}.params.auto_upgrade", "unauthorized_capability", "子能力 'maze.auto_upgrade' 不在 allowed_capabilities 中"))
            if mode == "live":
                if task_key == "maze":
                    if norm_params.get("area", 0) != 0:
                        issues.append(ValidationIssue(f"{item_prefix}.params.area", "live_unsupported_param", "实跑模式暂不支持指定起始区域（仅支持当前区域 area=0）；回放模式可演示"))
                    if norm_params.get("loop", 1) != 1:
                        issues.append(ValidationIssue(f"{item_prefix}.params.loop", "live_unsupported_param", "实跑模式暂不支持多轮自动循环（仅支持 loop=1）；回放模式可演示"))
                    if norm_params.get("hp_threshold", 30) != 30:
                        issues.append(ValidationIssue(f"{item_prefix}.params.hp_threshold", "live_unsupported_param", "实跑模式暂不支持自定义血量阈值路由（仅支持默认值 30）；回放模式可演示"))
                elif task_key == "group":
                    if any(b in ("challenge", "rescue") for b in (norm_params.get("branches") or ())):
                        issues.append(ValidationIssue(f"{item_prefix}.params.branches", "live_unsupported_param", "实跑模式暂仅支持压制战活动期检测，未开放 challenge/rescue 出击"))
                    if norm_params.get("difficulty", "NORMAL") != "NORMAL":
                        issues.append(ValidationIssue(f"{item_prefix}.params.difficulty", "live_unsupported_param", "实跑模式暂仅支持压制战活动期检测，暂不支持指定难度出击"))
                    if any(v != "default" for v in (norm_params.get("teams") or {}).values()):
                        issues.append(ValidationIssue(f"{item_prefix}.params.teams", "live_unsupported_param", "实跑模式暂仅支持压制战活动期检测，暂不支持指定队伍出击"))
            items.append(QueueItem(item_id=item_id, task=task_key, params=norm_params))

    # Fail whole batch before inserting launch item or touching any device/model.
    if issues:
        raise PlanValidationError(issues)

    if insert_launch and items:
        first_task = items[0].task
        is_only_recover = len(items) == 1 and first_task == "recover"
        if first_task != "launch" and not is_only_recover:
            launch_spec = catalog.get_task("launch")
            if launch_spec is not None:
                if mode == "live":
                    launch_issues: list[ValidationIssue] = []
                    if not launch_spec.live_enabled or "live" not in launch_spec.allowed_modes:
                        launch_issues.append(
                            ValidationIssue("queue[auto_launch].task", "live_not_enabled", "自动插入的 launch 任务尚未开放实跑")
                        )
                    if authorization is None or "launch" not in authorization.allowed_tasks:
                        launch_issues.append(
                            ValidationIssue("queue[auto_launch].task", "unauthorized_task", "自动插入的 launch 任务不在 allowed_tasks 中")
                        )
                    if launch_issues:
                        raise PlanValidationError(launch_issues)
                used_ids = {item.item_id for item in items}
                auto_id = "auto_launch"
                suffix = 1
                while auto_id in used_ids:
                    auto_id = f"auto_launch_{suffix}"
                    suffix += 1
                launch_params = {p.name: p.default_copy() for p in launch_spec.params}
                items.insert(
                    0,
                    QueueItem(
                        item_id=auto_id,
                        task="launch",
                        params=launch_params,
                        auto_inserted=True,
                    ),
                )

    recovery = RecoveryPolicy(mode=rec_mode, max_retries=rec_retries, timeout_s=rec_timeout)
    prelim = RunPlan(
        schema=SCHEMA_VERSION,
        mode=mode,
        case=case,
        recovery=recovery,
        queue=tuple(items),
        digest="",
        device=device,
        authorization=authorization,
    )
    digest = hashlib.sha256(
        canonical_json(prelim.to_dict(include_digest=False)).encode("utf-8")
    ).hexdigest()
    return RunPlan(
        schema=prelim.schema,
        mode=prelim.mode,
        case=prelim.case,
        recovery=prelim.recovery,
        queue=prelim.queue,
        digest=digest,
        device=prelim.device,
        authorization=prelim.authorization,
    )


def build_raw_plan_from_cli(
    tasks: Sequence[str],
    *,
    mode: str = "replay",
    case: str = "",
    recovery: Mapping[str, Any] | None = None,
    params_by_index: Mapping[int, Mapping[str, Any]] | None = None,
    params_by_task: Mapping[str, Mapping[str, Any]] | None = None,
    item_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    queue: list[dict[str, Any]] = []
    for idx, task_key in enumerate(tasks):
        item_id = item_ids[idx] if item_ids is not None and idx < len(item_ids) else f"i{idx + 1}"
        params: dict[str, Any] = {}
        if params_by_task and task_key in params_by_task:
            params.update(params_by_task[task_key])
        if params_by_index and idx in params_by_index:
            params.update(params_by_index[idx])
        queue.append({"item_id": item_id, "task": task_key, "params": params})

    raw: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "mode": mode,
        "case": case,
        "recovery": dict(recovery) if recovery is not None else {"mode": "wait", "max_retries": 2, "timeout_s": 180},
        "queue": queue,
    }
    return raw
