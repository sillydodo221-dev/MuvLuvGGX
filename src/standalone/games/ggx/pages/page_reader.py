"""Traceable structured page and field reader for all 13 GGX tasks (F01-F05, L02)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..shared.task_base import TaskFrame

# Canonical readable field labels for UI display (never used as machine logic keys)
FIELD_LABELS: dict[str, str] = {
    "server": "区服",
    "overlay": "弹窗",
    "batch_claim": "批量领取",
    "already_claimed": "已领取",
    "reward_item": "奖励",
    "reward_qty": "数量",
    "ore_elapsed": "累计时长",
    "dig_normal_ready": "普通采掘可领",
    "dig_rapid_remaining": "快速采掘剩余",
    "dig_rapid_price": "快速采掘单价",
    "diamond_balance": "钻石余额",
    "activity_claimable": "可领取项",
    "activity_free_slots": "空位",
    "activity_running": "进行中",
    "activity_refresh_price": "刷新价格",
    "enhance_target": "强化目标",
    "enhance_level": "等级/上限",
    "enhance_material": "持有/所需材料",
    "exercise_difficulty": "演习难度",
    "exercise_remaining": "剩余次数",
    "exercise_score": "演习分数",
    "group_active": "活动状态",
    "group_branch": "压制战分支",
    "group_remaining": "剩余次数",
    "quest_stage": "当前关卡",
    "quest_target": "目标关卡",
    "quest_result": "战斗结果",
    "event_name": "当前活动",
    "event_stage": "活动关卡",
    "event_difficulty": "活动难度",
    "event_challenge_remaining": "活动挑战剩余",
    "event_missions_claimable": "活动任务可领",
    "sim_branch": "模拟战分支",
    "sim_remaining": "剩余次数",
    "daily_tab": "任务页签",
    "daily_activity": "活跃度",
    "daily_claimable": "可领取",
    "date_character": "约会角色",
    "date_remaining": "剩余次数",
    "date_affinity": "亲密度",
    "maze_area": "迷宫区域",
    "maze_floor": "当前层数",
    "maze_ore": "迷宫矿石",
    "maze_hp": "当前血量",
    "maze_price": "商品价格",
    "maze_upgrade_enabled": "自动升级",
    "maze_shop_enabled": "商店购买",
}

_SENSITIVE_MARKERS = ("密码", "password", "验证码", "账号登录", "绑定手机", "身份证")


@dataclass(frozen=True)
class PageField:
    key: str
    label: str
    value: Any
    unit: str = ""
    available: bool = True
    enabled: bool | None = None
    source: str = "frame_extra"
    box: tuple[int, int, int, int] | None = None
    score: float | None = None
    frame_id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.key,
            "label": self.label,
            "value": self.value,
            "unit": self.unit,
            "available": self.available,
            "enabled": self.enabled,
            "source": self.source,
            "box": list(self.box) if self.box is not None else None,
            "score": round(float(self.score), 4) if self.score is not None else None,
            "frame_id": self.frame_id,
        }


@dataclass(frozen=True)
class PageSnapshot:
    frame_id: int
    page: str
    subpage: str = ""
    overlay: str = ""
    tab: str = ""
    state: str = "confirmed"  # "confirmed" | "candidate" | "unknown" | "sensitive" | "blank" | "offline"
    candidates: tuple[str, ...] = ()
    missing_signals: tuple[str, ...] = ()
    conflict_signals: tuple[str, ...] = ()
    fields: tuple[PageField, ...] = ()
    evidence_texts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "page": self.page,
            "subpage": self.subpage,
            "overlay": self.overlay,
            "tab": self.tab,
            "state": self.state,
            "candidates": list(self.candidates),
            "missing_signals": list(self.missing_signals),
            "conflict_signals": list(self.conflict_signals),
            "fields": [f.to_dict() for f in self.fields],
            "evidence": list(self.evidence_texts[:12]),
        }


def _safe_texts(texts: tuple[str, ...]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for t in texts:
        low = t.lower()
        if any(m in low for m in _SENSITIVE_MARKERS):
            continue
        cleaned.append(t[:80])
    return tuple(cleaned)


def _add_field(
    out: list[PageField],
    key: str,
    value: Any,
    *,
    frame_id: int,
    unit: str = "",
    available: bool | None = None,
    enabled: bool | None = None,
    source: str = "frame_extra",
    box: Any = None,
    score: float | None = None,
) -> None:
    is_avail = (value is not None) if available is None else bool(available)
    norm_box: tuple[int, int, int, int] | None = None
    if isinstance(box, (list, tuple)) and len(box) == 4:
        try:
            norm_box = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
        except (TypeError, ValueError):
            norm_box = None
    out.append(
        PageField(
            key=key,
            label=FIELD_LABELS.get(key, key),
            value=value if is_avail else None,
            unit=unit,
            available=is_avail,
            enabled=enabled,
            source=source,
            box=norm_box,
            score=score,
            frame_id=frame_id,
        )
    )


def _extract_task_fields(frame: TaskFrame, task_hint: str, fields: list[PageField]) -> None:
    ex = frame.extra
    fid = frame.frame_id
    boxes = ex.get("boxes", {}) if isinstance(ex.get("boxes"), dict) else {}
    scores = ex.get("scores", {}) if isinstance(ex.get("scores"), dict) else {}
    sources = ex.get("sources", {}) if isinstance(ex.get("sources"), dict) else {}

    def _put(key: str, raw_key: str | None = None, *, unit: str = "", enabled: bool | None = None) -> None:
        rk = raw_key or key
        if rk in ex:
            _add_field(
                fields,
                key,
                ex.get(rk),
                frame_id=fid,
                unit=unit,
                enabled=enabled,
                source=str(sources.get(rk, "frame_extra")),
                box=boxes.get(rk),
                score=scores.get(rk),
            )

    page = frame.page_tag

    if task_hint == "launch" or page in ("title", "server_select"):
        _put("server", "region")
        if "current_server" in ex:
            _put("server", "current_server")

    if task_hint == "rank" or page in ("rank_page", "reward"):
        has_batch = frame.has_any("批量领取") or ("batch_claim" in ex)
        if has_batch:
            _add_field(
                fields,
                "batch_claim",
                "批量领取" if not ex.get("already_claimed") else "已领取",
                frame_id=fid,
                enabled=not bool(ex.get("already_claimed", False)),
                source=str(sources.get("batch_claim", "ocr_and_color")),
                box=boxes.get("batch_claim"),
                score=scores.get("batch_claim"),
            )
        _put("already_claimed")
        _put("reward_item", "item")
        _put("reward_qty", "quantity")

    if task_hint == "dig" or page in ("dig_panel", "dig_confirm", "dig_rapid_confirm"):
        _put("ore_elapsed", "elapsed_h", unit="h")
        _put("dig_normal_ready", "normal_claimable" if "normal_claimable" in ex else "normal_ready")
        _put("dig_rapid_remaining", "remaining" if "remaining" in ex else "rapid_remaining")
        _put("dig_rapid_price", "diamond_cost" if "diamond_cost" in ex else "price", unit="钻")
        _put("diamond_balance", "diamonds", unit="钻")

    if task_hint == "activity" or page in ("activity_list", "activity_dispatch"):
        _put("activity_claimable", "claimable")
        _put("activity_free_slots", "free_slots")
        _put("activity_running", "running")
        _put("activity_refresh_price", "refresh_price", unit="钻")

    if task_hint == "enhance" or page in ("level_link", "enhance_page", "enhance_confirm"):
        _put("enhance_target", "target")
        _put("enhance_level", "level")
        _put("enhance_material", "material")

    if task_hint == "exercise" or page in ("exercise_list", "exercise_prep"):
        _put("exercise_difficulty", "difficulty")
        _put("exercise_remaining", "remaining")
        _put("exercise_score", "score")

    if task_hint == "group" or page in ("group_hub", "group_prep"):
        _put("group_active", "active")
        _put("group_branch", "branch")
        _put("group_remaining", "remaining")

    if task_hint == "quest" or page in ("quest_prep", "story", "battle_result"):
        _put("quest_stage", "stage")
        _put("quest_target", "expected_stage")
        _put("quest_result", "result")

    if task_hint == "event" or page in ("event_hub", "event_story", "event_challenge", "event_missions"):
        _put("event_name", "event_name")
        _put("event_difficulty", "difficulty")
        _put("event_stage", "stage")
        _put("event_challenge_remaining", "challenge_remaining" if "challenge_remaining" in ex else "remaining")
        _put("event_missions_claimable", "missions_claimable")

    if task_hint == "sim" or page in ("sim_branch_list", "sim_prep"):
        _put("sim_branch", "branch")
        _put("sim_remaining", "remaining")

    if task_hint == "daily" or page == "daily_tab":
        _put("daily_tab", "tab")
        _put("daily_activity", "activity")
        if "pink_claim_enabled" in ex:
            _add_field(
                fields,
                "daily_claimable",
                bool(ex.get("pink_claim_enabled")),
                frame_id=fid,
                enabled=bool(ex.get("pink_claim_enabled")),
                source="ocr_and_color",
            )

    if task_hint == "date" or page in ("date_campus", "date_char", "date_result"):
        _put("date_character", "character")
        _put("date_remaining", "remaining")
        _put("date_affinity", "affinity")

    if task_hint == "maze" or page in ("maze_lobby", "maze_map", "maze_shop"):
        _put("maze_area", "current_area" if "current_area" in ex else "area")
        _put("maze_floor", "floor")
        _put("maze_ore", "balance" if "balance" in ex else "ore")
        _put("maze_hp", "hp")
        _put("maze_price", "price")
        if "auto_upgrade" in ex:
            _put("maze_upgrade_enabled", "auto_upgrade")
        if "shop_buy" in ex:
            _put("maze_shop_enabled", "shop_buy")


def read_page_snapshot(
    frame: TaskFrame,
    *,
    task_hint: str = "",
) -> PageSnapshot:
    """Build a structured, redacted, traceable PageSnapshot from a TaskFrame."""
    safe_texts = _safe_texts(frame.texts)
    page = frame.page_tag or "unknown"
    overlay = ""
    tab = str(frame.extra.get("tab", "")) if frame.extra.get("tab") else ""
    subpage = str(frame.extra.get("subpage", "")) if frame.extra.get("subpage") else ""
    state = "confirmed"
    candidates: list[str] = []
    missing: list[str] = []
    conflicts: list[str] = []

    if frame.is_blank:
        return PageSnapshot(
            frame_id=frame.frame_id,
            page="blank",
            state="blank",
            missing_signals=("frame_blank",),
            evidence_texts=(),
        )
    if frame.page_tag == "offline":
        return PageSnapshot(
            frame_id=frame.frame_id,
            page="offline",
            overlay="network_disconnect",
            state="offline",
            evidence_texts=safe_texts,
        )
    if frame.page_tag in ("login_form", "sensitive") or any(
        any(m in t.lower() for m in _SENSITIVE_MARKERS) for t in frame.texts
    ):
        return PageSnapshot(
            frame_id=frame.frame_id,
            page="sensitive_masked",
            state="sensitive",
            conflict_signals=("sensitive_input_detected",),
            evidence_texts=(),
        )

    if frame.page_tag == "reward":
        overlay = "reward"
    elif frame.page_tag == "menu" or frame.has_any("各项设置", "返回标题界面"):
        overlay = "menu"
        conflicts.append("blocker_menu")
    elif frame.has_any("CAUTION") and frame.page_tag != "story":
        overlay = "caution"
        conflicts.append("blocker_caution")
    elif frame.page_tag == "quest_detail" or frame.extra.get("title_in_top_left"):
        conflicts.append("detail_not_list")
        candidates.append("quest_detail")

    if page == "unknown":
        state = "unknown"
        missing.append("page_tag_unrecognized")

    fields: list[PageField] = []
    _extract_task_fields(frame, task_hint, fields)

    # Check if key count field is explicitly missing/occluded
    for key in ("remaining", "price"):
        if key in frame.extra and frame.extra.get(key) is None:
            missing.append(f"{key}_occluded")

    return PageSnapshot(
        frame_id=frame.frame_id,
        page=page,
        subpage=subpage,
        overlay=overlay,
        tab=tab,
        state=state,
        candidates=tuple(candidates),
        missing_signals=tuple(missing),
        conflict_signals=tuple(conflicts),
        fields=tuple(fields),
        evidence_texts=safe_texts,
    )
