"""Unified capability and parameter availability evaluator for GGX tasks (T07)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from ...env_probe import verify_ocr_assets
from .catalog import GGX_CATALOG

_TEMPLATE_REQUIREMENTS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "launch": (("image/nav_home.png", "首页按钮定位", "双规则文字首页识别"),),
    "recover": (("image/nav_home.png", "首页按钮定位", "双规则文字首页识别"),),
    "rank": (
        ("image/nav_home.png", "返回首页按钮定位", "文字导航"),
        ("image/level_rank.png", "关卡页排行榜入口定位", "OCR 匹配「排行榜」"),
    ),
    "dig": (
        ("image/nav_home.png", "返回首页按钮定位", "文字导航"),
        ("image/home_dig_cart.png", "首页矿车图标定位", "小时/分钟文字与默认坐标"),
    ),
    "activity": (("image/nav_home.png", "返回首页按钮定位", "文字导航"),),
    "enhance": (("image/nav_home.png", "返回首页按钮定位", "文字导航"),),
    "exercise": (
        ("image/nav_home.png", "返回首页按钮定位", "文字导航"),
        ("image/sim/victory.png", "结算胜利图标", "FINISH/VICTORY 文字判定"),
    ),
    "group": (("image/nav_home.png", "返回首页按钮定位", "文字导航"),),
    "quest": (
        ("image/nav_home.png", "返回首页按钮定位", "文字导航"),
        ("image/sim/victory.png", "结算胜利图标", "VICTORY 文字判定"),
    ),
    "sim": (
        ("image/nav_home.png", "返回首页按钮定位", "文字导航"),
        ("image/sim/victory.png", "结算胜利图标", "VICTORY 文字判定"),
    ),
    "daily": (("image/nav_home.png", "返回首页按钮定位", "文字导航"),),
    "date": (("image/nav_home.png", "返回首页按钮定位", "文字导航"),),
    "maze": (("image/nav_home.png", "返回首页按钮定位", "文字导航"),),
    "event": (
        ("image/nav_home.png", "返回首页按钮定位", "文字导航"),
        ("image/sim/victory.png", "结算胜利图标", "VICTORY 文字判定"),
    ),
}


def assess_capabilities(resource_dir: Path | None = None, *, mode: str = "live") -> dict[str, Any]:
    """Return unified available/limited/unavailable status for all 14 tasks."""
    res_dir = Path(resource_dir) if resource_dir is not None else Path("resource")
    ocr_report = verify_ocr_assets(res_dir)
    ocr_ok = bool(ocr_report.get("ok"))

    avatar_dir = res_dir / "date_avatars"
    avatar_pngs = list(avatar_dir.glob("*.png")) if avatar_dir.is_dir() else []

    tasks_out: dict[str, dict[str, Any]] = {}
    summary_counts = {"available": 0, "limited": 0, "unavailable": 0}

    for spec in GGX_CATALOG.tasks:
        key = spec.key
        missing_tpls: list[dict[str, str]] = []
        for rel, affected_step, fallback in _TEMPLATE_REQUIREMENTS.get(key, ()):
            if not (res_dir / rel).is_file():
                missing_tpls.append(
                    {
                        "template": rel,
                        "affected_step": affected_step,
                        "fallback_evidence": fallback,
                    }
                )
        if key == "date" and not avatar_pngs:
            missing_tpls.append(
                {
                    "template": "date_avatars/*.png",
                    "affected_step": "学园地图头像气泡定位",
                    "fallback_evidence": "角色名精确文字卡片匹配",
                }
            )

        limitations: list[str] = []
        unsupported_live_params: list[str] = []
        effective_caps: dict[str, Any] = {}

        if not ocr_ok:
            status = "unavailable"
            reason_code = "ocr_model_missing"
            limitations.append("缺少 OCR 模型文件，无法执行识别")
        elif mode == "live" and key == "group":
            status = "limited"
            reason_code = "detect_inactive_only"
            limitations.append("实跑当前仅支持非活动期检测，未开放挑战/救援与指定难度/队伍出击")
            unsupported_live_params.extend(["branches:challenge", "branches:rescue", "difficulty!=NORMAL", "teams!=default"])
        elif mode == "live" and key == "maze":
            status = "limited"
            reason_code = "current_area_single_run_only"
            limitations.append("实跑当前仅支持当前区域单轮基础探索（area=0, loop=1, hp_threshold=30）")
            unsupported_live_params.extend(["area!=0", "loop!=1", "hp_threshold!=30"])
        elif mode == "live" and key == "recover":
            status = "limited" if missing_tpls else "available"
            reason_code = "wait_mode_only"
            limitations.append("实跑仅支持只读等待模式（按 timeout_s 计时），不支持 restart 与自动重放")
            unsupported_live_params.append("mode=restart")
        elif mode == "live" and key == "quest":
            effective_caps["times_infinite_max"] = 20
            status = "limited" if missing_tpls else "available"
            reason_code = "times_capped_at_20" if not missing_tpls else "templates_missing_with_ocr_fallback"
            limitations.append("times=-1（无限）在实跑模式下本次最多执行 20 次")
        elif mode == "live" and key == "date" and not avatar_pngs:
            status = "limited"
            reason_code = "date_avatars_missing"
            limitations.append("缺少角色头像模板，仅能依赖文字卡片匹配，受限步骤请核对")
        elif missing_tpls:
            status = "limited"
            reason_code = "templates_missing_with_ocr_fallback"
            limitations.append("缺少部分图像模板，已标注可替代文字识别依据与受影响步骤")
        else:
            status = "available"
            reason_code = "ok"

        summary_counts[status] += 1
        tasks_out[key] = {
            "task": key,
            "status": status,
            "reason_code": reason_code,
            "live_enabled": bool(spec.live_enabled),
            "missing_templates": missing_tpls,
            "limitations": limitations,
            "unsupported_live_params": unsupported_live_params,
            "effective_caps": effective_caps,
        }

    return {
        "mode": mode,
        "resource_dir": str(res_dir),
        "ocr_ok": ocr_ok,
        "game_images_present": (res_dir / "image" / "nav_home.png").is_file(),
        "date_avatars_count": len(avatar_pngs),
        "summary": summary_counts,
        "tasks": tasks_out,
    }


def check_plan_live_compatibility(
    raw_plan: Mapping[str, Any],
    *,
    resource_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Return explicit field-level diffs for live plans containing unsupported parameters."""
    if not isinstance(raw_plan, Mapping) or raw_plan.get("mode") != "live":
        return []
    diffs: list[dict[str, Any]] = []
    rec = raw_plan.get("recovery")
    if isinstance(rec, Mapping):
        mr = rec.get("max_retries")
        if type(mr) is int and mr > 0:
            diffs.append(
                {
                    "path": "recovery.max_retries",
                    "value": mr,
                    "supported": 0,
                    "message": "实跑模式不支持自动重试，仅允许 max_retries=0",
                }
            )
    queue = raw_plan.get("queue")
    if isinstance(queue, list):
        for idx, item in enumerate(queue):
            if not isinstance(item, Mapping):
                continue
            tk = str(item.get("task") or "")
            params = item.get("params") if isinstance(item.get("params"), Mapping) else {}
            if tk == "maze":
                if params.get("area", 0) != 0:
                    diffs.append({"path": f"queue[{idx}].params.area", "value": params.get("area"), "supported": 0, "message": "实跑仅支持当前区域 area=0"})
                if params.get("loop", 1) != 1:
                    diffs.append({"path": f"queue[{idx}].params.loop", "value": params.get("loop"), "supported": 1, "message": "实跑仅支持单轮 loop=1"})
                if params.get("hp_threshold", 30) != 30:
                    diffs.append({"path": f"queue[{idx}].params.hp_threshold", "value": params.get("hp_threshold"), "supported": 30, "message": "实跑仅支持默认阈值 30"})
            elif tk == "group":
                brs = params.get("branches") or []
                if isinstance(brs, list) and any(b in ("challenge", "rescue") for b in brs):
                    diffs.append({"path": f"queue[{idx}].params.branches", "value": brs, "supported": ["first"], "message": "实跑仅检测活动期，不支持 challenge/rescue"})
                if params.get("difficulty", "NORMAL") != "NORMAL":
                    diffs.append({"path": f"queue[{idx}].params.difficulty", "value": params.get("difficulty"), "supported": "NORMAL", "message": "实跑暂不支持指定难度出击"})
                tms = params.get("teams")
                if isinstance(tms, Mapping) and any(v != "default" for v in tms.values()):
                    diffs.append({"path": f"queue[{idx}].params.teams", "value": dict(tms), "supported": "default", "message": "实跑暂不支持指定队伍出击"})
            elif tk == "quest" and params.get("times") == -1:
                diffs.append({"path": f"queue[{idx}].params.times", "value": -1, "supported": "max 20", "message": "实跑无限推关本次最多 20 次"})
    return diffs
