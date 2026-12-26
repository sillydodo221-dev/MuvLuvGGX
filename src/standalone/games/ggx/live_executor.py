"""Real-device observe & live execution engine for GGX tasks.

Every device write goes strictly through UserWriterLock -> WriteGate -> LedgerStore.
Zero-diamond guard refuses paid spend confirmations globally; flash-sale popups are
only ever closed via explicit close/cancel controls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

import cv2
import numpy as np

from ...adapters.adb import BoundDevice, discover_adb_paths
from ...adapters.capture import CaptureError, CapturedFrame, ReadonlyAdbProbe
from ...adapters.device_lock import UserWriterLock, WriterLockError
from ...adapters.ledger import LedgerError, LedgerStore, PendingOperationError, default_ledger_path
from ...adapters.live_driver import is_blank_frame, make_fast_tap_status_callback
from ...adapters.vision.ocr import OcrEngine
from ...adapters.vision.template import match_template
from ...adapters.vision.types import Box, Region, TemplateMatch, TextMatch, VisionStatus
from ...contracts import QueueItem, TaskStatus
from ...engine.cadence import CadenceScheduler
from ...engine.cancel import CancelCoordinator
from ...engine.dispatch import (
    DELIVERY_NOT_SENT,
    DELIVERY_SENT_OK,
    DELIVERY_SENT_UNKNOWN,
    LAUNCH_APP_PERMISSION,
    PILOT_RETURN_HOME_PERMISSION,
    WriteGate,
    WriteIntent,
)
from ...engine.policy import IdentityGuard, PermissionPhase
from ...engine.session import ItemOutcome, RunSession
from ...engine.steps import CancelToken
from .catalog import DAILY_CHILD_TASKS
from .pages.home import (
    DEFAULT_GAME_PACKAGE,
    NAV_HOME_THRESHOLD,
    ROI_NAV_HOME,
    FrameObservation,
    PageClassification,
    classify_frame,
    find_dig_cart_target,
)
from .pages.page_reader import read_page_snapshot
from .shared.battle import classify_battle_result
from .shared.popup import classify_popup, has_network_error
from .shared.rules import (
    EnhanceObservation,
    RankObservation,
    decide_enhance_post_upgrade,
    decide_enhance_pre_upgrade,
    decide_rank_entry,
    decide_rank_post_claim,
    decide_rank_pre_claim,
)
from .shared.task_base import TaskFrame, default_period_key
from .tasks.maze import AreaSelector, choose_floor_route

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
NAV_PERM = "live.nav"
BACK_BTN_XY = (54, 37)
DEFAULT_NAV_HOME_XY = (1088, 35)
LEVELS_TAB_XY = (774, 671)
HOME_TASKS_XY = (1226, 246)
HOME_STUDENTS_XY = (883, 682)
HOME_GUILD_XY = (540, 671)
HOME_DIG_CART_FALLBACK_XY = (965, 578)
REWARD_DISMISS_XY = (638, 648)
SKIP_BTN_XY = (1200, 66)
NEXT_BTN_XY = (1152, 668)
BATTLE_START_XY = (1160, 677)
LEVEL_UP_DISMISS_XY = (634, 232)

# Global diamond-spend hard guard keywords
PAID_CONFIRM_KEYWORDS: tuple[str, ...] = (
    "是否消耗",
    "确认购买",
    "购买确认",
    "付费钻石",
    "消耗钻石",
    "补充次数",
    "现在购买",
    "購買確認",
    "確認購買",
    "付費鑽石",
    "消耗鑽石",
)
FLASH_SALE_KEYWORDS: tuple[str, ...] = (
    "限时抢购",
    "限時搶購",
    "限时礼包",
    "限時禮包",
    "特惠礼包",
    "FLASH SALE",
    "FLASHSALE",
)
SAFE_CLOSE_KEYWORDS: tuple[str, ...] = ("取消", "关闭", "關閉", "CLOSE", "CANCEL", "×", "X")
NON_EVENT_WORDS: tuple[str, ...] = ("非活动期间", "非活動期間", "未开放", "未開放", "活动已结束", "活動已結束")
DIAMOND_ROI = Region(720, 10, 210, 70)
REMAINING_NUM_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
REMAINING_CN_RE = re.compile(r"(?:今日还剩|还剩|剩余(?:次数)?[：:\s]*)(\d+)\s*次?")
STAGE_RE = re.compile(r"(\d+)\s*[-－]\s*(\d+)")
AREA_RE = re.compile(r"(?:AREA|区域|區域|区|區)?\s*\[?\s*(\d{1,3})\s*\]?", re.IGNORECASE)
LV_RE = re.compile(r"(?:LV|Lv|lv|等级|等級)\.?\s*(\d{1,3})")


def _parse_remaining_count(text: str) -> int | None:
    m = REMAINING_CN_RE.search(text)
    if m:
        return int(m.group(1))
    m2 = REMAINING_NUM_RE.search(text)
    if m2:
        return int(m2.group(1))
    return None


def resolve_resource_dir(explicit: str | Path | None = None) -> Path:
    """Locate GGX resource directory cleanly across dev repo and portable installs."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_res = os.environ.get("MUV_RESOURCE_DIR")
    if env_res:
        candidates.append(Path(env_res))
    here = Path(__file__).resolve()
    candidates.append(Path.cwd() / "resource")
    for idx in (4, 5, 6, 3):
        if len(here.parents) > idx:
            candidates.append(here.parents[idx] / "resource")
    for cand in candidates:
        if (cand / "model" / "ocr" / "det.onnx").is_file():
            return cand
    return candidates[0] if candidates else Path("resource")


def _box_in_roi(box: Box, roi: Region) -> bool:
    cx, cy = box.center()
    return roi.x <= cx <= roi.x + roi.w and roi.y <= cy <= roi.y + roi.h


def _parse_int_text(text: str) -> int | None:
    digits = re.sub(r"[^0-9]", "", text)
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def is_pink_or_active_button(image_bgr: Any, box: Box, *, min_sat: float = 48.0, min_val: float = 120.0) -> bool:
    """Distinguish active colored (pink/blue/orange) buttons from grey disabled buttons."""
    arr = np.asarray(image_bgr)
    if arr.ndim != 3 or arr.shape[2] < 3:
        return False
    h, w = arr.shape[:2]
    x1 = max(0, min(w - 1, box.x - 10))
    y1 = max(0, min(h - 1, box.y - 6))
    x2 = max(x1 + 1, min(w, box.x + box.w + 10))
    y2 = max(y1 + 1, min(h, box.y + box.h + 6))
    patch = arr[y1:y2, x1:x2]
    if patch.size == 0:
        return False
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    sat_ratio = float((hsv[:, :, 1] >= min_sat).mean())
    val_mean = float(hsv[:, :, 2].mean())
    return sat_ratio >= 0.12 and val_mean >= min_val


def _is_active_pink(image_bgr: Any, box: Box) -> bool:
    """Calibrated threshold distinguishing active pink buttons from dimmed/grey disabled ones."""
    return is_pink_or_active_button(image_bgr, box, min_sat=110.0, min_val=175.0)


_CONFIRMED_NOT_SENT_REASONS: tuple[str, ...] = (
    "tap_failed",
    "team_not_loaded",
    "event_start_not_sent",
    "write_callback_failed",
    "permission_denied",
    "frame_already_consumed",
    "intent_deadline_expired",
    "stale_or_invalid_frame",
    "missing_or_invalid_frame",
    "identity_denied",
    "observe_mode_no_write",
    "manual_not_sent",
    "checked_balance_unchanged",
)


def _is_confirmed_not_sent_reason(reason: str) -> bool:
    low = (reason or "").strip().lower()
    return any(low == p or low.startswith(p + ":") or low.startswith(p) for p in _CONFIRMED_NOT_SENT_REASONS)


def _is_sensitive_form_text(joined_text: str) -> bool:
    low = (joined_text or "").lower()
    return any(m in low for m in ("输入密码", "密码", "password", "验证码", "绑定手机", "账号登录", "邮箱"))


def _is_unusable_post_frame(lf: "LiveFrame", *, min_frame_id: int = 0) -> bool:
    if lf.read_error or lf.is_blank or lf.frame_id <= min_frame_id:
        return True
    return lf.classification.page in (
        "blocker:loading",
        "blocker:wrong_foreground",
        "blocker:read_error",
        "blocker:blank",
        "blocker:network_error",
        "blocker:login_or_title",
    )


def _has_explicit_reward_popup(lf: "LiveFrame") -> bool:
    return lf.has_any("获得了以下奖励", "获得奖励", "报酬获得", "获得道具", "获得物品", "领取成功")


def _tap_delivery(
    live: "LiveRuntimeSession",
    lf: "LiveFrame",
    x: int,
    y: int,
    *,
    detail: str,
    permission_key: str,
    item_id: str = "",
    task: str = "",
    allow_paid_override: bool = False,
    force_adb: bool = False,
) -> tuple[str, str]:
    if isinstance(live, LiveRuntimeSession):
        return live.tap_delivery(
            lf, x, y,
            detail=detail, permission_key=permission_key, item_id=item_id, task=task,
            allow_paid_override=allow_paid_override, force_adb=force_adb,
        )
    ok_t, rsn = live.tap(
        lf, x, y,
        detail=detail, permission_key=permission_key, item_id=item_id, task=task,
    )
    if rsn == DELIVERY_SENT_UNKNOWN or getattr(live, "last_tap_status", None) == DELIVERY_SENT_UNKNOWN:
        return DELIVERY_SENT_UNKNOWN, rsn
    if ok_t:
        return DELIVERY_SENT_OK, rsn
    return DELIVERY_NOT_SENT, rsn


def is_safe_close_detail(detail: str) -> bool:
    """Only explicitly verified close/cancel button actions may pass guard checks."""
    return detail in (
        "flash_sale_close_verified",
        "paid_offer_cancel_verified",
        "paid_popup_close_verified",
    )


@dataclass
class LiveFrame:
    """Single captured and analyzed real-device frame."""

    frame_id: int
    image_bgr: Any
    serial: str
    foreground_package: str
    texts: tuple[TextMatch, ...]
    nav_home_match: TemplateMatch | None
    nav_home_template_available: bool
    classification: PageClassification
    obs: FrameObservation
    is_blank: bool = False
    read_error: str = ""
    backend: str = ""
    capture_ms: int = 0
    ocr_ms: int = 0
    timestamp: float = field(default_factory=time.monotonic)
    generation: int | None = None
    captured_mono_ms: int | None = None

    @property
    def joined_text(self) -> str:
        return " ".join(t.text for t in self.texts if t.text)

    def has_any(self, *keywords: str) -> bool:
        joined = self.joined_text
        upper = joined.upper()
        return any((k in joined or k.upper() in upper) for k in keywords)

    def find_text(self, *keywords: str, roi: Region | None = None, exact: bool = False) -> TextMatch | None:
        for tm in self.texts:
            if roi is not None and not _box_in_roi(tm.box, roi):
                continue
            txt = tm.text.strip()
            for kw in keywords:
                if exact:
                    if txt == kw or re.sub(r"\s+", "", txt) == re.sub(r"\s+", "", kw):
                        return tm
                elif kw in txt or kw.upper() in txt.upper():
                    return tm
        return None

    def find_all_text(self, *keywords: str, roi: Region | None = None) -> list[TextMatch]:
        out: list[TextMatch] = []
        for tm in self.texts:
            if roi is not None and not _box_in_roi(tm.box, roi):
                continue
            txt = tm.text.strip()
            if any(kw in txt or kw.upper() in txt.upper() for kw in keywords):
                out.append(tm)
        return out

    def to_task_frame(self, page_tag: str = "", extra: Mapping[str, Any] | None = None) -> TaskFrame:
        tpls = ("nav_home.png",) if self.nav_home_match is not None else ()
        return TaskFrame(
            frame_id=self.frame_id,
            texts=tuple(t.text for t in self.texts),
            page_tag=page_tag or self.classification.page,
            templates=tpls,
            foreground_package=self.foreground_package,
            serial=self.serial,
            is_blank=self.is_blank,
            extra=dict(extra or {}),
        )


def check_diamond_guard(frame: LiveFrame, detail: str) -> tuple[bool, str]:
    """Global hard guard preventing accidental diamond spending or flash-sale purchases."""
    joined = frame.joined_text
    upper = joined.upper()
    has_paid = any(kw in joined or kw.upper() in upper for kw in PAID_CONFIRM_KEYWORDS)
    has_sale = any(kw in joined or kw.upper() in upper for kw in FLASH_SALE_KEYWORDS)
    if has_paid and not is_safe_close_detail(detail):
        return False, "diamond_spend_guard_blocked"
    if has_sale and not is_safe_close_detail(detail):
        return False, "flash_sale_guard_blocked"
    return True, ""


class LiveRuntimeSession:
    """Owns device probe, OCR engine, writer lock, WriteGate, and ledger for one observe/live run."""

    def __init__(
        self,
        *,
        mode: str,
        serial: str,
        adb_path: str | Path = "",
        resource_dir: str | Path | None = None,
        ledger_path: str | Path | None = None,
        capture_mode: str = "auto",
        mumu_vm_index: int = 0,
        ocr_fast_mode: bool = True,
        ocr_threads: int = 0,
        allowed_tasks: Sequence[str] = (),
        allowed_capabilities: Sequence[str] = (),
        cadence: CadenceScheduler | None = None,
        cancel_token: CancelToken | None = None,
        cancel_coord: CancelCoordinator | None = None,
        event_sink: Callable[[str, dict[str, Any]], None] | None = None,
        expected_package: str = DEFAULT_GAME_PACKAGE,
        generation: int = 1,
        run_id: str = "r_live",
        plan_digest: str = "",
        period_key: str = "",
        anon_account_id: str = "acct_live_local",
        region: str = "",
        operator_confirmed: bool = True,
        region_verified: bool = False,
        clock_ms: Callable[[], int] | None = None,
        frame_ttl_ms: int = 8000,
        daily_roi_precheck: bool = False,
    ) -> None:
        if mode not in ("observe", "live"):
            raise ValueError(f"Unsupported live session mode: {mode}")
        self.mode = mode
        self.serial = str(serial).strip()
        self._clock_ms = (lambda: int(time.monotonic() * 1000)) if clock_ms is None else clock_ms
        self.frame_ttl_ms = max(1, int(frame_ttl_ms))
        self.daily_roi_precheck = bool(daily_roi_precheck)
        self.adb_path = self._resolve_adb(adb_path)
        self.resource_dir = resolve_resource_dir(resource_dir)
        self.ledger_path = Path(ledger_path) if ledger_path else (default_ledger_path("live") if mode == "live" else None)
        self.capture_mode = capture_mode or "auto"
        self.mumu_vm_index = int(mumu_vm_index)
        self.ocr_fast_mode = bool(ocr_fast_mode)
        self.ocr_threads = int(ocr_threads) if int(ocr_threads) > 0 else None
        self.allowed_tasks = frozenset(allowed_tasks)
        self.allowed_capabilities = frozenset(allowed_capabilities)
        self.daily_attempted: set[str] = set()
        self.cadence = CadenceScheduler() if cadence is None else cadence
        self.cancel_token = CancelToken() if cancel_token is None else cancel_token
        self.cancel_coord = cancel_coord
        self.event_sink = event_sink
        self.expected_package = expected_package
        self.generation = int(generation)
        self.run_id = run_id
        self.plan_digest = str(plan_digest or "")
        self.period_key = period_key or default_period_key()
        self.anon_account_id = anon_account_id
        self.region = region
        self.operator_confirmed = bool(operator_confirmed)
        self.identity = IdentityGuard(
            session_id=f"{run_id}_g{generation}",
            bound_serial=self.serial,
            target_region_kind=("server" if region else ""),
            target_region_name=region,
            generation=self.generation,
        )
        if self.region and region_verified:
            self.identity.verify_region("server", self.region, frame_id=0, token_gen=self.generation)
        acct_known = bool(self.anon_account_id.strip()) and self.anon_account_id.strip().lower() not in ("unknown", "unconfirmed")
        if self.operator_confirmed and acct_known:
            self.identity.confirm_operator_identity(serial=self.serial, token_gen=self.generation)

        self.bound = BoundDevice(
            adb_path=self.adb_path,
            serial=self.serial,
            state="device",
            model="",
            session_id=f"{run_id}_g{generation}",
        )
        self.probe: ReadonlyAdbProbe | None = None
        self.ocr: OcrEngine | None = None
        self.lock: UserWriterLock | None = None
        self.gate: WriteGate | None = None
        self.ledger: LedgerStore | None = None
        self.nav_home_tpl: Path | None = None
        self.level_rank_tpl: Path | None = None
        self.dig_cart_tpl: Path | None = None
        self.victory_tpl: Path | None = None
        self._date_avatar_tpls: list[tuple[str, np.ndarray]] | None = None
        self.total_writes = 0
        self.driver_calls = 0
        self.sent_ok_writes = 0
        self.sent_unknown_writes = 0
        self.last_tap_status: str = DELIVERY_NOT_SENT
        self._write_frozen_reason: str = ""
        self.last_diamonds: int | None = None
        self._last_page_emitted = ""
        self._closed = False
        self._entered = False
        self._last_cycle_start_ms: int | None = None
        self._latest_capture_serial: str = ""
        self._latest_capture_generation: int = self.generation
        self._latest_capture_frame_id: int = 0
        self._latest_capture_mono_ms: int = 0
        self._latest_capture_foreground: str = ""
        self._latest_capture_valid: bool = False

    @staticmethod
    def _resolve_adb(adb_path: str | Path) -> Path:
        raw = str(adb_path or "").strip()
        if raw and Path(raw).is_file():
            return Path(raw)
        found = discover_adb_paths(raw)
        if not found:
            raise RuntimeError("未找到 adb.exe，请先在设置中配置 ADB 路径")
        return found[0]

    def __enter__(self) -> "LiveRuntimeSession":
        self.open()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def open(self) -> None:
        if self._entered:
            return
        self._entered = True
        img_dir = self.resource_dir / "image"
        for attr, rel in (
            ("nav_home_tpl", "nav_home.png"),
            ("level_rank_tpl", "level_rank.png"),
            ("dig_cart_tpl", "home_dig_cart.png"),
            ("victory_tpl", "sim/victory.png"),
        ):
            p = img_dir / rel
            setattr(self, attr, p if p.is_file() else None)

        try:
            if self.mode == "live":
                # A01: Acquire exclusive writer lock BEFORE inspecting ledger pending ops
                self.lock = UserWriterLock()
                self.lock.acquire(
                    session_id=self.bound.session_id,
                    generation=self.generation,
                    serial=self.bound.serial,
                    adb_path=str(self.bound.adb_path),
                )
                target_db = self.ledger_path if self.ledger_path is not None else default_ledger_path("live")
                self.ledger = LedgerStore(target_db, mode="live")
                pending = self.ledger.list_pending()
                if pending:
                    raise RuntimeError(f"pending_ledger_blocked:{pending[0].operation_id}")

            self.probe = ReadonlyAdbProbe(
                self.bound,
                capture_mode=self.capture_mode,
                mumu_vm_index=self.mumu_vm_index,
            )
            self.ocr = OcrEngine(
                self.resource_dir,
                intra_op_threads=self.ocr_threads,
            )

            if self.mode == "live":
                assert self.lock is not None
                perms = {PILOT_RETURN_HOME_PERMISSION, NAV_PERM, LAUNCH_APP_PERMISSION}
                perms.update(f"live.{t}" for t in self.allowed_tasks)
                self.gate = WriteGate(
                    lock=self.lock,
                    bound_serial=self.bound.serial,
                    expected_package=self.expected_package,
                    generation=self.generation,
                    cancel_token=self.cancel_token,
                    granted_permissions=frozenset(perms),
                    write_cb=make_fast_tap_status_callback(
                        self.bound,
                        mumu_ipc=self.probe.mumu_ipc,
                        cancel_token=self.cancel_token,
                    ),
                    clock_ms=self._clock_ms,
                )
                if self.cancel_coord is not None:
                    self.cancel_coord.register_write_revoker(self.gate.revoke)
                    ledger_ref = self.ledger
                    self.cancel_coord.register_pending_ops_provider(
                        lambda: [r.operation_id for r in ledger_ref.list_pending()] if ledger_ref is not None else []
                    )
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.probe is not None:
            try:
                self.probe.close()
            except Exception:
                pass
            self.probe = None
        if self.lock is not None:
            try:
                self.lock.release()
            except Exception:
                pass
            self.lock = None
        if self.ledger is not None:
            try:
                self.ledger.close()
            except Exception:
                pass
            self.ledger = None
        self.gate = None
        self.ocr = None

    def emit(self, ev_type: str, payload: dict[str, Any]) -> None:
        if self.event_sink is not None:
            try:
                self.event_sink(ev_type, payload)
            except Exception:
                pass

    def scoped_op_id(self, task_kind: str, target: str, suffix: str = "") -> str:
        base = f"{self.anon_account_id}:{(self.region or 'default').replace(':', '_')}:{self.period_key}:{task_kind}:{target}"
        return f"{base}:{suffix}" if suffix else base

    def on_relogin(self) -> None:
        self.identity.on_relogin()

    def on_region_change(self, new_region: str | None = None) -> None:
        if new_region is not None:
            self.region = str(new_region).strip()
            self.identity.state.target_region_kind = "server" if self.region else ""
            self.identity.state.target_region_name = self.region
        self.identity.on_region_change()

    def on_reconnect(self, new_serial: str) -> None:
        self.identity.on_reconnect(str(new_serial).strip())

    def verify_region(self, observed_kind: str, observed_name: str, *, frame_id: int) -> bool:
        return self.identity.verify_region(
            observed_kind,
            observed_name,
            frame_id=frame_id,
            token_gen=self.identity.state.generation,
        )

    def reconfirm_identity(self, *, serial: str | None = None) -> bool:
        target_serial = self.serial if serial is None else str(serial).strip()
        acct_known = bool(self.anon_account_id.strip()) and self.anon_account_id.strip().lower() not in ("unknown", "unconfirmed")
        if not acct_known:
            return False
        ok = self.identity.confirm_operator_identity(
            serial=target_serial,
            token_gen=self.identity.state.generation,
        )
        if ok:
            self.serial = target_serial
            self.generation = self.identity.state.generation
            if self.gate is not None:
                self.gate.generation = self.generation
                self.gate.bound_serial = self.serial
        return ok

    def _check_identity_for_action(
        self,
        *,
        permission_key: str,
        current_serial: str,
        detail: str,
        frame_id: int,
        item_id: str,
        task: str,
    ) -> tuple[bool, str]:
        phase = (
            PermissionPhase.LAUNCH_NAV
            if permission_key in (NAV_PERM, PILOT_RETURN_HOME_PERMISSION, LAUNCH_APP_PERMISSION)
            else PermissionPhase.BUSINESS
        )
        if phase == PermissionPhase.BUSINESS:
            acct = self.anon_account_id.strip().lower()
            if not acct or acct in ("unknown", "unconfirmed"):
                reason = "identity_denied:unknown_anon_account"
                self.last_tap_status = DELIVERY_NOT_SENT
                self.emit(
                    "decision",
                    {
                        "item_id": item_id,
                        "task": task,
                        "frame_id": frame_id,
                        "intent": f"identity_blocked:{detail}",
                        "reason": reason,
                        "device_writes": 0,
                    },
                )
                return False, reason
        dec = self.identity.check_permission(
            phase,
            current_serial=current_serial,
            token_gen=self.generation,
        )
        if not dec.allowed:
            reason = f"identity_denied:{dec.reason}"
            self.last_tap_status = DELIVERY_NOT_SENT
            self.emit(
                "decision",
                {
                    "item_id": item_id,
                    "task": task,
                    "frame_id": frame_id,
                    "intent": f"identity_blocked:{detail}",
                    "reason": reason,
                    "device_writes": 0,
                },
            )
            return False, reason
        return True, "ok"

    def begin_business_op(
        self,
        task_kind: str,
        target: str,
        *,
        item_id: str,
        expected_cost: int = 0,
        pre_evidence: str = "",
        allow_linked_retry: bool = True,
    ) -> tuple[str, str]:
        """Begin a business op strictly keyed by (account, region, period, task, target).

        Only allows linked retries (:retryN) when the prior rejection explicitly confirmed non-delivery.
        """
        base_op_id = self.scoped_op_id(task_kind, target)
        st = self.begin_op(
            base_op_id,
            task_kind,
            target,
            item_id=item_id,
            expected_cost=expected_cost,
            pre_evidence=pre_evidence,
        )
        if st in ("CREATED", "ALREADY_CONFIRMED"):
            return st, base_op_id
        if st == "PREVIOUSLY_REJECTED" and allow_linked_retry and self.ledger is not None:
            prev = self.ledger.get(base_op_id)
            if prev is None or prev.status != "REJECTED":
                return st, base_op_id
            for attempt in range(1, 10):
                prev_reason = prev.manual_reason or prev.reason
                if not _is_confirmed_not_sent_reason(prev_reason):
                    return "REJECTED_NOT_RETRYABLE", prev.operation_id
                retry_op_id = f"{base_op_id}:retry{attempt}"
                linked_ev = f"{pre_evidence};linked_retry_of={prev.operation_id}" if pre_evidence else f"linked_retry_of={prev.operation_id}"
                st_r = self.begin_op(
                    retry_op_id,
                    task_kind,
                    target,
                    item_id=item_id,
                    expected_cost=expected_cost,
                    pre_evidence=linked_ev,
                )
                if st_r in ("CREATED", "ALREADY_CONFIRMED"):
                    return st_r, retry_op_id
                if st_r != "PREVIOUSLY_REJECTED":
                    return st_r, retry_op_id
                nxt = self.ledger.get(retry_op_id)
                if nxt is None:
                    return st_r, retry_op_id
                prev = nxt
            return "REJECTED_RETRY_LIMIT", base_op_id
        return st, base_op_id

    def begin_op(self, op_id: str, task_kind: str, target: str, *, item_id: str, expected_cost: int = 0, pre_evidence: str = "") -> str:
        if self.mode == "live" and self.ledger is None:
            raise LedgerError("live_ledger_unavailable")
        if self.ledger is None:
            return "CREATED"
        status, _rec = self.ledger.begin_pending(
            operation_id=op_id,
            run_id=self.run_id,
            item_id=item_id,
            anon_account_id=self.anon_account_id,
            region=self.region,
            serial=self.serial,
            task_kind=task_kind,
            target=target,
            period_key=self.period_key,
            expected_cost=expected_cost,
            pre_evidence=pre_evidence,
        )
        if status in ("CREATED", "PENDING_RESUME") and self.cancel_coord is not None:
            self.cancel_coord.record_inflight_write(op_id)
        return status

    def confirm_op(self, op_id: str, *, actual_cost: int = 0, ops_count: int = 1, items_count: int = 1, post_evidence: str = "", reason: str = "verified") -> None:
        if self.ledger is not None:
            self.ledger.confirm(
                op_id,
                actual_cost=actual_cost,
                ops_count=ops_count,
                items_count=items_count,
                post_evidence=post_evidence,
                reason=reason,
            )
        if self.cancel_coord is not None:
            self.cancel_coord.clear_inflight_write(op_id)

    def reject_op(self, op_id: str, *, reason: str, post_evidence: str = "") -> None:
        if self.ledger is not None:
            self.ledger.reject(op_id, reason=reason, post_evidence=post_evidence)
        if self.cancel_coord is not None:
            self.cancel_coord.clear_inflight_write(op_id)

    def unknown_op(self, op_id: str, *, reason: str, post_evidence: str = "") -> None:
        if self.ledger is not None:
            self.ledger.mark_unknown(op_id, reason=reason, post_evidence=post_evidence)
        if self.cancel_coord is not None:
            self.cancel_coord.record_inflight_write(op_id)

    def sleep_cancellable(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning False immediately if cancelled."""
        end = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < end:
            if self.cancel_token.is_cancelled:
                return False
            time.sleep(min(0.1, max(0.0, end - time.monotonic())))
        return not self.cancel_token.is_cancelled

    def capture_and_read(
        self,
        *,
        task_hint: str = "",
        item_id: str = "",
        fast: bool | None = None,
        min_ocr_score: float = 0.45,
        save_path: Path | None = None,
        emit_event: bool = True,
    ) -> LiveFrame:
        assert self.probe is not None and self.ocr is not None
        if self._last_cycle_start_ms is not None:
            self.cadence.wait_until_next(
                cycle_start_ms=self._last_cycle_start_ms,
                cancel_token=self.cancel_token,
            )
        self._last_cycle_start_ms = int(time.monotonic() * 1000)

        t0 = time.perf_counter()
        cap_mono_ms = self._clock_ms()
        try:
            cframe = self.probe.capture_frame(read_foreground=True)
        except CaptureError as exc:
            self._latest_capture_serial = self.serial
            self._latest_capture_generation = self.generation
            self._latest_capture_frame_id = 0
            self._latest_capture_mono_ms = cap_mono_ms
            self._latest_capture_foreground = ""
            self._latest_capture_valid = False
            obs = FrameObservation(
                frame_id=0,
                device_serial=self.serial,
                foreground_package="",
                read_error=str(exc),
                source="live",
            )
            cls = classify_frame(obs, expected_package=self.expected_package)
            return LiveFrame(
                frame_id=0,
                image_bgr=None,
                serial=self.serial,
                foreground_package="",
                texts=(),
                nav_home_match=None,
                nav_home_template_available=self.nav_home_tpl is not None,
                classification=cls,
                obs=obs,
                read_error=str(exc),
                backend=getattr(self.probe, "last_backend", ""),
                generation=self.generation,
                captured_mono_ms=cap_mono_ms,
            )
        cap_ms = int((time.perf_counter() - t0) * 1000)

        # T06: Strictly gate non-game and unknown foreground BEFORE saving, template matching, or OCR!
        if cframe.foreground_package != self.expected_package:
            self._latest_capture_serial = cframe.serial
            self._latest_capture_generation = self.generation
            self._latest_capture_frame_id = int(cframe.frame_id)
            self._latest_capture_mono_ms = cap_mono_ms
            self._latest_capture_foreground = cframe.foreground_package
            self._latest_capture_valid = False
            obs = FrameObservation(
                frame_id=cframe.frame_id,
                device_serial=cframe.serial,
                foreground_package=cframe.foreground_package,
                texts=(),
                source="live",
            )
            cls = classify_frame(obs, expected_package=self.expected_package)
            lf_blocked = LiveFrame(
                frame_id=cframe.frame_id,
                image_bgr=None,
                serial=cframe.serial,
                foreground_package=cframe.foreground_package,
                texts=(),
                nav_home_match=None,
                nav_home_template_available=self.nav_home_tpl is not None,
                classification=cls,
                obs=obs,
                backend=getattr(self.probe, "last_backend", ""),
                capture_ms=cap_ms,
                generation=self.generation,
                captured_mono_ms=cap_mono_ms,
            )
            if emit_event and cls.page != self._last_page_emitted:
                self._last_page_emitted = cls.page
                self.emit(
                    "page_changed",
                    {
                        "item_id": item_id,
                        "task": task_hint,
                        "frame_id": lf_blocked.frame_id,
                        "page": cls.page,
                        "state": "candidate",
                        "overlay": cls.page,
                        "missing_signals": [],
                        "conflict_signals": [],
                        "evidence": [],
                        "capture_ms": cap_ms,
                        "ocr_ms": 0,
                        "backend": lf_blocked.backend,
                    },
                )
            return lf_blocked

        img = cframe.image_bgr
        if save_path is not None:
            save_path.parent.mkdir(parents=True, exist_ok=True)
            ext = save_path.suffix.lower() or ".png"
            ok_enc, buf = cv2.imencode(ext, img)
            if ok_enc:
                save_path.write_bytes(buf.tobytes())

        blank = is_blank_frame(img)
        if blank:
            self._latest_capture_serial = cframe.serial
            self._latest_capture_generation = self.generation
            self._latest_capture_frame_id = int(cframe.frame_id)
            self._latest_capture_mono_ms = cap_mono_ms
            self._latest_capture_foreground = cframe.foreground_package
            self._latest_capture_valid = False
            obs = FrameObservation(
                frame_id=cframe.frame_id,
                device_serial=cframe.serial,
                foreground_package=cframe.foreground_package,
                is_blank=True,
                source="live",
            )
            cls = classify_frame(obs, expected_package=self.expected_package)
            return LiveFrame(
                frame_id=cframe.frame_id,
                image_bgr=img,
                serial=cframe.serial,
                foreground_package=cframe.foreground_package,
                texts=(),
                nav_home_match=None,
                nav_home_template_available=self.nav_home_tpl is not None,
                classification=cls,
                obs=obs,
                is_blank=True,
                backend=getattr(self.probe, "last_backend", ""),
                capture_ms=cap_ms,
                generation=self.generation,
                captured_mono_ms=cap_mono_ms,
            )

        tpl_avail = self.nav_home_tpl is not None and self.nav_home_tpl.is_file()
        nav_match: TemplateMatch | None = None
        if tpl_avail and self.nav_home_tpl is not None:
            tres = match_template(
                img,
                self.nav_home_tpl,
                frame_id=cframe.frame_id,
                roi=ROI_NAV_HOME,
                threshold=NAV_HOME_THRESHOLD,
            )
            if tres.status == VisionStatus.HIT and tres.matches and isinstance(tres.matches[0], TemplateMatch):
                nav_match = tres.matches[0]

        use_fast = self.ocr_fast_mode if fast is None else bool(fast)
        t_ocr = time.perf_counter()
        ocr_res = self.ocr.recognize(
            img,
            frame_id=cframe.frame_id,
            min_score=min_ocr_score,
            downscale=0.75 if use_fast else 1.0,
        )
        ocr_ms = int((time.perf_counter() - t_ocr) * 1000)
        texts: tuple[TextMatch, ...] = tuple(m for m in ocr_res.matches if isinstance(m, TextMatch))
        read_err = ""
        if ocr_res.status in (VisionStatus.MISSING_MODEL, VisionStatus.INFERENCE_ERROR, VisionStatus.INVALID_ROI):
            read_err = f"ocr_{ocr_res.status.value}:{ocr_res.error}"

        obs = FrameObservation(
            frame_id=cframe.frame_id,
            device_serial=cframe.serial,
            foreground_package=cframe.foreground_package,
            texts=texts,
            nav_home_match=nav_match,
            nav_home_template_available=tpl_avail,
            read_error=read_err,
            source="live",
        )
        cls = classify_frame(obs, expected_package=self.expected_package)
        joined_all = " ".join(t.text for t in texts if t.text)
        if cls.page == "blocker:login_or_title":
            self.identity.observe_login_form(True)
        sensitive_form = (cls.page == "blocker:login_or_title") or _is_sensitive_form_text(joined_all)
        self._latest_capture_serial = cframe.serial
        self._latest_capture_generation = self.generation
        self._latest_capture_frame_id = int(cframe.frame_id)
        self._latest_capture_mono_ms = cap_mono_ms
        self._latest_capture_foreground = cframe.foreground_package
        self._latest_capture_valid = (
            int(cframe.frame_id) > 0
            and not blank
            and not read_err
            and cframe.foreground_package == self.expected_package
        )
        lf = LiveFrame(
            frame_id=cframe.frame_id,
            image_bgr=img,
            serial=cframe.serial,
            foreground_package=cframe.foreground_package,
            texts=texts,
            nav_home_match=nav_match,
            nav_home_template_available=tpl_avail,
            classification=cls,
            obs=obs,
            read_error=read_err,
            backend=getattr(self.probe, "last_backend", ""),
            capture_ms=cap_ms,
            ocr_ms=ocr_ms,
            generation=self.generation,
            captured_mono_ms=cap_mono_ms,
        )

        # Keep latest diamond balance when on home or top bar is visible (never on login/sensitive screens)
        if cls.page == "home" and not sensitive_form:
            d = self.read_diamonds(lf)
            if d is not None:
                prev_d = self.last_diamonds
                self.last_diamonds = d
                if emit_event and d != prev_d:
                    self.emit(
                        "field_changed",
                        {
                            "item_id": item_id,
                            "task": task_hint,
                            "frame_id": lf.frame_id,
                            "field": "diamond_balance",
                            "label": "钻石余额",
                            "value": d,
                            "unit": "钻",
                            "available": True,
                            "source": "ocr_roi",
                        },
                    )

        if emit_event:
            page_name = cls.page
            if page_name != self._last_page_emitted:
                self._last_page_emitted = page_name
                self.emit(
                    "page_changed",
                    {
                        "item_id": item_id,
                        "task": task_hint,
                        "frame_id": lf.frame_id,
                        "page": page_name,
                        "state": "confirmed" if not page_name.startswith("blocker:") and page_name != "unknown" else "candidate",
                        "overlay": page_name if page_name.startswith("blocker:") else None,
                        "missing_signals": [],
                        "conflict_signals": [],
                        "evidence": [] if sensitive_form else [t.text[:40] for t in lf.texts[:6]],
                        "capture_ms": cap_ms,
                        "ocr_ms": ocr_ms,
                        "backend": lf.backend,
                    },
                )
        return lf

    def read_diamonds(self, lf: LiveFrame) -> int | None:
        """Read diamond balance from top bar ROI."""
        if lf.image_bgr is None or lf.is_blank:
            return None
        for tm in lf.texts:
            if _box_in_roi(tm.box, DIAMOND_ROI):
                txt = tm.text.strip()
                if re.fullmatch(r"[\d,]+", txt):
                    val = _parse_int_text(txt)
                    if val is not None and 0 <= val <= 10_000_000:
                        return val
        # Dedicated tight OCR when full-frame missed top bar
        if self.ocr is not None:
            res = self.ocr.recognize(lf.image_bgr, frame_id=lf.frame_id, roi=DIAMOND_ROI, min_score=0.5, downscale=1.0)
            for m in res.matches:
                if isinstance(m, TextMatch) and re.fullmatch(r"[\d,]+", m.text.strip()):
                    val = _parse_int_text(m.text)
                    if val is not None and 0 <= val <= 10_000_000:
                        return val
        return None

    def match_tpl(self, lf: LiveFrame, template_path: Path | None, *, roi: Region | None = None, threshold: float = 0.78) -> TemplateMatch | None:
        if lf.image_bgr is None or template_path is None or not template_path.is_file():
            return None
        res = match_template(lf.image_bgr, template_path, frame_id=lf.frame_id, roi=roi, threshold=threshold)
        if res.status == VisionStatus.HIT and res.matches and isinstance(res.matches[0], TemplateMatch):
            return res.matches[0]
        return None

    def _validate_and_resolve_frame_state(
        self,
        lf: LiveFrame | None,
    ) -> tuple[bool, str, int, int, str, str, int | None]:
        """Validate source frame & resolve independent latest capture state for WriteGate."""
        if lf is None or int(lf.frame_id) <= 0 or lf.is_blank or lf.read_error:
            return False, "missing_or_invalid_frame", 0, self.generation, "", "", None
        expected_gen = int(lf.generation) if lf.generation is not None else self.generation
        if expected_gen != self.generation:
            return False, "generation_mismatch", int(lf.frame_id), expected_gen, "", "", None
        deadline_ms: int | None = None
        if lf.captured_mono_ms is not None:
            deadline_ms = int(lf.captured_mono_ms) + self.frame_ttl_ms
        elif self._latest_capture_frame_id == int(lf.frame_id) and self._latest_capture_mono_ms > 0:
            deadline_ms = int(self._latest_capture_mono_ms) + self.frame_ttl_ms
        if deadline_ms is not None and self._clock_ms() > deadline_ms:
            return False, "intent_deadline_expired", int(lf.frame_id), expected_gen, "", "", deadline_ms
        if self._latest_capture_frame_id > 0:
            cur_serial = self._latest_capture_serial
            cur_fg = self._latest_capture_foreground
            cur_fid = self._latest_capture_frame_id
            cur_valid = self._latest_capture_valid and not lf.is_blank and not lf.read_error
            if self._latest_capture_generation != self.generation:
                return False, "generation_mismatch", cur_fid, expected_gen, cur_serial, cur_fg, deadline_ms
        else:
            cur_serial = lf.serial
            cur_fg = lf.foreground_package
            cur_fid = int(lf.frame_id)
            cur_valid = not lf.is_blank and not lf.read_error
        return cur_valid, ("ok" if cur_valid else "stale_or_invalid_frame"), cur_fid, expected_gen, cur_serial, cur_fg, deadline_ms

    def tap_delivery(
        self,
        lf: LiveFrame,
        x: int,
        y: int,
        *,
        detail: str,
        permission_key: str,
        item_id: str = "",
        task: str = "",
        allow_paid_override: bool = False,
        force_adb: bool = False,
        require_fresh_frame: bool = True,
    ) -> tuple[str, str]:
        """Dispatch a tap and return exact tri-state delivery status + reason."""
        _ok, reason = self.tap(
            lf, x, y,
            detail=detail,
            permission_key=permission_key,
            item_id=item_id,
            task=task,
            allow_paid_override=allow_paid_override,
            force_adb=force_adb,
            require_fresh_frame=require_fresh_frame,
        )
        return self.last_tap_status, reason

    def tap(
        self,
        lf: LiveFrame,
        x: int,
        y: int,
        *,
        detail: str,
        permission_key: str,
        item_id: str = "",
        task: str = "",
        allow_paid_override: bool = False,
        force_adb: bool = False,
        require_fresh_frame: bool = True,
    ) -> tuple[bool, str]:
        """Dispatch a single verified tap through WriteGate with diamond-spend hard guard & tri-state."""
        if self.mode != "live" or self.gate is None:
            self.last_tap_status = DELIVERY_NOT_SENT
            return False, "observe_mode_no_write"
        if self._write_frozen_reason:
            self.last_tap_status = DELIVERY_NOT_SENT
            return False, f"write_frozen:{self._write_frozen_reason}"
        if self.cancel_token.is_cancelled:
            self.last_tap_status = DELIVERY_NOT_SENT
            return False, f"cancelled:{self.cancel_token.reason}"
        valid_frame, frame_err, cur_fid, expected_gen, cur_serial, cur_fg, deadline_ms = self._validate_and_resolve_frame_state(lf)
        if not valid_frame:
            self.last_tap_status = DELIVERY_NOT_SENT
            self.emit(
                "action_dispatched",
                {
                    "item_id": item_id,
                    "task": task,
                    "frame_id": lf.frame_id if lf is not None else 0,
                    "intent": detail,
                    "executed": False,
                    "allowed": False,
                    "tap_status": DELIVERY_NOT_SENT,
                    "reason": frame_err,
                    "write_count": self.total_writes,
                    "device_writes": 0,
                },
            )
            return False, frame_err
        id_ok, id_err = self._check_identity_for_action(
            permission_key=permission_key,
            current_serial=cur_serial,
            detail=detail,
            frame_id=int(lf.frame_id),
            item_id=item_id,
            task=task,
        )
        if not id_ok:
            return False, id_err
        if not allow_paid_override:
            ok_guard, guard_reason = check_diamond_guard(lf, detail)
            if not ok_guard:
                self.last_tap_status = DELIVERY_NOT_SENT
                self.emit(
                    "decision",
                    {
                        "item_id": item_id,
                        "task": task,
                        "frame_id": lf.frame_id,
                        "intent": f"blocked:{detail}",
                        "reason": guard_reason,
                        "device_writes": 0,
                    },
                )
                return False, guard_reason

        tx = max(1, min(1279, int(x)))
        ty = max(1, min(719, int(y)))
        intent = WriteIntent(
            action_kind="tap",
            x=tx,
            y=ty,
            detail="launch_title_start_adb" if force_adb else detail,
            permission_key=permission_key,
            expected_frame_id=int(lf.frame_id),
            expected_generation=expected_gen,
            expected_serial=self.serial,
            run_id=self.run_id,
            plan_digest=self.plan_digest,
            deadline_mono_ms=deadline_ms,
            require_fresh_frame=True,
        )
        t0 = time.perf_counter()
        res = self.gate.submit(
            intent,
            current_serial=cur_serial,
            current_foreground=cur_fg,
            current_frame_id=cur_fid,
            frame_valid=valid_frame,
            consume_frame=True,
        )
        ms = round((time.perf_counter() - t0) * 1000, 1)
        self.last_tap_status = res.delivery_status
        if res.allowed:
            self.driver_calls += 1
        if res.delivery_status == DELIVERY_SENT_OK:
            self.sent_ok_writes += 1
            self.total_writes += 1
        elif res.delivery_status == DELIVERY_SENT_UNKNOWN:
            self.sent_unknown_writes += 1
            self._write_frozen_reason = "sent_unknown"
        self.emit(
            "action_dispatched",
            {
                "item_id": item_id,
                "task": task,
                "frame_id": lf.frame_id,
                "intent": detail,
                "x": tx,
                "y": ty,
                "executed": res.executed,
                "allowed": res.allowed,
                "tap_status": res.delivery_status,
                "reason": res.reason,
                "write_count": self.total_writes,
                "elapsed_ms": ms,
                "device_writes": 1 if res.delivery_status == DELIVERY_SENT_OK else 0,
            },
        )
        return res.executed, (DELIVERY_SENT_UNKNOWN if res.delivery_status == DELIVERY_SENT_UNKNOWN else res.reason)

    def launch_game_package(self, lf: LiveFrame | None = None) -> tuple[bool, str]:
        """Launch DEFAULT_GAME_PACKAGE strictly through WriteGate (A02)."""
        if self.mode != "live" or self.gate is None:
            return False, "observe_mode_no_write"
        if self._write_frozen_reason:
            return False, f"write_frozen:{self._write_frozen_reason}"
        if self.cancel_token.is_cancelled:
            return False, f"cancelled:{self.cancel_token.reason}"
        fid = lf.frame_id if lf is not None else 0
        fg = lf.foreground_package if lf is not None else ""
        ser = lf.serial if lf is not None else self.serial
        intent = WriteIntent(
            action_kind="launch_app",
            x=0,
            y=0,
            detail="launch_game_package",
            permission_key=LAUNCH_APP_PERMISSION,
            expected_frame_id=fid,
            expected_generation=self.generation,
            expected_serial=self.serial,
            run_id=self.run_id,
            plan_digest=self.plan_digest,
            package_name=self.expected_package,
            require_fresh_frame=False,
        )
        res = self.gate.submit(
            intent,
            current_serial=ser,
            current_foreground=fg,
            current_frame_id=fid,
            frame_valid=True,
            consume_frame=False,
        )
        self.last_tap_status = res.delivery_status
        if res.allowed:
            self.driver_calls += 1
        if res.delivery_status == DELIVERY_SENT_OK:
            self.sent_ok_writes += 1
            self.total_writes += 1
        elif res.delivery_status == DELIVERY_SENT_UNKNOWN:
            self.sent_unknown_writes += 1
            self._write_frozen_reason = "sent_unknown"
        return res.executed, ("monkey_launched" if res.executed else res.reason)

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        *,
        duration_ms: int = 450,
        lf: LiveFrame | None = None,
        detail: str = "bounded_swipe",
        permission_key: str = NAV_PERM,
        item_id: str = "",
        task: str = "",
    ) -> bool:
        """Perform a bounded ADB swipe strictly through WriteGate with mandatory fresh frame (T01)."""
        if self.mode != "live" or self.gate is None or self.cancel_token.is_cancelled or self._write_frozen_reason:
            self.last_tap_status = DELIVERY_NOT_SENT
            return False
        valid_frame, frame_err, cur_fid, expected_gen, cur_serial, cur_fg, deadline_ms = self._validate_and_resolve_frame_state(lf)
        if not valid_frame or lf is None:
            self.last_tap_status = DELIVERY_NOT_SENT
            self.emit(
                "action_dispatched",
                {
                    "item_id": item_id,
                    "task": task,
                    "frame_id": lf.frame_id if lf is not None else 0,
                    "intent": detail,
                    "executed": False,
                    "allowed": False,
                    "tap_status": DELIVERY_NOT_SENT,
                    "reason": frame_err,
                    "write_count": self.total_writes,
                    "device_writes": 0,
                },
            )
            return False
        id_ok, _id_err = self._check_identity_for_action(
            permission_key=permission_key,
            current_serial=cur_serial,
            detail=detail,
            frame_id=int(lf.frame_id),
            item_id=item_id,
            task=task,
        )
        if not id_ok:
            return False
        intent = WriteIntent(
            action_kind="swipe",
            x=int(x1),
            y=int(y1),
            x2=int(x2),
            y2=int(y2),
            duration_ms=int(duration_ms),
            detail=detail,
            permission_key=permission_key,
            expected_frame_id=int(lf.frame_id),
            expected_generation=expected_gen,
            expected_serial=self.serial,
            run_id=self.run_id,
            plan_digest=self.plan_digest,
            deadline_mono_ms=deadline_ms,
            require_fresh_frame=True,
        )
        res = self.gate.submit(
            intent,
            current_serial=cur_serial,
            current_foreground=cur_fg,
            current_frame_id=cur_fid,
            frame_valid=valid_frame,
            consume_frame=True,
        )
        self.last_tap_status = res.delivery_status
        if res.allowed:
            self.driver_calls += 1
        if res.delivery_status == DELIVERY_SENT_OK:
            self.sent_ok_writes += 1
            self.total_writes += 1
        elif res.delivery_status == DELIVERY_SENT_UNKNOWN:
            self.sent_unknown_writes += 1
            self._write_frozen_reason = "sent_unknown"
        self.emit(
            "action_dispatched",
            {
                "item_id": item_id,
                "task": task,
                "frame_id": lf.frame_id,
                "intent": detail,
                "executed": res.executed,
                "allowed": res.allowed,
                "tap_status": res.delivery_status,
                "reason": res.reason,
                "write_count": self.total_writes,
                "device_writes": 1 if res.delivery_status == DELIVERY_SENT_OK else 0,
            },
        )
        return res.executed

    def dismiss_safe_popups(self, lf: LiveFrame, *, item_id: str = "", task: str = "") -> tuple[bool, str]:
        """Dismiss safe transient popups (reward, level up, flash-sale close, checkin, date change).

        NEVER confirms paid purchases or login dialogs, and NEVER clicks blind fallback coords on paid/sale overlays.
        """
        joined = lf.joined_text
        # Flash sale / paid offer -> ONLY tap OCR-verified explicit close/cancel button (NO blind coords!)
        if any(k in joined or k.upper() in joined.upper() for k in FLASH_SALE_KEYWORDS):
            btn = lf.find_text("关闭", "關閉", "取消", "CLOSE", "CANCEL", "×")
            if btn is None:
                return False, "flash_sale_close_button_not_verified"
            xy = btn.box.center()
            ok, reason = self.tap(
                lf, xy[0], xy[1],
                detail="flash_sale_close_verified",
                permission_key=NAV_PERM,
                item_id=item_id,
                task=task,
            )
            return ok, f"flash_sale_close:{reason}"

        if any(k in joined or k.upper() in joined.upper() for k in PAID_CONFIRM_KEYWORDS):
            cancel_btn = lf.find_text("取消", "关闭", "關閉", "CANCEL", "CLOSE")
            if cancel_btn is None:
                return False, "paid_popup_cancel_button_not_verified"
            xy = cancel_btn.box.center()
            ok, reason = self.tap(
                lf, xy[0], xy[1],
                detail="paid_offer_cancel_verified",
                permission_key=NAV_PERM,
                item_id=item_id,
                task=task,
            )
            return ok, f"paid_popup_cancel:{reason}"

        if any(k in joined or k.upper() in joined.upper() for k in ("LEVEL UP", "等级提升", "RANK升级", "RANK UP", "指挥官升级", "升级成功")):
            btn = lf.find_text("关闭", "关闭", "确认", "OK")
            xy = btn.box.center() if btn else LEVEL_UP_DISMISS_XY
            ok, reason = self.tap(lf, xy[0], xy[1], detail="level_up_dismiss", permission_key=NAV_PERM, item_id=item_id, task=task)
            return ok, f"level_up_dismiss:{reason}"

        if any(k in joined for k in ("获得了以下奖励", "获得奖励", "报酬获得")):
            ok_btn = lf.find_text("OK", "确认", "关闭", "点击空白处关闭", "点击关闭", roi=Region(300, 480, 680, 220))
            xy = ok_btn.box.center() if ok_btn else REWARD_DISMISS_XY
            ok, reason = self.tap(lf, xy[0], xy[1], detail="reward_dismiss", permission_key=NAV_PERM, item_id=item_id, task=task)
            return ok, f"reward_dismiss:{reason}"

        pop = classify_popup(lf.texts)
        if pop.kind == "dismiss" and pop.tap_xy is not None:
            # Never blindly tap top-bar OCR artifacts like "确认G" for modal dismissals
            if pop.tap_xy[1] < 110:
                tx, ty = REWARD_DISMISS_XY
            else:
                tx, ty = pop.tap_xy
            ok, reason = self.tap(
                lf, tx, ty,
                detail=f"popup_dismiss_{pop.popup_type}",
                permission_key=NAV_PERM,
                item_id=item_id,
                task=task,
            )
            return ok, f"popup_dismiss:{pop.popup_type}:{reason}"
        return False, "no_safe_popup"

    def _cancelled_frame(self, page: str = "unknown") -> LiveFrame:
        obs = FrameObservation(
            frame_id=0,
            device_serial=self.serial,
            foreground_package="",
            read_error="cancelled",
            source="live",
        )
        return LiveFrame(
            frame_id=0,
            image_bgr=None,
            serial=self.serial,
            foreground_package="",
            texts=(),
            nav_home_match=None,
            nav_home_template_available=self.nav_home_tpl is not None,
            classification=PageClassification(frame_id=0, page=page, reason="cancelled"),
            obs=obs,
            read_error="cancelled",
        )

    def ensure_home(self, *, item_id: str = "", task: str = "", max_steps: int = 12) -> tuple[bool, LiveFrame, int]:
        """Navigate cleanly back to Home with 2 consecutive fresh frames confirming home."""
        consec_home = 0
        last_home_id = -1
        home_requested = False
        back_requested = False
        last_non_home_page = ""
        popup_closed = False
        last_lf: LiveFrame | None = None
        stop_pages = (
            "level_list_missing_template",
            "blocker:missing_nav_home",
            "blocker:wrong_foreground",
            "blocker:login_or_title",
            "blocker:network_error",
            "blocker:read_error",
            "home_conflict",
        )
        for _ in range(max_steps):
            if self.cancel_token.is_cancelled:
                break
            lf = self.capture_and_read(task_hint=task, item_id=item_id)
            last_lf = lf
            if self.cancel_token.is_cancelled:
                break
            if lf.classification.page == "home":
                home_requested = True
                back_requested = False
                if lf.frame_id > last_home_id:
                    last_home_id = lf.frame_id
                    consec_home += 1
                    if consec_home >= 2:
                        return True, lf, consec_home
                self.sleep_cancellable(0.25)
                continue
            consec_home = 0
            if lf.classification.page != last_non_home_page:
                last_non_home_page = lf.classification.page
                back_requested = False
            if lf.classification.page == "blocker:loading" or lf.is_blank:
                self.sleep_cancellable(0.8)
                continue
            if lf.classification.page in stop_pages or has_network_error(lf.joined_text):
                self.emit(
                    "decision",
                    {
                        "item_id": item_id,
                        "task": task,
                        "frame_id": lf.frame_id,
                        "intent": "ensure_home_stopped",
                        "page": lf.classification.page,
                        "reason": lf.classification.reason or "network_error",
                        "device_writes": 0,
                    },
                )
                return False, lf, 0
            # During a slow transition the previous frame may remain visible for seconds.
            if popup_closed and lf.classification.page == "blocker:popup":
                self.sleep_cancellable(0.6)
                continue
            dismissed, _ = self.dismiss_safe_popups(lf, item_id=item_id, task=task)
            popup_closed = dismissed
            if dismissed:
                self.sleep_cancellable(0.6)
                continue
            # The same coordinates open currency details on Home. Wait for both
            # confirmations without sending a second navigation command.
            if home_requested or lf.find_text("总战力", "RANK", roi=Region(0, 0, 520, 110)):
                self.sleep_cancellable(0.45)
                continue
            # Prefer nav_home template button
            if lf.nav_home_match is not None:
                tx, ty = lf.nav_home_match.box.center()
                home_requested, _ = self.tap(lf, tx, ty, detail="nav_home_tpl", permission_key=PILOT_RETURN_HOME_PERMISSION, item_id=item_id, task=task)
                self.sleep_cancellable(0.9)
                continue
            # Also handle subpages with white home icon in top-right (e.g. 排名)
            if lf.find_text("排名", "排行", "等级链接", "战术演习", "模拟战", "课外活动", "任务", roi=Region(0, 0, 520, 110)):
                home_requested, _ = self.tap(lf, *DEFAULT_NAV_HOME_XY, detail="nav_home_subpage", permission_key=PILOT_RETURN_HOME_PERMISSION, item_id=item_id, task=task)
                self.sleep_cancellable(0.9)
                continue
            # Guard: avoid tapping nav_home twice when home transition frame still shows bottom tabs
            if lf.has_any("社团", "剧情", "学员", "招募", "商店") and not lf.has_any("主线关卡", "道具详情", "排行榜"):
                self.sleep_cancellable(0.6)
                continue
            # If on level_list or common subpage with verified top-right home button
            if lf.classification.page == "level_list_ready" and lf.classification.target_xy is not None:
                tx, ty = lf.classification.target_xy
                home_requested, _ = self.tap(lf, tx, ty, detail="nav_home_level_list", permission_key=PILOT_RETURN_HOME_PERMISSION, item_id=item_id, task=task)
                self.sleep_cancellable(0.9)
                continue
            # Explicit bottom-left 首页 tab or verified 返回 button (tap at most once, wait during transition)
            home_tab = lf.find_text("首页", roi=Region(350, 620, 220, 100))
            if home_tab is not None:
                tx, ty = home_tab.box.center()
                home_requested, _ = self.tap(lf, tx, ty, detail="nav_home_tab", permission_key=NAV_PERM, item_id=item_id, task=task)
                self.sleep_cancellable(0.9)
                continue
            bt = lf.find_text("返回")
            if bt is not None:
                if not back_requested:
                    tx, ty = bt.box.center()
                    back_requested, _ = self.tap(lf, tx, ty, detail="nav_back_text", permission_key=NAV_PERM, item_id=item_id, task=task)
                self.sleep_cancellable(0.9)
                continue
            # T01: No blind corner fallback on unknown pages!
            self.emit(
                "decision",
                {
                    "item_id": item_id,
                    "task": task,
                    "frame_id": lf.frame_id,
                    "intent": "ensure_home_stopped",
                    "page": lf.classification.page,
                    "reason": "unknown_page_no_verified_back_action",
                    "device_writes": 0,
                },
            )
            return False, lf, 0

        if last_lf is None:
            last_lf = self._cancelled_frame()
        return False, last_lf, consec_home

    def go_to_levels(self, *, item_id: str, task: str, perm: str) -> tuple[bool, LiveFrame]:
        """Ensure we are on the 关卡 (levels) hub screen."""
        opening = False
        opening_polls = 0
        for _ in range(10):
            if self.cancel_token.is_cancelled:
                break
            lf = self.capture_and_read(task_hint=task, item_id=item_id, fast=False if opening else None)
        # Also detect levels hub when header says 关卡 and sub-cards are OCR-visible
            if (lf.has_any("主线关卡") and lf.has_any("模拟战", "战术演习", "课外活动", "迷宫")) or (
                lf.find_text("关卡", roi=Region(0, 0, 260, 100)) is not None
                and lf.has_any("战术演习", "模拟战", "课外活动", "迷宫", "压制战")
            ):
                return True, lf
            if (
                has_network_error(lf.joined_text)
                or lf.classification.page in (
                    "blocker:wrong_foreground",
                    "blocker:login_or_title",
                    "level_list_missing_template",
                    "blocker:missing_nav_home",
                    "blocker:read_error",
                )
            ):
                return False, lf
            if opening and lf.classification.page != "blocker:popup":
                opening_polls += 1
                if opening_polls <= 6:
                    self.sleep_cancellable(0.55)
                    continue
                opening = False
                opening_polls = 0
            if lf.classification.page == "home":
                btn = lf.find_text("关卡", roi=Region(650, 625, 220, 95))
                xy = btn.box.center() if btn else LEVELS_TAB_XY
                opening, _ = self.tap(lf, *xy, detail="open_levels_hub", permission_key=perm, item_id=item_id, task=task)
                opening_polls = 0
                self.sleep_cancellable(1.2)
                continue
            if lf.classification.page == "blocker:loading" or lf.is_blank:
                self.sleep_cancellable(0.8)
                continue
            dismissed, _ = self.dismiss_safe_popups(lf, item_id=item_id, task=task)
            if dismissed:
                self.sleep_cancellable(0.6)
                continue
            if lf.nav_home_match is not None:
                ok_home, lf_h, _ = self.ensure_home(item_id=item_id, task=task, max_steps=6)
                if not ok_home:
                    return False, lf_h
                continue
            bt = lf.find_text("返回")
            if bt is None:
                return False, lf
            tx, ty = bt.box.center()
            self.tap(lf, tx, ty, detail="levels_back_text", permission_key=NAV_PERM, item_id=item_id, task=task)
            self.sleep_cancellable(0.9)
        lf = self.capture_and_read(task_hint=task, item_id=item_id)
        return (lf.has_any("主线关卡") and lf.has_any("模拟战", "战术演习", "课外活动", "迷宫")), lf

    def observe_once(self, item: QueueItem) -> ItemOutcome:
        """Read-only observation on live emulator: 1 capture + OCR + page classification, 0 writes."""
        t0 = time.monotonic()
        lf = self.capture_and_read(task_hint=item.task, item_id=item.item_id, emit_event=True)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if lf.read_error:
            return ItemOutcome(
                item_id=item.item_id, task=item.task, status=TaskStatus.RECOGNITION,
                reason=f"observe_error:{lf.read_error}", attempts=1, elapsed_ms=elapsed_ms,
                writes=0, last_frame_id=lf.frame_id, business_confirmed=False, cleanup_ok=True,
                details={"device_writes": 0, "mode": "observe", "page": lf.classification.page, "backend": lf.backend},
            )
        masked = (
            lf.classification.page.startswith("blocker:wrong_foreground")
            or lf.classification.page == "blocker:login_or_title"
            or _is_sensitive_form_text(lf.joined_text)
        )
        obs_state = (
            "wrong_foreground"
            if lf.classification.page.startswith("blocker:wrong_foreground")
            else ("sensitive_masked" if masked else "valid_game_frame")
        )
        tf = lf.to_task_frame(page_tag=lf.classification.page)
        snap_dict = {} if masked else read_page_snapshot(tf, task_hint=item.task).to_dict()
        self.emit(
            "decision",
            {
                "item_id": item.item_id,
                "task": item.task,
                "frame_id": lf.frame_id,
                "intent": f"observe_page:{lf.classification.page}",
                "reason": lf.classification.reason,
                "device_writes": 0,
                "observe_state": obs_state,
                "backend": lf.backend,
                "text_count": 0 if masked else len(lf.texts),
            },
        )
        return ItemOutcome(
            item_id=item.item_id,
            task=item.task,
            status=TaskStatus.SKIPPED,
            reason=f"observe_live:{lf.classification.page}",
            attempts=1,
            elapsed_ms=elapsed_ms,
            writes=0,
            last_frame_id=lf.frame_id,
            business_confirmed=False,
            cleanup_ok=True,
            details={
                "device_writes": 0,
                "mode": "observe",
                "observe_state": obs_state,
                "page": lf.classification.page,
                "page_reason": lf.classification.reason,
                "text_count": 0 if masked else len(lf.texts),
                "diamonds": None if masked else self.last_diamonds,
                "backend": lf.backend,
                "capture_ms": lf.capture_ms,
                "ocr_ms": lf.ocr_ms,
                "snapshot": snap_dict,
            },
        )

    def probe_daily_rois_readonly(self, image_bgr: Any, *, frame_id: int) -> dict[str, Any]:
        """Read-only dual-ROI precheck helper for the daily task screen."""
        return probe_daily_rois_readonly(self.ocr, image_bgr, frame_id=frame_id)


def _outcome(
    item: QueueItem,
    status: TaskStatus,
    reason: str,
    *,
    t0: float,
    writes: int,
    last_frame_id: int | None,
    confirmed: bool = False,
    cleanup_ok: bool = True,
    pending_op: str = "",
    details: dict[str, Any] | None = None,
) -> ItemOutcome:
    extra = dict(details or {})
    can_continue = (
        status in (TaskStatus.SUCCESS, TaskStatus.SKIPPED, TaskStatus.BUDGET)
        and bool(cleanup_ok)
        and not pending_op
        and not extra.get("halt_queue")
    )
    return ItemOutcome(
        item_id=item.item_id,
        task=item.task,
        status=status,
        reason=reason,
        attempts=1,
        elapsed_ms=int((time.monotonic() - t0) * 1000),
        writes=writes,
        last_frame_id=last_frame_id,
        pending_operation_id=pending_op,
        business_confirmed=confirmed,
        cleanup_ok=cleanup_ok,
        details={
            "device_writes": writes,
            "business_completed": bool(confirmed),
            "returned_home": bool(cleanup_ok),
            "queue_can_continue": can_continue,
            **extra,
        },
    )


def _home_outcome(
    live: LiveRuntimeSession,
    item: QueueItem,
    status: TaskStatus,
    reason: str,
    *,
    t0: float,
    w0: int,
    confirmed: bool = False,
    details: dict[str, Any] | None = None,
) -> ItemOutcome:
    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task=item.task)
    return _outcome(
        item,
        status,
        reason,
        t0=t0,
        writes=live.total_writes - w0,
        last_frame_id=lf_h.frame_id,
        confirmed=confirmed,
        cleanup_ok=ok_home,
        details=details,
    )


def _run_live_launch(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    req_region = str(item.params_dict().get("region") or "").strip()
    region_verified = not req_region
    region_token = req_region.split(":", 1)[1] if ":" in req_region else req_region
    observed_region = ""

    def _check_region(frame: LiveFrame) -> bool:
        nonlocal region_verified, observed_region
        if not req_region:
            return True
        if region_token and region_token in frame.joined_text:
            observed_region = req_region
            if ":" in req_region:
                rk, rn = req_region.split(":", 1)
                live.identity.verify_region(rk, rn, frame_id=frame.frame_id, token_gen=live.identity.state.generation)
            region_verified = True
        return region_verified

    def _finish_home(frame: LiveFrame, ok_reason: str) -> ItemOutcome:
        if req_region and not region_verified:
            return _outcome(
                item,
                TaskStatus.BLOCKED,
                "launch_region_unverified",
                t0=t0,
                writes=live.total_writes - w0,
                last_frame_id=frame.frame_id,
                confirmed=False,
                cleanup_ok=False,
                details={
                    "target_region": req_region,
                    "verified_region": observed_region,
                    "halt_queue": True,
                    "backend": frame.backend,
                },
            )
        return _outcome(
            item,
            TaskStatus.SUCCESS,
            ok_reason,
            t0=t0,
            writes=live.total_writes - w0,
            last_frame_id=frame.frame_id,
            confirmed=True,
            cleanup_ok=True,
            details={
                "diamonds": live.last_diamonds,
                "target_region": req_region,
                "verified_region": observed_region,
                "backend": frame.backend,
            },
        )

    lf = live.capture_and_read(task_hint="launch", item_id=item.item_id)
    _check_region(lf)
    if lf.classification.page == "home":
        lf2 = live.capture_and_read(task_hint="launch", item_id=item.item_id)
        _check_region(lf2)
        if lf2.classification.page == "home" and lf2.frame_id > lf.frame_id:
            return _finish_home(lf2, "already_at_home_dual_frame")
    if lf.classification.page == "blocker:wrong_foreground":
        ok_pkg, msg = live.launch_game_package()
        if not ok_pkg:
            return _outcome(item, TaskStatus.BLOCKED, msg, t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id)
        live.sleep_cancellable(4.0)

    consec = 0
    last_id = -1
    last_lf = lf
    title_taps = 0
    # Cold Unity starts may show a blank renderer for over a minute.
    deadline = time.monotonic() + 180.0
    for _ in range(150):
        if time.monotonic() >= deadline:
            break
        if live.cancel_token.is_cancelled:
            return _outcome(item, TaskStatus.STOPPED, "cancelled", t0=t0, writes=live.total_writes - w0, last_frame_id=last_lf.frame_id)
        lf = live.capture_and_read(task_hint="launch", item_id=item.item_id)
        last_lf = lf
        _check_region(lf)
        if lf.classification.page == "home":
            if lf.frame_id > last_id:
                last_id = lf.frame_id
                consec += 1
                if consec >= 2:
                    return _finish_home(lf, "launch_reached_home")
            live.sleep_cancellable(0.3)
            continue
        consec = 0
        if lf.foreground_package and lf.foreground_package != live.expected_package:
            return _outcome(item, TaskStatus.BLOCKED, "launch_left_game", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id)
        if lf.classification.page == "blocker:loading" or lf.is_blank:
            live.sleep_cancellable(1.2)
            continue
        if has_network_error(lf.joined_text):
            return _outcome(item, TaskStatus.OFFLINE, "network_error_during_launch", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id)
        if lf.has_any("TOUCH TO START", "TAP TO START", "TOUCHTOSTART", "点击开始", "触摸屏幕") or (
            lf.has_any("MUV-LUV", "少女庭园") and lf.has_any("世界01", "Ver")
        ):
            if title_taps >= 4:
                break
            title_taps += 1
            # Verified title-screen tap points: (417, 361) or TOUCH TO START center (640, 625)
            start_btn = lf.find_text("TOUCH TO START", "TOUCHTOSTART", "TAP TO START")
            if start_btn is not None and title_taps % 2 == 1:
                tx, ty = start_btn.box.center()
            else:
                tx, ty = (417, 361) if title_taps % 2 == 0 else (640, 625)
            if title_taps == 4:
                # Fallback ADB tap routed strictly through WriteGate (no raw subprocess bypass!)
                live.tap(
                    lf, tx, ty,
                    detail="launch_title_start_adb",
                    permission_key=perm,
                    item_id=item.item_id,
                    task="launch",
                    force_adb=True,
                )
            else:
                live.tap(lf, tx, ty, detail="launch_title_start", permission_key=perm, item_id=item.item_id, task="launch")
            live.sleep_cancellable(4.0)
            continue
        if lf.has_any("PICKUP DAILY LOGIN", "DAILY LOGIN", "精选登录奖励", "精选登录奖"):
            live.tap(lf, 1236, 46, detail="launch_close_pickup_login", permission_key=NAV_PERM, item_id=item.item_id, task="launch")
            live.sleep_cancellable(1.2)
            continue
        if lf.has_any("每日签到", "登录奖励", "签到", "公告", "通知", "今天不再显示"):
            btn = lf.find_text("领取", "关闭", "确定", "确认", "OK", roi=Region(300, 450, 700, 250))
            xy = btn.box.center() if btn else (1236, 46)
            live.tap(lf, xy[0], xy[1], detail="launch_dismiss_checkin", permission_key=NAV_PERM, item_id=item.item_id, task="launch")
            live.sleep_cancellable(1.2)
            continue
        if lf.has_any("密码", "输入密码", "邮箱"):
            return _outcome(item, TaskStatus.BLOCKED, "login_form_requires_user", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id)
        dismissed, _ = live.dismiss_safe_popups(lf, item_id=item.item_id, task="launch")
        if dismissed:
            live.sleep_cancellable(0.8)
            continue
        if lf.nav_home_match is not None:
            tx, ty = lf.nav_home_match.box.center()
            live.tap(lf, tx, ty, detail="launch_nav_home", permission_key=PILOT_RETURN_HOME_PERMISSION, item_id=item.item_id, task="launch")
            live.sleep_cancellable(1.0)
            continue
        live.sleep_cancellable(1.0)

    return _outcome(item, TaskStatus.RECOGNITION, "launch_home_timeout", t0=t0, writes=live.total_writes - w0, last_frame_id=last_lf.frame_id,
                    cleanup_ok=False, details={"last_page": last_lf.classification.page})


def _run_live_recover(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    params = item.params_dict()
    mode = str(params.get("mode", "wait"))
    timeout_s = max(10, min(600, int(params.get("timeout_s", 180))))
    if mode == "restart":
        return _outcome(item, TaskStatus.BLOCKED, "recover_restart_not_enabled", t0=t0, writes=0, last_frame_id=None,
                        details={"restarts": 0, "timeout_s": timeout_s, "waited_ms": 0})
    clock_fn = getattr(live, "_clock_ms", lambda: int(time.monotonic() * 1000))
    start_ms = clock_fn()
    deadline_ms = start_ms + timeout_s * 1000
    consec_home = 0
    last_home_id = -1
    last_lf: LiveFrame | None = None
    while True:
        if live.cancel_token.is_cancelled:
            waited_ms = max(0, clock_fn() - start_ms)
            return _outcome(item, TaskStatus.STOPPED, "cancelled", t0=t0, writes=live.total_writes - w0,
                            last_frame_id=last_lf.frame_id if last_lf else None, cleanup_ok=False,
                            details={"home_confirm_frames": consec_home, "restarts": 0, "mode": mode,
                                     "timeout_s": timeout_s, "waited_ms": waited_ms})
        lf = live.capture_and_read(task_hint="recover", item_id=item.item_id)
        last_lf = lf
        waited_ms = max(0, clock_fn() - start_ms)
        if lf.classification.page == "blocker:wrong_foreground":
            return _outcome(item, TaskStatus.BLOCKED, "wrong_foreground_wait_mode_no_restart", t0=t0, writes=0,
                            last_frame_id=lf.frame_id, cleanup_ok=False,
                            details={"foreground": lf.foreground_package, "restarts": 0,
                                     "timeout_s": timeout_s, "waited_ms": waited_ms})
        if has_network_error(lf.joined_text):
            return _outcome(item, TaskStatus.OFFLINE, "network_error_detected", t0=t0, writes=0,
                            last_frame_id=lf.frame_id, cleanup_ok=False,
                            details={"restarts": 0, "timeout_s": timeout_s, "waited_ms": waited_ms})
        if lf.classification.page == "home":
            if lf.frame_id > last_home_id:
                last_home_id = lf.frame_id
                consec_home += 1
                if consec_home >= 2:
                    return _outcome(item, TaskStatus.SUCCESS, "recover_home_confirmed", t0=t0,
                                    writes=live.total_writes - w0, last_frame_id=lf.frame_id,
                                    confirmed=True, cleanup_ok=True,
                                    details={"home_confirm_frames": consec_home, "restarts": 0,
                                             "mode": mode, "timeout_s": timeout_s, "waited_ms": waited_ms})
        else:
            consec_home = 0
        if clock_fn() >= deadline_ms:
            return _outcome(item, TaskStatus.RECOVERY, "recover_wait_timeout", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=lf.frame_id,
                            confirmed=False, cleanup_ok=False,
                            details={"home_confirm_frames": consec_home, "restarts": 0,
                                     "mode": mode, "timeout_s": timeout_s, "waited_ms": waited_ms})
        live.sleep_cancellable(0.5)


def _run_live_rank(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    ok_lv, lf = live.go_to_levels(item_id=item.item_id, task="rank", perm=perm)
    if not ok_lv:
        return _outcome(item, TaskStatus.RECOGNITION, "rank_levels_hub_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)

    # Locate 排行榜 button via template first, then OCR (shared decision rule)
    tpl_hit = live.match_tpl(lf, live.level_rank_tpl, threshold=0.75)
    rk_btn = None if tpl_hit is not None else lf.find_text("排行榜", "排行")
    entry_dec = decide_rank_entry(
        RankObservation(
            page_tag="level_list",
            has_rank_entry_tpl=(tpl_hit is not None),
            has_rank_entry_ocr=(rk_btn is not None),
            allow_template=True,
            frame_usable=not lf.is_blank and not lf.read_error,
        )
    )
    if entry_dec.action == "enter_tpl" and tpl_hit is not None:
        tx, ty = tpl_hit.box.center()
        live.tap(lf, tx, ty, detail=entry_dec.reason, permission_key=perm, item_id=item.item_id, task="rank")
    elif entry_dec.action == "enter_ocr" and rk_btn is not None:
        tx, ty = rk_btn.box.center()
        live.tap(lf, tx, ty, detail=entry_dec.reason, permission_key=perm, item_id=item.item_id, task="rank")
    else:
        return _outcome(item, TaskStatus.RECOGNITION, "rank_entry_not_found", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)
    live.sleep_cancellable(1.4)

    # Read ranking screen (wait briefly for async load / button render)
    lf_r = _read_until(
        live,
        item,
        lambda f: f.find_text("批量领取", "一键领取", "全部领取") is not None,
        attempts=4,
    )
    batch = lf_r.find_text("批量领取", "一键领取", "全部领取")
    if batch is None:
        # Check exact ROI on bottom-right for dimmed dark-pink 批量领取 button
        if lf_r.has_any("排名", "排行", "TOP", "综合总战力") and lf_r.image_bgr is not None:
            btn_box = Box(1060, 570, 180, 48)
            btn_active = _is_active_pink(lf_r.image_bgr, btn_box)
            pre_dim = decide_rank_pre_claim(
                RankObservation(page_tag="rank_page", batch_btn_visible=True, batch_btn_active=btn_active)
            )
            if pre_dim.action == "skip_already_claimed":
                return _home_outcome(live, item, TaskStatus.SKIPPED, "rank_already_claimed_dimmed", t0=t0, w0=w0,
                                     confirmed=True, details={"batch_active": False, "claimed": False})
        return _home_outcome(live, item, TaskStatus.RECOGNITION, "rank_batch_btn_missing", t0=t0, w0=w0)

    active = _is_active_pink(lf_r.image_bgr, batch.box)
    pre_dec = decide_rank_pre_claim(
        RankObservation(page_tag="rank_page", batch_btn_visible=True, batch_btn_active=active)
    )
    if pre_dec.action == "skip_already_claimed":
        return _home_outcome(live, item, TaskStatus.SKIPPED, "rank_already_claimed_grey", t0=t0, w0=w0,
                             confirmed=True, details={"batch_active": False, "claimed": False})

    op_id = live.scoped_op_id("rank", "batch_claim")
    try:
        st = live.begin_op(op_id, "rank", "batch_claim", item_id=item.item_id, expected_cost=0, pre_evidence="batch_btn_active")
    except PendingOperationError as exc:
        return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0, last_frame_id=lf_r.frame_id, pending_op=op_id)
    if st == "ALREADY_CONFIRMED":
        ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="rank")
        return _outcome(item, TaskStatus.SKIPPED, "ledger_already_confirmed", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id, confirmed=True, cleanup_ok=ok_home)

    tx, ty = batch.box.center()
    pre_fid = lf_r.frame_id
    pre_reward = _has_explicit_reward_popup(lf_r)
    st_deliv, rsn = _tap_delivery(live, lf_r, tx, ty, detail="rank_batch_claim", permission_key=perm, item_id=item.item_id, task="rank")
    if st_deliv == DELIVERY_SENT_UNKNOWN:
        live.unknown_op(op_id, reason="rank_tap_delivery_unknown")
        return _outcome(item, TaskStatus.UNKNOWN, "rank_tap_delivery_unknown", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_r.frame_id, pending_op=op_id, cleanup_ok=False)
    if st_deliv != DELIVERY_SENT_OK:
        live.reject_op(op_id, reason=f"tap_failed:{rsn}")
        return _outcome(item, TaskStatus.BLOCKED, rsn, t0=t0, writes=live.total_writes - w0, last_frame_id=lf_r.frame_id)

    live.sleep_cancellable(1.2)
    claimed = False
    for _ in range(5):
        lf_post = live.capture_and_read(task_hint="rank", item_id=item.item_id)
        unusable = _is_unusable_post_frame(lf_post, min_frame_id=pre_fid)
        on_rank = not unusable and lf_post.has_any("排名", "排行", "TOP", "综合总战力")
        b2 = lf_post.find_text("批量领取", "一键领取", "全部领取") if on_rank else None
        post_dec = decide_rank_post_claim(
            RankObservation(
                page_tag="rank_page" if on_rank else "",
                batch_btn_visible=(b2 is not None),
                batch_btn_active=(_is_active_pink(lf_post.image_bgr, b2.box) if b2 is not None else False),
                reward_visible=(not unusable and _has_explicit_reward_popup(lf_post)),
                frame_usable=not unusable,
            ),
            pre_reward_visible=pre_reward,
        )
        if post_dec.action == "dismiss_reward":
            live.dismiss_safe_popups(lf_post, item_id=item.item_id, task="rank")
            claimed = True
            break
        if post_dec.action == "confirm_claim":
            claimed = True
            break
        live.sleep_cancellable(0.5)

    if not claimed:
        live.unknown_op(op_id, reason="rank_claim_unverified")
        return _outcome(item, TaskStatus.UNKNOWN, "rank_claim_unverified", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_r.frame_id, pending_op=op_id, cleanup_ok=False)

    live.confirm_op(op_id, actual_cost=0, post_evidence="rank_reward_verified")
    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="rank")
    return _outcome(item, TaskStatus.SUCCESS if ok_home else TaskStatus.RECOVERY,
                    "rank_claimed_and_returned" if ok_home else "rank_claimed_cleanup_incomplete",
                    t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=True, cleanup_ok=ok_home, details={"claimed": True})


def _run_live_dig(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    params = item.params_dict()
    if bool(params.get("rapid", False)):
        return _outcome(item, TaskStatus.BLOCKED, "rapid_dig_live_disabled", t0=t0, writes=0, last_frame_id=None)

    ok_home, lf, _ = live.ensure_home(item_id=item.item_id, task="dig", max_steps=6)
    if not ok_home:
        return _outcome(item, TaskStatus.RECOGNITION, "dig_home_not_reached", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)

    xy = find_dig_cart_target(lf.obs)
    if xy is None:
        tpl_hit = live.match_tpl(lf, live.dig_cart_tpl, roi=Region(800, 400, 300, 240), threshold=0.72)
        xy = tpl_hit.box.center() if tpl_hit is not None else HOME_DIG_CART_FALLBACK_XY
    live.tap(lf, xy[0], xy[1], detail="dig_open_cart", permission_key=perm, item_id=item.item_id, task="dig")
    live.sleep_cancellable(1.2)

    lf_p = _read_until(
        live,
        item,
        lambda f: f.has_any("采掘", "采矿", "领取", "快速"),
        attempts=4,
    )
    if not lf_p.has_any("采掘", "采矿", "领取", "快速"):
        ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="dig")
        return _outcome(item, TaskStatus.RECOGNITION, "dig_panel_not_open", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id, cleanup_ok=ok_home)

    # Strictly select normal 领取 button on the RIGHT side (NOT 快速采掘 / 免费 / 50钻!)
    claim_candidates = [
        tm for tm in lf_p.find_all_text("领取")
        if "快速" not in tm.text and tm.box.center()[0] > 840
    ]
    normal_btn = claim_candidates[0] if claim_candidates else lf_p.find_text("领取", roi=Region(840, 450, 260, 180))
    if normal_btn is None:
        # Try closing panel and returning home cleanly
        close_b = lf_p.find_text("关闭", "取消", "OK")
        if close_b:
            live.tap(lf_p, *close_b.box.center(), detail="dig_close_panel", permission_key=NAV_PERM, item_id=item.item_id, task="dig")
        ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="dig")
        return _outcome(item, TaskStatus.SKIPPED, "dig_normal_btn_not_available", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id, confirmed=True, cleanup_ok=ok_home)

    if not is_pink_or_active_button(lf_p.image_bgr, normal_btn.box):
        close_b = lf_p.find_text("关闭", "取消")
        if close_b:
            live.tap(lf_p, *close_b.box.center(), detail="dig_close_panel", permission_key=NAV_PERM, item_id=item.item_id, task="dig")
        ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="dig")
        return _outcome(item, TaskStatus.SKIPPED, "dig_normal_already_claimed", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id, confirmed=True, cleanup_ok=ok_home)

    op_id = live.scoped_op_id("dig", "normal_claim")
    try:
        st = live.begin_op(op_id, "dig", "normal", item_id=item.item_id, expected_cost=0, pre_evidence="normal_claim_active")
    except PendingOperationError as exc:
        return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0, last_frame_id=lf_p.frame_id, pending_op=op_id, cleanup_ok=False)
    if st == "ALREADY_CONFIRMED":
        ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="dig")
        return _outcome(item, TaskStatus.SKIPPED, "ledger_already_confirmed", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id, confirmed=True, cleanup_ok=ok_home)
    if st != "CREATED":
        return _home_outcome(live, item, TaskStatus.SKIPPED, f"dig_ledger_state:{st}", t0=t0, w0=w0)
    pre_fid = lf_p.frame_id
    pre_reward = _has_explicit_reward_popup(lf_p)
    st_deliv, rsn = _tap_delivery(live, lf_p, *normal_btn.box.center(), detail="dig_normal_claim", permission_key=perm, item_id=item.item_id, task="dig")
    if st_deliv == DELIVERY_SENT_UNKNOWN:
        live.unknown_op(op_id, reason="dig_tap_delivery_unknown")
        return _outcome(item, TaskStatus.UNKNOWN, "dig_tap_delivery_unknown", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_p.frame_id, pending_op=op_id, cleanup_ok=False)
    if st_deliv != DELIVERY_SENT_OK:
        live.reject_op(op_id, reason=rsn)
        return _outcome(item, TaskStatus.BLOCKED, rsn, t0=t0, writes=live.total_writes - w0, last_frame_id=lf_p.frame_id)

    live.sleep_cancellable(1.2)
    claimed = False
    for _ in range(5):
        lf_post = live.capture_and_read(task_hint="dig", item_id=item.item_id)
        if _is_unusable_post_frame(lf_post, min_frame_id=pre_fid):
            live.sleep_cancellable(0.5)
            continue
        if _has_explicit_reward_popup(lf_post) and not pre_reward:
            dismissed, _ = live.dismiss_safe_popups(lf_post, item_id=item.item_id, task="dig")
            if not dismissed:
                ok_b = lf_post.find_text("OK", "确认", "关闭", roi=Region(300, 420, 680, 280))
                if ok_b:
                    live.tap(lf_post, *ok_b.box.center(), detail="dig_reward_ok", permission_key=NAV_PERM, item_id=item.item_id, task="dig")
            claimed = True
            break
        if lf_post.has_any("采掘", "采矿", "矿车", "快速采掘", "普通采掘"):
            post_candidates = [
                tm for tm in lf_post.find_all_text("领取")
                if "快速" not in tm.text and tm.box.center()[0] > 840
            ]
            nb2 = post_candidates[0] if post_candidates else lf_post.find_text("领取", roi=Region(840, 450, 260, 180))
            if nb2 is not None and not is_pink_or_active_button(lf_post.image_bgr, nb2.box):
                claimed = True
                break
        live.sleep_cancellable(0.5)

    if not claimed:
        live.unknown_op(op_id, reason="dig_normal_unverified")
        return _outcome(item, TaskStatus.UNKNOWN, "dig_normal_unverified", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_p.frame_id, pending_op=op_id, cleanup_ok=False)

    live.confirm_op(op_id, actual_cost=0, post_evidence="dig_normal_verified")
    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="dig")
    return _outcome(item, TaskStatus.SUCCESS if ok_home else TaskStatus.RECOVERY,
                    "dig_normal_completed" if ok_home else "dig_confirmed_cleanup_incomplete",
                    t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=True, cleanup_ok=ok_home, details={"normal_done": True, "rapid_done": 0, "diamonds_spent": 0})


def _run_live_activity(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    ok_lv, lf = live.go_to_levels(item_id=item.item_id, task="activity", perm=perm)
    if not ok_lv:
        return _outcome(item, TaskStatus.RECOGNITION, "activity_levels_hub_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)

    btn = lf.find_text("课外活动", "课外")
    if btn is None and lf.has_any("主线关卡"):
        xy = (1089, 589)
    else:
        xy = btn.box.center() if btn else (1089, 589)
    live.tap(lf, xy[0], xy[1], detail="activity_enter", permission_key=perm, item_id=item.item_id, task="activity")
    live.sleep_cancellable(1.4)

    claims = 0
    dispatches = 0
    last_lf = lf
    for step in range(10):
        if live.cancel_token.is_cancelled:
            return _outcome(item, TaskStatus.STOPPED, "cancelled", t0=t0, writes=live.total_writes - w0, last_frame_id=last_lf.frame_id)
        lf_a = live.capture_and_read(task_hint="activity", item_id=item.item_id, fast=False)
        last_lf = lf_a
        if lf_a.has_any("获得", "奖励") or (lf_a.find_text("OK", exact=True, roi=Region(300, 350, 680, 320)) is not None and not lf_a.has_any("一键派遣", "全部派遣", "一键领取")):
            ok_b = lf_a.find_text("OK", "确认", "关闭", exact=True, roi=Region(300, 350, 680, 320))
            if ok_b:
                live.tap(lf_a, *ok_b.box.center(), detail="activity_reward_ok", permission_key=NAV_PERM, item_id=item.item_id, task="activity")
            else:
                live.dismiss_safe_popups(lf_a, item_id=item.item_id, task="activity")
            live.sleep_cancellable(0.9)
            continue

        if lf_a.has_any("今日已全部完成", "已全部完成") or "0/5" in lf_a.joined_text.replace(" ", ""):
            break

        # 1) Claim completed first (verify postcondition before confirming!)
        claim_btn = lf_a.find_text("批量领取", "一键领取", "全部领取")
        if claim_btn is not None and _is_active_pink(lf_a.image_bgr, claim_btn.box):
            op_id = live.scoped_op_id("activity", f"claim_{step}")
            try:
                st = live.begin_op(op_id, "activity", "claim", item_id=item.item_id, expected_cost=0, pre_evidence="activity_claim_active")
            except PendingOperationError as exc:
                return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0, last_frame_id=lf_a.frame_id, pending_op=op_id, cleanup_ok=False)
            if st != "CREATED":
                break
            pre_fid = lf_a.frame_id
            pre_reward = _has_explicit_reward_popup(lf_a)
            st_deliv, rsn = _tap_delivery(live, lf_a, *claim_btn.box.center(), detail="activity_claim_all", permission_key=perm, item_id=item.item_id, task="activity")
            if st_deliv == DELIVERY_SENT_UNKNOWN:
                live.unknown_op(op_id, reason="activity_claim_delivery_unknown")
                return _outcome(item, TaskStatus.UNKNOWN, "activity_claim_delivery_unknown", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_a.frame_id, pending_op=op_id, cleanup_ok=False)
            if st_deliv != DELIVERY_SENT_OK:
                live.reject_op(op_id, reason=f"tap_failed:{rsn}")
                return _outcome(item, TaskStatus.BLOCKED, rsn, t0=t0, writes=live.total_writes - w0, last_frame_id=lf_a.frame_id, cleanup_ok=False)
            live.sleep_cancellable(1.2)
            verified_claim = False
            for _v in range(4):
                lf_post = live.capture_and_read(task_hint="activity", item_id=item.item_id, fast=False)
                if _is_unusable_post_frame(lf_post, min_frame_id=pre_fid):
                    live.sleep_cancellable(0.5)
                    continue
                if _has_explicit_reward_popup(lf_post) and not pre_reward:
                    verified_claim = True
                    ok_b = lf_post.find_text("OK", "确认", "关闭", exact=True, roi=Region(300, 350, 680, 320))
                    if ok_b:
                        live.tap(lf_post, *ok_b.box.center(), detail="activity_reward_ok", permission_key=NAV_PERM, item_id=item.item_id, task="activity")
                    else:
                        live.dismiss_safe_popups(lf_post, item_id=item.item_id, task="activity")
                    break
                on_activity = lf_post.has_any("课外活动", "课外", "派遣", "今日已全部完成", "已全部完成", "0/5", "一键派遣", "全部派遣", "批量领取", "一键领取", "全部领取")
                if on_activity:
                    cb2 = lf_post.find_text("批量领取", "一键领取", "全部领取")
                    if lf_post.has_any("今日已全部完成", "已全部完成", "0/5"):
                        verified_claim = True
                        break
                    if cb2 is not None and not _is_active_pink(lf_post.image_bgr, cb2.box):
                        verified_claim = True
                        break
                live.sleep_cancellable(0.5)
            if not verified_claim:
                live.unknown_op(op_id, reason="activity_claim_unverified")
                return _outcome(item, TaskStatus.UNKNOWN, "activity_claim_unverified", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_a.frame_id, pending_op=op_id, cleanup_ok=False)
            claims += 1
            live.confirm_op(op_id, actual_cost=0, post_evidence="activity_claim_verified")
            live.sleep_cancellable(0.8)
            continue

        # 2) Dispatch free slots (never refresh! handle 课外一键活动 confirmation dialog before verifying!)
        disp_btn = lf_a.find_text("批量活动", "课外一键活动", "一键派遣", "全部派遣", "一键出击")
        if disp_btn is not None and "刷新" not in disp_btn.text and _is_active_pink(lf_a.image_bgr, disp_btn.box):
            op_id = live.scoped_op_id("activity", f"dispatch_{step}")
            try:
                st = live.begin_op(op_id, "activity", "dispatch", item_id=item.item_id, expected_cost=0, pre_evidence="activity_dispatch_active")
            except PendingOperationError as exc:
                return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0, last_frame_id=lf_a.frame_id, pending_op=op_id, cleanup_ok=False)
            if st != "CREATED":
                break
            pre_fid = lf_a.frame_id
            had_in_progress = lf_a.has_any("进行中")
            pre_rem = _parse_remaining_count(lf_a.joined_text)
            st_deliv, rsn = _tap_delivery(live, lf_a, *disp_btn.box.center(), detail="activity_dispatch_all", permission_key=perm, item_id=item.item_id, task="activity")
            if st_deliv == DELIVERY_SENT_UNKNOWN:
                live.unknown_op(op_id, reason="activity_dispatch_delivery_unknown")
                return _outcome(item, TaskStatus.UNKNOWN, "activity_dispatch_delivery_unknown", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_a.frame_id, pending_op=op_id, cleanup_ok=False)
            if st_deliv != DELIVERY_SENT_OK:
                live.reject_op(op_id, reason=f"tap_failed:{rsn}")
                return _outcome(item, TaskStatus.BLOCKED, rsn, t0=t0, writes=live.total_writes - w0, last_frame_id=lf_a.frame_id, cleanup_ok=False)
            live.sleep_cancellable(1.0)
            verified_disp = False
            confirm_tapped = False
            for _v in range(5):
                lf_post = live.capture_and_read(task_hint="activity", item_id=item.item_id, fast=False)
                if _is_unusable_post_frame(lf_post, min_frame_id=pre_fid):
                    live.sleep_cancellable(0.5)
                    continue
                # Handle the 课外一键活动 confirmation modal (OK button, zero cost)
                if not confirm_tapped and lf_post.has_any("优先派遣等级高的课外活动", "课外一键活动") and lf_post.find_text("OK", exact=True) is not None:
                    if any(k in lf_post.joined_text for k in PAID_CONFIRM_KEYWORDS):
                        break
                    ok_cf = lf_post.find_text("OK", exact=True, roi=Region(620, 590, 260, 100))
                    if ok_cf is not None:
                        st_cf, _ = _tap_delivery(live, lf_post, *ok_cf.box.center(), detail="activity_dispatch_confirm_ok", permission_key=perm, item_id=item.item_id, task="activity")
                        if st_cf == DELIVERY_SENT_UNKNOWN:
                            live.unknown_op(op_id, reason="activity_dispatch_confirm_unknown")
                            return _outcome(item, TaskStatus.UNKNOWN, "activity_dispatch_confirm_unknown", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_post.frame_id, pending_op=op_id, cleanup_ok=False)
                        confirm_tapped = (st_cf == DELIVERY_SENT_OK)
                        pre_fid = lf_post.frame_id
                        live.sleep_cancellable(1.1)
                        continue
                if lf_post.has_any("今日已全部完成", "已全部完成", "派遣成功", "已派遣"):
                    verified_disp = True
                    break
                on_activity = lf_post.has_any("课外活动", "课外", "派遣", "进行中", "批量活动", "课外一键活动", "一键派遣", "全部派遣", "一键出击")
                if on_activity and not lf_post.has_any("优先派遣等级高的课外活动"):
                    post_rem = _parse_remaining_count(lf_post.joined_text)
                    if pre_rem is not None and post_rem is not None and post_rem < pre_rem:
                        verified_disp = True
                        break
                    if not had_in_progress and lf_post.has_any("进行中"):
                        verified_disp = True
                        break
                    db2 = lf_post.find_text("批量活动", "课外一键活动", "一键派遣", "全部派遣", "一键出击")
                    if confirm_tapped and db2 is not None and not _is_active_pink(lf_post.image_bgr, db2.box):
                        verified_disp = True
                        break
                live.sleep_cancellable(0.5)
            if not verified_disp:
                live.unknown_op(op_id, reason="activity_dispatch_unverified")
                return _outcome(item, TaskStatus.UNKNOWN, "activity_dispatch_unverified", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_a.frame_id, pending_op=op_id, cleanup_ok=False)
            dispatches += 1
            live.confirm_op(op_id, actual_cost=0, post_evidence="activity_dispatch_verified")
            live.sleep_cancellable(0.8)
            continue
        break

    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="activity")
    status = TaskStatus.SUCCESS if (claims > 0 or dispatches > 0) else TaskStatus.SKIPPED
    if not ok_home and status == TaskStatus.SUCCESS:
        status = TaskStatus.RECOVERY
    return _outcome(item, status,
                    "activity_completed" if (claims > 0 or dispatches > 0) else "activity_nothing_available",
                    t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=(claims > 0 or dispatches > 0), cleanup_ok=ok_home,
                    details={"claims": claims, "dispatches": dispatches})


def _read_until(live: LiveRuntimeSession, item: QueueItem, ready: Callable[[LiveFrame], bool],
                *, attempts: int = 4) -> LiveFrame:
    """Only wait for a fresh screen. Never repeat the triggering input."""
    for index in range(attempts):
        frame = live.capture_and_read(task_hint=item.task, item_id=item.item_id, fast=False)
        if ready(frame) or live.cancel_token.is_cancelled or has_network_error(frame.joined_text):
            return frame
        if index + 1 < attempts:
            live.sleep_cancellable(0.45)
    return frame


def _dismiss_reward_popups(live: LiveRuntimeSession, item: QueueItem, *, task: str, max_steps: int = 3) -> None:
    """Close transient reward dialogs after claim actions."""
    for _ in range(max_steps):
        lf_pop = live.capture_and_read(task_hint=task, item_id=item.item_id)
        if not lf_pop.has_any("获得", "奖励", "获得了以下奖励"):
            break
        ok_b = lf_pop.find_text("OK", "确认", "关闭", roi=Region(400, 560, 480, 140))
        if ok_b is not None:
            live.tap(lf_pop, *ok_b.box.center(), detail=f"{task}_reward_ok", permission_key=NAV_PERM, item_id=item.item_id, task=task)
        else:
            live.dismiss_safe_popups(lf_pop, item_id=item.item_id, task=task)
        live.sleep_cancellable(0.8)


def _link_level(frame: LiveFrame) -> int | None:
    match = re.search(r"(\d{1,3})\s*/\s*200", frame.joined_text)
    return int(match[1]) if match else None


def _run_live_enhance(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    ok_home, lf, _ = live.ensure_home(item_id=item.item_id, task="enhance", max_steps=6)
    if not ok_home:
        return _outcome(item, TaskStatus.RECOGNITION, "enhance_home_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)

    opened, why = live.tap(lf, *HOME_STUDENTS_XY, detail="enhance_open_students", permission_key=perm, item_id=item.item_id, task="enhance")
    if not opened:
        return _outcome(item, TaskStatus.BLOCKED, why, t0=t0, writes=live.total_writes-w0, last_frame_id=lf.frame_id)
    live.sleep_cancellable(1.2)
    def link_entry(frame: LiveFrame):
        return frame.find_text("等级链接", "等级连接", roi=Region(650, 470, 390, 140))
    menu = _read_until(live, item, lambda f: link_entry(f) or _link_level(f) is not None)
    if _link_level(menu) is None:
        link = link_entry(menu)
        if not link:
            return _home_outcome(live, item, TaskStatus.RECOGNITION, "enhance_menu_missing", t0=t0, w0=w0)
        opened, why = live.tap(menu, *link.box.center(), detail="enhance_open_link", permission_key=perm, item_id=item.item_id, task="enhance")
        if not opened:
            return _outcome(item, TaskStatus.BLOCKED, why, t0=t0, writes=live.total_writes-w0, last_frame_id=menu.frame_id)
        live.sleep_cancellable(1.2)
    lf_e = _read_until(live, item, lambda frame: _link_level(frame) is not None, attempts=6)
    lv_before = _link_level(lf_e)
    up_btn = lf_e.find_text("一键强化", "强化", "升级", "等级提升", roi=Region(960, 620, 310, 90))
    if lv_before is None or (not up_btn and not lf_e.has_any("等级链接", "等级连接")):
        return _home_outcome(live, item, TaskStatus.RECOGNITION, "enhance_level_missing", t0=t0, w0=w0)
    box = up_btn.box if up_btn else Box(1055, 645, 180, 44)
    pre_dec = decide_enhance_pre_upgrade(
        EnhanceObservation(
            on_level_link=True,
            level=lv_before,
            button_enabled=_is_active_pink(lf_e.image_bgr, box),
            missing_materials=False,
            diamond_cost=0,
            popup_blocking=False,
            frame_usable=not lf_e.is_blank and not lf_e.read_error,
        )
    )
    if pre_dec.action == "skip_unavailable":
        return _home_outcome(live, item, TaskStatus.SKIPPED, "enhance_insufficient_or_disabled", t0=t0, w0=w0,
                             details={"level_before": lv_before})
    if pre_dec.action != "upgrade_once":
        return _home_outcome(live, item, TaskStatus.RECOGNITION, "enhance_level_missing", t0=t0, w0=w0)
    up_xy = box.center()
    op_id = live.scoped_op_id("enhance", f"link_{lv_before}")
    state = live.begin_op(op_id, "enhance", f"level_{lv_before}", item_id=item.item_id,
                          expected_cost=0, pre_evidence=f"lv={lv_before}")
    if state != "CREATED":
        return _home_outcome(live, item, TaskStatus.SKIPPED, "enhance_already_recorded", t0=t0, w0=w0)
    st_deliv, rsn = _tap_delivery(live, lf_e, up_xy[0], up_xy[1], detail="enhance_upgrade_once", permission_key=perm, item_id=item.item_id, task="enhance")
    if st_deliv == DELIVERY_SENT_UNKNOWN:
        live.unknown_op(op_id, reason="enhance_tap_delivery_unknown")
        return _outcome(item, TaskStatus.UNKNOWN, "enhance_tap_delivery_unknown", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_e.frame_id, pending_op=op_id, cleanup_ok=False)
    if st_deliv != DELIVERY_SENT_OK:
        live.reject_op(op_id, reason=rsn)
        return _outcome(item, TaskStatus.BLOCKED, rsn, t0=t0, writes=live.total_writes - w0, last_frame_id=lf_e.frame_id)

    live.sleep_cancellable(1.2)
    pre_enhance_fid = lf_e.frame_id
    lf_post = _read_until(
        live,
        item,
        lambda f: (
            not _is_unusable_post_frame(f, min_frame_id=pre_enhance_fid)
            and _link_level(f) is not None
            and _link_level(f) != lv_before
        ),
    )
    post_unusable = _is_unusable_post_frame(lf_post, min_frame_id=pre_enhance_fid)
    lv_after = None if post_unusable else _link_level(lf_post)
    post_dec = decide_enhance_post_upgrade(
        EnhanceObservation(on_level_link=True, level=lv_after, frame_usable=not post_unusable),
        level_before=lv_before,
    )
    if post_dec.should_confirm_op:
        live.confirm_op(op_id, actual_cost=0, post_evidence=f"lv:{lv_before}->{lv_after}")
    else:
        live.unknown_op(op_id, reason=f"enhance_level_mismatch:{lv_before}->{lv_after}")
        # Never perform active cleanup when outcome is UNKNOWN (A05)
        return _outcome(item, TaskStatus.UNKNOWN, "enhance_level_unverified", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_post.frame_id, pending_op=op_id, cleanup_ok=False, details={"level_before": lv_before, "level_after": lv_after})
    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="enhance")
    return _outcome(item, TaskStatus.SUCCESS if ok_home else TaskStatus.RECOVERY,
                    "enhance_upgraded_once" if ok_home else "enhance_cleanup_incomplete",
                    t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=True, cleanup_ok=ok_home, details={"level_before": lv_before, "level_after": lv_after})


def _play_battle_and_settle(
    live: LiveRuntimeSession,
    *,
    item: QueueItem,
    task: str,
    perm: str,
    allow_skip: bool = True,
    max_wait_s: float = 180.0,
    story_node: bool = False,
) -> tuple[str, LiveFrame]:
    """Wait through battle, close any flash-sale offer, skip when allowed, and return win|lose|timeout|cancelled."""
    started = time.monotonic()
    end = started + max_wait_s
    last_turn = 0
    skip_sent = False
    last_lf = None
    while last_lf is None or time.monotonic() < end:
        lf = live.capture_and_read(task_hint=task, item_id=item.item_id)
        last_lf = lf
        if live.cancel_token.is_cancelled:
            return "cancelled", lf
        if lf.is_blank or lf.classification.page == "blocker:loading":
            live.sleep_cancellable(0.8)
            continue
        if has_network_error(lf.joined_text) or lf.has_any("日期变更", "日期已变更", "需要重新登录"):
            return "offline", lf
        if task == "exercise":
            turn = re.search(r"TURN\D{0,6}[0O]?([1-5S])\s*/\s*[0O]?[5S]", lf.joined_text, re.I)
            if turn:
                t_val = 5 if turn[1].upper() == "S" else int(turn[1])
                if t_val > last_turn:
                    last_turn = t_val
                    end = max(end, min(started + 900, time.monotonic() + 240))
        # Close flash sale BEFORE checking battle outcome!
        if any(k in lf.joined_text or k.upper() in lf.joined_text.upper() for k in FLASH_SALE_KEYWORDS):
            live.dismiss_safe_popups(lf, item_id=item.item_id, task=task)
            live.sleep_cancellable(0.8)
            continue
        if lf.has_any("LEVEL UP", "等级提升", "RANK升级", "RANK UP"):
            live.dismiss_safe_popups(lf, item_id=item.item_id, task=task)
            live.sleep_cancellable(0.7)
            continue

        tf = lf.to_task_frame(page_tag="battle_result")
        bo = classify_battle_result(tf)
        if bo.result == "lose":
            # Never tap retry!
            return "lose", lf
        # Also detect VICTORY / exercise FINISH settlement screen when giant banner OCR misses text
        if bo.result == "win" or (
            lf.has_any("战斗报告", "指挥官等级", "MVP") and lf.has_any("下一步", "返回主页", "奖励")
        ) or (task == "exercise" and lf.has_any("FINISH", "演习结束", "演习结果", "本次伤害")):
            # Restrict strictly to bottom-right button ROI so "NEXT Lv.66" at y=246 is never tapped!
            nxt = lf.find_text("下一步", "确定", "确认", "继续", "NEXT", "返回", roi=Region(900, 600, 380, 120))
            xy = nxt.box.center() if nxt else NEXT_BTN_XY
            live.tap(lf, xy[0], xy[1], detail=f"{task}_battle_next", permission_key=perm, item_id=item.item_id, task=task)
            live.sleep_cancellable(1.2)
            return "win", lf
        # In-battle skip button
        sk = lf.find_text("SKIP", "跳过", roi=Region(1080, 20, 190, 100))
        if sk is not None:
            if allow_skip and not skip_sent:
                skip_sent, _ = live.tap(lf, *sk.box.center(), detail=f"{task}_battle_skip",
                                        permission_key=perm, item_id=item.item_id, task=task)
            live.sleep_cancellable(1.2 if allow_skip else 3.0)
            continue
        # Also match `VICTORY` template when OCR misses stylized banner font
        if lf.find_text("跳过", "SKIP") is None and live.match_tpl(lf, live.victory_tpl, threshold=0.72) is not None:
            nxt = lf.find_text("下一步", "确定", "确认", "NEXT", "返回", roi=Region(900, 600, 380, 120))
            xy = nxt.box.center() if nxt else NEXT_BTN_XY
            live.tap(lf, xy[0], xy[1], detail=f"{task}_battle_next_tpl", permission_key=perm, item_id=item.item_id, task=task)
            live.sleep_cancellable(1.2)
            return "win", lf
        # Story-node detection (e.g. quest 5-22 is a pure story chapter with icon-only menu)
        if story_node and lf.has_any("第", "章节", "错位的齿轮", "对话") and not lf.has_any("TURN", "关卡准备", "主线关卡"):
            live.tap(lf, 1237, 42, detail="quest_story_menu", permission_key=perm, item_id=item.item_id, task=task)
            live.sleep_cancellable(0.7)
            lf_m = live.capture_and_read(task_hint=task, item_id=item.item_id)
            sk_m = lf_m.find_text("跳过", "SKIP")
            if sk_m is not None:
                live.tap(lf_m, *sk_m.box.center(), detail="quest_story_skip_menu", permission_key=perm, item_id=item.item_id, task=task)
                live.sleep_cancellable(1.2)
            elif not lf_m.is_blank and lf_m.classification.page != "blocker:loading" and is_pink_or_active_button(lf_m.image_bgr, Box(815, 24, 44, 40)):
                # Icon-only story toolbar: pink fast-forward skip icon is at (837, 43)
                live.tap(lf_m, 837, 43, detail="quest_story_skip_icon", permission_key=perm, item_id=item.item_id, task=task)
                live.sleep_cancellable(0.9)
            continue
        live.sleep_cancellable(3.0 if not allow_skip and lf.has_any("TURN", "SKIP") else 1.2)
    return "timeout", last_lf


def _wait_for_prep(live: LiveRuntimeSession, item: QueueItem) -> LiveFrame:
    return _read_until(live, item, lambda frame: frame.has_any("关卡准备", "编队列表", "一键编队")
                       and frame.find_text("出击", "开始战斗", roi=Region(960, 610, 310, 100)) is not None)


def _exercise_remaining(frame: LiveFrame) -> int | None:
    label = "".join(t.text for t in frame.texts if _box_in_roi(t.box, Region(1010, 518, 265, 52)))
    match = re.search(r"(?:还剩|剩余(?:次数)?)[：:]?([0-5])次", re.sub(r"\s+", "", label))
    return int(match[1]) if match else None


def _run_live_exercise(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    team = str(item.params_dict().get("team", "default"))
    ok_lv, lf = live.go_to_levels(item_id=item.item_id, task="exercise", perm=perm)
    if not ok_lv:
        return _outcome(item, TaskStatus.RECOGNITION, "exercise_levels_hub_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)
    btn = lf.find_text("战术演习", "演习")
    xy = btn.box.center() if btn else (1000, 463)
    live.tap(lf, xy[0], xy[1], detail="exercise_enter", permission_key=perm, item_id=item.item_id, task="exercise")
    live.sleep_cancellable(1.3)

    battles = 0
    last_lf = lf
    rem = None
    for idx in range(6):  # Final read verifies the last attempt without another sortie.
        if live.cancel_token.is_cancelled:
            return _outcome(item, TaskStatus.STOPPED, "cancelled", t0=t0, writes=live.total_writes - w0, last_frame_id=last_lf.frame_id)
        lf_e = live.capture_and_read(task_hint="exercise", item_id=item.item_id, fast=False)
        # Handle EXERCISES selector overlay (left card = active 战术演习, right card = 综合战术演习 which may be locked) and post-reset RESULT popup
        for _d in range(3):
            gen_ex = lf_e.find_text("综合战术演习", "综合演习", roi=Region(600, 440, 380, 170))
            if gen_ex is not None or lf_e.has_any("不断优化队伍编队", "收集战术演习记录"):
                live.tap(lf_e, 330, 420, detail="exercise_pick_regular", permission_key=perm, item_id=item.item_id, task="exercise")
                live.sleep_cancellable(1.6)
                lf_e = live.capture_and_read(task_hint="exercise", item_id=item.item_id, fast=False)
                continue
            if (
                lf_e.has_any("RESULT", "上次结算排名", "结算排名")
                or (lf_e.has_any("获得", "奖励") and not lf_e.has_any("出击准备"))
            ):
                live.dismiss_safe_popups(lf_e, item_id=item.item_id, task="exercise")
                live.sleep_cancellable(1.2)
                lf_e = live.capture_and_read(task_hint="exercise", item_id=item.item_id, fast=False)
            else:
                break
        last_lf = lf_e
        if _exercise_remaining(lf_e) is None:
            lf_e = _read_until(live, item, lambda f: _exercise_remaining(f) is not None or f.has_any("非活动期间", "非活動期間", "未开放", "不在活动期间"))
        if lf_e.has_any("非活动期间", "非活動期間", "未开放", "不在活动期间", "结算中"):
            return _home_outcome(live, item, TaskStatus.SKIPPED, "exercise_inactive_or_settling", t0=t0, w0=w0,
                                 details={"battles": battles})
        previous, rem = rem, _exercise_remaining(lf_e)
        if rem is None or (previous is not None and rem != previous - 1):
            rem = None
            break
        if not rem or idx == 5:
            break
        prep_btn = lf_e.find_text("出击准备", roi=Region(1020, 560, 255, 70))
        if prep_btn is not None and _is_active_pink(lf_e.image_bgr, prep_btn.box):
            live.tap(lf_e, *prep_btn.box.center(), detail="exercise_prep", permission_key=perm, item_id=item.item_id, task="exercise")
            live.sleep_cancellable(1.2)
            lf_p = _wait_for_prep(live, item)
            if not lf_p.has_any("关卡准备", "编队列表", "一键编队"):
                break
            if team != "default":
                lf_p = _apply_battle_team(live, lf_p, team, item_id=item.item_id, task="exercise", perm=perm)
                if lf_p is None:
                    ok, last, _ = live.ensure_home(item_id=item.item_id, task=item.task)
                    return _outcome(item, TaskStatus.RECOGNITION, "team_not_loaded", t0=t0,
                                    writes=live.total_writes - w0, last_frame_id=last.frame_id, cleanup_ok=ok)
            start_b = lf_p.find_text("出击", "开始战斗", "战斗开始", roi=Region(960, 610, 310, 100))
            if start_b is not None:
                sxy = start_b.box.center()
            else:
                break
            op_id = live.scoped_op_id("exercise", f"sortie_{idx}_{rem}")
            try:
                state = live.begin_op(op_id, "exercise", f"sortie_{rem}", item_id=item.item_id, expected_cost=1, pre_evidence=f"rem={rem}")
            except PendingOperationError as exc:
                return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0,
                                last_frame_id=lf_p.frame_id, pending_op=op_id, cleanup_ok=False, details={"battles": battles})
            if state != "CREATED":
                break
            st_deliv, rsn = _tap_delivery(live, lf_p, sxy[0], sxy[1], detail="exercise_start", permission_key=perm, item_id=item.item_id, task="exercise")
            if st_deliv == DELIVERY_SENT_UNKNOWN:
                live.unknown_op(op_id, reason="exercise_start_delivery_unknown")
                return _outcome(item, TaskStatus.UNKNOWN, "exercise_start_delivery_unknown", t0=t0,
                                writes=live.total_writes - w0, last_frame_id=lf_p.frame_id,
                                pending_op=op_id, cleanup_ok=False, details={"battles": battles})
            if st_deliv != DELIVERY_SENT_OK:
                live.reject_op(op_id, reason=rsn)
                break
            if live.cancel_token.is_cancelled:
                live.unknown_op(op_id, reason="cancelled_after_exercise_start")
                return _outcome(item, TaskStatus.UNKNOWN, "cancelled_after_exercise_start", t0=t0,
                                writes=live.total_writes - w0, last_frame_id=lf_p.frame_id,
                                pending_op=op_id, cleanup_ok=False, details={"battles": battles})
            res, lf_end = _play_battle_and_settle(
                live, item=item, task="exercise", perm=perm, allow_skip=(battles > 0 or rem < 5), max_wait_s=540.0
            )
            last_lf = lf_end
            if res == "win":
                expected_rem = rem - 1
                verified_rem = None
                for _q in range(4):
                    lf_q = live.capture_and_read(task_hint="exercise", item_id=item.item_id, fast=False)
                    if _is_unusable_post_frame(lf_q, min_frame_id=lf_end.frame_id):
                        live.sleep_cancellable(0.5)
                        continue
                    cur_rem = _exercise_remaining(lf_q)
                    if cur_rem == expected_rem:
                        verified_rem = cur_rem
                        last_lf = lf_q
                        break
                    live.sleep_cancellable(0.6)
                if verified_rem != expected_rem:
                    live.unknown_op(op_id, reason="exercise_quota_unverified")
                    return _outcome(item, TaskStatus.UNKNOWN, "exercise_quota_unverified", t0=t0,
                                    writes=live.total_writes - w0, last_frame_id=last_lf.frame_id,
                                    pending_op=op_id, cleanup_ok=False, details={"battles": battles})
                battles += 1
                live.confirm_op(op_id, actual_cost=1, post_evidence=f"exercise_finish:rem={verified_rem}")
                live.sleep_cancellable(1.0)
                continue
            live.unknown_op(op_id, reason=f"exercise_result:{res}")
            return _outcome(item, TaskStatus.UNKNOWN, f"exercise_{res}", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=lf_end.frame_id,
                            pending_op=op_id, cleanup_ok=False, details={"battles": battles})
        break

    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="exercise")
    status = TaskStatus.SUCCESS if battles > 0 else TaskStatus.SKIPPED
    if not ok_home and status == TaskStatus.SUCCESS:
        status = TaskStatus.RECOVERY
    if rem != 0:
        status = TaskStatus.RECOGNITION
    reason = "exercise_not_ready" if rem != 0 else ("exercise_completed" if battles else "exercise_remaining_zero")
    return _outcome(item, status, reason,
                    t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=(battles > 0), cleanup_ok=ok_home, details={"battles": battles})


def _extract_group_first_state(frame: LiveFrame) -> dict[str, Any]:
    """Extract active `first` suppression-battle branch state (difficulty + remaining count)."""
    has_first = frame.has_any("前半战", "前半戰") or (
        frame.has_any("压制战", "制压战") and frame.find_text("EASY", "NORMAL", "HARD") is not None
    )
    rem: int | None = None
    for tm in frame.texts:
        val = _parse_remaining_count(tm.text)
        if val is not None:
            rem = val
            break
    diff_btn = frame.find_text("EASY", "NORMAL", "HARD")
    sortie_btn = frame.find_text("出击", "挑战", "开始战斗", "开始", roi=Region(860, 480, 415, 230))
    return {
        "has_first": has_first,
        "remaining": rem,
        "difficulty_seen": diff_btn.text.strip().upper() if diff_btn is not None else "",
        "sortie_btn": sortie_btn,
    }


def _run_live_group(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    params = item.params_dict()
    branches = tuple(params.get("branches", ("first",)) or ())
    if not branches:
        return _outcome(item, TaskStatus.SKIPPED, "group_empty_branches", t0=t0, writes=0, last_frame_id=None,
                        details={"inactive": False, "window_status": "skipped", "sorties": 0})
    for br in branches:
        if br != "first":
            return _outcome(item, TaskStatus.BLOCKED, f"group_unsupported_branch:{br}", t0=t0, writes=0,
                            last_frame_id=None, details={"branch": br, "sorties": 0})
    difficulty = str(params.get("difficulty", "NORMAL") or "NORMAL").upper()
    teams_map = params.get("teams") if isinstance(params.get("teams"), Mapping) else {}
    team_mode = str(teams_map.get("first", "default") or "default")
    readonly_detect_only = bool(params.get("readonly_detect_only", False))

    ok_lv, lf = live.go_to_levels(item_id=item.item_id, task="group", perm=perm)
    if not ok_lv:
        return _outcome(item, TaskStatus.RECOGNITION, "group_levels_hub_missing", t0=t0, writes=live.total_writes - w0,
                        last_frame_id=lf.frame_id, cleanup_ok=False)

    # Check if levels hub already shows 压制战 inactive
    if lf.has_any(*NON_EVENT_WORDS):
        return _home_outcome(live, item, TaskStatus.SKIPPED, "group_inactive_non_event_period", t0=t0, w0=w0,
                             details={"inactive": True, "window_status": "inactive", "sorties": 0})

    # Try entering 社团 -> 压制战 to verify exact status
    grp_btn = lf.find_text("压制战", "制压战", "社团战")
    if grp_btn is not None:
        live.tap(lf, *grp_btn.box.center(), detail="group_enter_levels", permission_key=perm, item_id=item.item_id, task="group")
        live.sleep_cancellable(1.2)
    else:
        ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="group")
        if ok_home:
            guild_b = lf_h.find_text("社团", roi=Region(480, 625, 160, 95))
            gxy = guild_b.box.center() if guild_b else HOME_GUILD_XY
            live.tap(lf_h, gxy[0], gxy[1], detail="group_open_guild", permission_key=perm, item_id=item.item_id, task="group")
            live.sleep_cancellable(1.3)

    lf_g = live.capture_and_read(task_hint="group", item_id=item.item_id, fast=False)
    if lf_g.has_any(*NON_EVENT_WORDS):
        return _home_outcome(live, item, TaskStatus.SKIPPED, "group_inactive_non_event_period", t0=t0, w0=w0,
                             details={"inactive": True, "window_status": "inactive", "sorties": 0,
                                      "evidence": [t.text[:40] for t in lf_g.texts[:12]]})

    # If still in guild menu, tap 压制战 card if present
    sub_b = lf_g.find_text("压制战", "制压战", "集团战")
    if sub_b is not None and not _extract_group_first_state(lf_g)["has_first"]:
        live.tap(lf_g, *sub_b.box.center(), detail="group_enter_hub", permission_key=perm, item_id=item.item_id, task="group")
        live.sleep_cancellable(1.3)
        lf_g = live.capture_and_read(task_hint="group", item_id=item.item_id, fast=False)
        if lf_g.has_any(*NON_EVENT_WORDS):
            return _home_outcome(live, item, TaskStatus.SKIPPED, "group_inactive_non_event_period", t0=t0, w0=w0,
                                 details={"inactive": True, "window_status": "inactive", "sorties": 0})

    if readonly_detect_only:
        return _home_outcome(live, item, TaskStatus.SKIPPED, "group_readonly_detect_only", t0=t0, w0=w0,
                             details={"inactive": False, "window_status": "active", "readonly_detect_only": True, "sorties": 0})

    state = _extract_group_first_state(lf_g)
    if not state["has_first"]:
        return _home_outcome(live, item, TaskStatus.SKIPPED, "group_no_actionable_branch", t0=t0, w0=w0,
                             details={"inactive": False, "window_status": "unknown", "sorties": 0,
                                      "evidence": [t.text[:40] for t in lf_g.texts[:12]]})

    rem_before = state["remaining"]
    if rem_before == 0:
        return _home_outcome(live, item, TaskStatus.SKIPPED, "group_first_exhausted", t0=t0, w0=w0,
                             details={"branch": "first", "remaining": 0, "sorties": 0, "window_status": "active"})
    if rem_before is None:
        return _home_outcome(live, item, TaskStatus.RECOGNITION, "group_branch_unrecognized", t0=t0, w0=w0,
                             details={"branch": "first", "window_status": "active", "sorties": 0})

    diff_btn = lf_g.find_text(difficulty)
    if diff_btn is not None:
        live.tap(lf_g, *diff_btn.box.center(), detail=f"group_diff_{difficulty.lower()}", permission_key=perm, item_id=item.item_id, task="group")
        live.sleep_cancellable(0.8)
        lf_g = live.capture_and_read(task_hint="group", item_id=item.item_id, fast=False)

    sortie_btn = lf_g.find_text("出击", "挑战", "开始战斗", "开始", roi=Region(860, 480, 415, 230))
    if sortie_btn is None:
        return _home_outcome(live, item, TaskStatus.RECOGNITION, "group_branch_unrecognized", t0=t0, w0=w0,
                             details={"branch": "first", "window_status": "active", "remaining": rem_before, "sorties": 0})

    if team_mode != "default" and lf_g.has_any("编队列表", "一键编队"):
        lf_g = _apply_battle_team(live, lf_g, team_mode, item_id=item.item_id, task="group", perm=perm)
        if lf_g is None:
            return _home_outcome(live, item, TaskStatus.RECOGNITION, "team_not_loaded", t0=t0, w0=w0,
                                 details={"branch": "first", "window_status": "active", "sorties": 0})
        sortie_btn = lf_g.find_text("出击", "挑战", "开始战斗", "开始", roi=Region(860, 480, 415, 230))
        if sortie_btn is None:
            return _home_outcome(live, item, TaskStatus.RECOGNITION, "group_branch_unrecognized", t0=t0, w0=w0,
                                 details={"branch": "first", "window_status": "active", "remaining": rem_before, "sorties": 0})

    target = f"first_{difficulty.lower()}_r{rem_before}"
    pre_ev = f"branch=first;diff={difficulty};rem={rem_before};frame_id={lf_g.frame_id}"
    try:
        if isinstance(live, LiveRuntimeSession):
            st_op, op_id = live.begin_business_op("group", target, item_id=item.item_id, expected_cost=1, pre_evidence=pre_ev)
        else:
            op_id = live.scoped_op_id("group", target)
            st_op = live.begin_op(op_id, "group", target, item_id=item.item_id, expected_cost=1, pre_evidence=pre_ev)
    except PendingOperationError as exc:
        op_id = live.scoped_op_id("group", target)
        return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0,
                        last_frame_id=lf_g.frame_id, pending_op=op_id, cleanup_ok=False,
                        details={"branch": "first", "halt_queue": True})
    if st_op == "ALREADY_CONFIRMED":
        return _home_outcome(live, item, TaskStatus.SKIPPED, "group_already_confirmed", t0=t0, w0=w0,
                             confirmed=True, details={"branch": "first", "window_status": "active", "sorties": 0})
    if st_op != "CREATED":
        return _home_outcome(live, item, TaskStatus.SKIPPED, f"group_ledger_state:{st_op}", t0=t0, w0=w0,
                             details={"branch": "first", "window_status": "active", "sorties": 0})

    pre_fid = lf_g.frame_id
    st_deliv, rsn = _tap_delivery(live, lf_g, *sortie_btn.box.center(), detail=f"group_sortie_first_{difficulty.lower()}",
                                  permission_key=perm, item_id=item.item_id, task="group")
    if st_deliv == DELIVERY_SENT_UNKNOWN:
        live.unknown_op(op_id, reason="group_sortie_delivery_unknown")
        return _outcome(item, TaskStatus.UNKNOWN, "group_sortie_delivery_unknown", t0=t0,
                        writes=live.total_writes - w0, last_frame_id=lf_g.frame_id, pending_op=op_id,
                        cleanup_ok=False, details={"branch": "first", "window_status": "active", "halt_queue": True})
    if st_deliv != DELIVERY_SENT_OK:
        live.reject_op(op_id, reason=rsn)
        return _outcome(item, TaskStatus.BLOCKED, rsn, t0=t0, writes=live.total_writes - w0,
                        last_frame_id=lf_g.frame_id, details={"branch": "first", "sorties": 0})

    res, lf_end = _play_battle_and_settle(live, item=item, task="group", perm=perm, allow_skip=True)
    if res == "win":
        rem_after: int | None = None
        for _v in range(3):
            live.sleep_cancellable(0.8)
            lf_after = live.capture_and_read(task_hint="group", item_id=item.item_id, fast=False)
            if _is_unusable_post_frame(lf_after, min_frame_id=pre_fid):
                continue
            rem_after = _extract_group_first_state(lf_after)["remaining"]
            if rem_after == rem_before - 1:
                break
        if rem_after != rem_before - 1:
            live.unknown_op(op_id, reason=f"group_remaining_unverified:{rem_before}->{rem_after}")
            return _outcome(item, TaskStatus.UNKNOWN, "group_remaining_unverified", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=lf_end.frame_id, pending_op=op_id,
                            cleanup_ok=False,
                            details={"branch": "first", "difficulty": difficulty, "remaining_before": rem_before,
                                     "remaining_after": rem_after, "halt_queue": True})
        live.confirm_op(op_id, actual_cost=1, post_evidence=f"win:first:{difficulty}:rem={rem_before}->{rem_after}")
        return _home_outcome(live, item, TaskStatus.SUCCESS, "group_first_verified", t0=t0, w0=w0,
                             confirmed=True,
                             details={"branch": "first", "difficulty": difficulty, "window_status": "active",
                                      "remaining_before": rem_before, "remaining_after": rem_after, "sorties": 1})
    if res == "lose":
        live.confirm_op(op_id, actual_cost=0, post_evidence=f"defeat:first:{difficulty}", reason="defeat_no_retry")
        return _home_outcome(live, item, TaskStatus.SKIPPED, "group_defeat_stopped_no_retry", t0=t0, w0=w0,
                             confirmed=True,
                             details={"branch": "first", "difficulty": difficulty, "window_status": "active", "sorties": 1})
    live.unknown_op(op_id, reason=f"group_battle:{res}")
    return _outcome(item, TaskStatus.UNKNOWN, f"group_battle_{res}", t0=t0, writes=live.total_writes - w0,
                    last_frame_id=lf_end.frame_id, pending_op=op_id, cleanup_ok=False,
                    details={"branch": "first", "difficulty": difficulty, "halt_queue": True})


def _detect_quest_difficulty(image_bgr: Any) -> str | None:
    """Detect NORMAL (blue) vs HARD (red) from the left quest banner Box(30, 515, 420, 65)."""
    if image_bgr is None:
        return None
    arr = np.asarray(image_bgr)
    if arr.ndim != 3 or arr.shape[0] < 580 or arr.shape[1] < 450:
        return None
    patch = arr[515:580, 30:450]
    b_mean = float(patch[:, :, 0].mean())
    r_mean = float(patch[:, :, 2].mean())
    if b_mean > r_mean + 25.0:
        return "normal"
    if r_mean > b_mean + 25.0:
        return "hard"
    return None


def _ensure_quest_difficulty(
    live: LiveRuntimeSession,
    lf_q: LiveFrame,
    target_diff: str,
    *,
    item_id: str,
    task: str,
    perm: str,
) -> LiveFrame:
    """Toggle 修改难度 (1161, 553) until the quest/event banner matches target_diff ('normal'|'hard')."""
    if target_diff not in ("normal", "hard"):
        return lf_q
    cur = _detect_quest_difficulty(lf_q.image_bgr)
    if cur == target_diff:
        return lf_q
    btn = lf_q.find_text("修改难度", roi=Region(1060, 520, 210, 70))
    if btn is None and (cur is None or not lf_q.has_any("开始关卡", "开始任务")):
        return lf_q
    xy = btn.box.center() if btn is not None else (1161, 553)
    live.emit("decision", {
        "item_id": item_id, "task": task, "frame_id": lf_q.frame_id,
        "intent": f"switch_difficulty_{target_diff}", "from": cur or "unknown", "to": target_diff,
    })
    live.tap(lf_q, xy[0], xy[1], detail=f"{task}_toggle_difficulty_{target_diff}", permission_key=perm, item_id=item_id, task=task)
    live.sleep_cancellable(1.4)
    lf_after = live.capture_and_read(task_hint=task, item_id=item_id, fast=False)
    for _ in range(3):
        if _detect_quest_difficulty(lf_after.image_bgr) == target_diff:
            break
        if live.cancel_token.is_cancelled or has_network_error(lf_after.joined_text):
            break
        live.sleep_cancellable(0.45)
        lf_after = live.capture_and_read(task_hint=task, item_id=item_id, fast=False)
    return lf_after


def _is_preset_read_button_enabled(image_bgr: Any, x: int, y: int) -> bool:
    """On 编队列表 modal, empty slots have dark grey 读取 (~V<145) while populated slots are bright."""
    if image_bgr is None:
        return False
    arr = np.asarray(image_bgr)
    if arr.ndim != 3:
        return False
    h, w = arr.shape[:2]
    x0, y0 = max(0, x - 26), max(0, y - 14)
    x1, y1 = min(w, x + 26), min(h, y + 14)
    patch = arr[y0:y1, x0:x1]
    if patch.size == 0:
        return False
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    return float(hsv[:, :, 2].mean()) >= 155.0


def _apply_battle_team(
    live: LiveRuntimeSession,
    lf_prep: LiveFrame,
    team_mode: str,
    *,
    item_id: str,
    task: str,
    perm: str,
) -> LiveFrame | None:
    """Apply 'default', auto-team ('power'|'defense'|'balance'), or preset ('preset_1'..'preset_9') on 关卡准备."""
    if not team_mode or team_mode == "default":
        return lf_prep

    if team_mode in ("power", "defense", "balance"):
        at_btn = lf_prep.find_text("一键编队", "键编队", roi=Region(1080, 575, 195, 65))
        at_xy = at_btn.box.center() if at_btn is not None else (1189, 605)
        live.tap(lf_prep, at_xy[0], at_xy[1], detail=f"{task}_open_auto_team", permission_key=perm, item_id=item_id, task=task)
        live.sleep_cancellable(1.1)
        lf_at = live.capture_and_read(task_hint=task, item_id=item_id, fast=False)
        labels = {"power": ("火力", (492, 433)), "defense": ("防御", (640, 433)), "balance": ("平衡", (787, 433))}
        kw, fb_xy = labels[team_mode]
        m_btn = lf_at.find_text(kw, roi=Region(380, 340, 520, 140))
        m_xy = m_btn.box.center() if m_btn is not None else fb_xy
        live.tap(lf_at, m_xy[0], m_xy[1], detail=f"{task}_auto_team_{team_mode}", permission_key=perm, item_id=item_id, task=task)
        live.sleep_cancellable(1.2)
        return live.capture_and_read(task_hint=task, item_id=item_id, fast=False)

    if team_mode.startswith("preset_"):
        try:
            slot = int(team_mode.split("_", 1)[1])
        except ValueError:
            return lf_prep
        if not (1 <= slot <= 9):
            return lf_prep
        tl_btn = lf_prep.find_text("编队列表", roi=Region(1080, 525, 195, 65))
        tl_xy = tl_btn.box.center() if tl_btn is not None else (1181, 559)
        live.tap(lf_prep, tl_xy[0], tl_xy[1], detail=f"{task}_open_team_list", permission_key=perm, item_id=item_id, task=task)
        live.sleep_cancellable(1.2)

        col = (slot - 1) % 3
        row = (slot - 1) // 3
        col_x = (415, 770, 1123)[col]
        for attempt in range(3):
            lf_tl = live.capture_and_read(task_hint=task, item_id=item_id)
            if lf_tl.has_any("保存", "读取") and lf_tl.has_any("关闭", "编队列表"):
                break
            live.sleep_cancellable(0.4)
        else:
            return None
        if row == 0:
            read_y = 198
        elif row == 1:
            read_y = 587
        else:
            if not live.swipe(640, 520, 640, 160, duration_ms=450, lf=lf_tl):
                return None
            live.sleep_cancellable(1.1)
            lf_tl = live.capture_and_read(task_hint=task, item_id=item_id, fast=False)
            read_y = 492
            rb = lf_tl.find_text("读取", roi=Region(col_x - 50, 440, 100, 110))
            if rb is None:
                return None
            col_x, read_y = rb.box.center()

        if _is_preset_read_button_enabled(lf_tl.image_bgr, col_x, read_y):
            live.emit("decision", {
                "item_id": item_id, "task": task, "frame_id": lf_tl.frame_id,
                "intent": f"apply_team_{team_mode}", "x": col_x, "y": read_y,
            })
            ok, _ = live.tap(lf_tl, col_x, read_y, detail=f"{task}_team_load_{team_mode}", permission_key=perm, item_id=item_id, task=task)
            if not ok:
                return None
            live.sleep_cancellable(1.3)
        else:
            live.emit("decision", {
                "item_id": item_id, "task": task, "frame_id": lf_tl.frame_id,
                "intent": f"team_preset_empty_{team_mode}", "reason": "read_button_disabled",
            })
            return None
        lf_after = live.capture_and_read(task_hint=task, item_id=item_id, fast=False)
        if not lf_after.has_any("唤起调用", "将读取以下队伍", "是否读取"):
            live.sleep_cancellable(0.5)
            lf_after = live.capture_and_read(task_hint=task, item_id=item_id)
        if lf_after.has_any("唤起调用", "将读取以下队伍", "是否读取"):
            ok_b = lf_after.find_text("确定", "确认", roi=Region(620, 560, 280, 120))
            oxy = ok_b.box.center() if ok_b is not None else (758, 635)
            ok, _ = live.tap(lf_after, oxy[0], oxy[1], detail=f"{task}_team_load_confirm_{team_mode}", permission_key=perm, item_id=item_id, task=task)
            if not ok:
                return None
            live.sleep_cancellable(1.2)
            lf_after = live.capture_and_read(task_hint=task, item_id=item_id, fast=False)
        else:
            return None
        if lf_after.has_any("关闭") and lf_after.has_any("编队列表"):
            cl = lf_after.find_text("关闭", roi=Region(520, 610, 240, 75))
            cxy = cl.box.center() if cl is not None else (640, 647)
            live.tap(lf_after, cxy[0], cxy[1], detail=f"{task}_close_team_list", permission_key=NAV_PERM, item_id=item_id, task=task)
            live.sleep_cancellable(1.0)
            lf_after = live.capture_and_read(task_hint=task, item_id=item_id, fast=False)
        return lf_after

    return lf_prep


def _run_live_quest(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    params = item.params_dict()
    times = int(params.get("times", 1))
    difficulty = str(params.get("difficulty", "normal"))
    team = str(params.get("team", "default"))
    if times == -1:
        times = 20  # bounded safety cap per live invocation
    ok_lv, lf = live.go_to_levels(item_id=item.item_id, task="quest", perm=perm)
    if not ok_lv:
        return _outcome(item, TaskStatus.RECOGNITION, "quest_levels_hub_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)

    btn = lf.find_text("主线关卡", exact=True) or lf.find_text("主线关卡")
    if btn is None:
        return _outcome(item, TaskStatus.RECOGNITION, "quest_entry_not_found", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)
    live.tap(lf, *btn.box.center(), detail="quest_enter", permission_key=perm, item_id=item.item_id, task="quest")
    live.sleep_cancellable(1.3)

    # Read quest screen after tapping 主线关卡 (wait briefly for transition)
    advanced = 0
    stages_seen: list[str] = []
    last_lf = lf
    for idx in range(times):
        if live.cancel_token.is_cancelled:
            return _outcome(item, TaskStatus.STOPPED, "cancelled", t0=t0, writes=live.total_writes - w0, last_frame_id=last_lf.frame_id)
        lf_q = _read_until(live, item, lambda f: f.has_any("修改难度", "开始关卡") and not f.has_any("迷宫探索"))
        if not lf_q.has_any("修改难度", "开始关卡") or lf_q.has_any("迷宫探索"):
            break
        if idx == 0:
            lf_q = _ensure_quest_difficulty(live, lf_q, difficulty, item_id=item.item_id, task="quest", perm=perm)
        if _detect_quest_difficulty(lf_q.image_bgr) != difficulty:
            break
        last_lf = lf_q
        start_stage_txt = " ".join(t.text for t in lf_q.texts if _box_in_roi(t.box, Region(980, 580, 290, 120)))
        m_btn_st = STAGE_RE.search(start_stage_txt)
        if not m_btn_st or "CLEAR" in start_stage_txt.upper():
            break
        stage_before = f"{m_btn_st[1]}-{m_btn_st[2]}"
        if stage_before in stages_seen:
            break
        stages_seen.append(stage_before)
        go_btn = lf_q.find_text("开始关卡", "出击", "挑战", "开始", "编成", "准备", roi=Region(960, 590, 310, 120))
        if go_btn is None and lf_q.has_any("STORY", "主线关卡", "MAINQUEST") and not lf_q.has_any("迷宫探索"):
            go_xy = BATTLE_START_XY
        elif go_btn is not None:
            go_xy = go_btn.box.center()
        else:
            break
        attempt = 0
        op_id = ""
        state = ""
        while not live.cancel_token.is_cancelled:
            suffix = f"retry{attempt}" if attempt > 1 else ("retry" if attempt else "")
            op_id = live.scoped_op_id("quest", f"{difficulty}_{stage_before}", suffix)
            state = live.begin_op(op_id, "quest", f"{difficulty}:{stage_before}", item_id=item.item_id,
                                  pre_evidence=f"diff={difficulty};stage={stage_before}")
            if state != "PREVIOUSLY_REJECTED":
                break
            attempt += 1
        if state != "CREATED":
            break
        st_open, rsn_open = _tap_delivery(live, lf_q, go_xy[0], go_xy[1], detail="quest_open_prep", permission_key=perm, item_id=item.item_id, task="quest")
        if st_open == DELIVERY_SENT_UNKNOWN:
            live.unknown_op(op_id, reason="quest_open_prep_delivery_unknown")
            return _outcome(item, TaskStatus.UNKNOWN, "quest_open_prep_delivery_unknown", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=lf_q.frame_id,
                            pending_op=op_id, cleanup_ok=False)
        if st_open != DELIVERY_SENT_OK:
            live.reject_op(op_id, reason=rsn_open)
            break
        live.sleep_cancellable(1.2)
        lf_p = _read_until(live, item, lambda f: f.has_any("关卡准备", "编队列表", "一键编队", "跳过", "SKIP"))
        if team != "default" and lf_p.has_any("关卡准备", "编队列表", "一键编队"):
            lf_p = _apply_battle_team(live, lf_p, team, item_id=item.item_id, task="quest", perm=perm)
            if lf_p is None:
                live.reject_op(op_id, reason="team_not_loaded")
                ok, last, _ = live.ensure_home(item_id=item.item_id, task=item.task)
                return _outcome(item, TaskStatus.RECOGNITION, "team_not_loaded", t0=t0,
                                writes=live.total_writes - w0, last_frame_id=last.frame_id, cleanup_ok=ok)
        start_b = lf_p.find_text("出击", "开始战斗", "跳过", "SKIP", roi=Region(960, 610, 310, 100))
        if start_b is not None:
            st_deliv, rsn = _tap_delivery(live, lf_p, *start_b.box.center(), detail="quest_start_battle", permission_key=perm, item_id=item.item_id, task="quest")
            if st_deliv == DELIVERY_SENT_UNKNOWN:
                live.unknown_op(op_id, reason="quest_start_delivery_unknown")
                return _outcome(item, TaskStatus.UNKNOWN, "quest_start_delivery_unknown", t0=t0,
                                writes=live.total_writes - w0, last_frame_id=lf_p.frame_id,
                                pending_op=op_id, cleanup_ok=False)
            if st_deliv != DELIVERY_SENT_OK:
                live.reject_op(op_id, reason=rsn)
                break
        elif lf_p.has_any("跳过", "SKIP"):
            sk = lf_p.find_text("跳过", "SKIP")
            if sk is not None:
                st_deliv, rsn = _tap_delivery(live, lf_p, *sk.box.center(), detail="quest_story_skip", permission_key=perm, item_id=item.item_id, task="quest")
                if st_deliv == DELIVERY_SENT_UNKNOWN:
                    live.unknown_op(op_id, reason="quest_skip_delivery_unknown")
                    return _outcome(item, TaskStatus.UNKNOWN, "quest_skip_delivery_unknown", t0=t0,
                                    writes=live.total_writes - w0, last_frame_id=lf_p.frame_id,
                                    pending_op=op_id, cleanup_ok=False)
                if st_deliv != DELIVERY_SENT_OK:
                    live.reject_op(op_id, reason=rsn)
                    break
                live.sleep_cancellable(0.8)
        res, lf_end = _play_battle_and_settle(live, item=item, task="quest", perm=perm, story_node=start_b is None)
        last_lf = lf_end
        if res == "win":
            advanced += 1
            live.confirm_op(op_id, actual_cost=0, post_evidence=f"win:{difficulty}:{stage_before}")
            live.sleep_cancellable(1.0)
            continue
        if res == "lose":
            live.confirm_op(op_id, actual_cost=0, post_evidence=f"defeat:{difficulty}:{stage_before}", reason="defeat_no_retry")
            ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="quest")
            return _outcome(item, TaskStatus.SKIPPED if advanced == 0 else TaskStatus.SUCCESS,
                            "quest_defeat_stopped_no_retry", t0=t0, writes=live.total_writes - w0,
                            last_frame_id=lf_h.frame_id, confirmed=(advanced > 0), cleanup_ok=ok_home,
                            details={"advanced": advanced, "stages": stages_seen, "difficulty": difficulty, "team": team, "result": "lose", "halt_queue": True})
        live.unknown_op(op_id, reason=f"quest_result:{res}")
        return _outcome(item, TaskStatus.UNKNOWN, f"quest_{res}", t0=t0, writes=live.total_writes - w0,
                        last_frame_id=lf_end.frame_id, pending_op=op_id, cleanup_ok=False)

    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="quest")
    status = TaskStatus.SUCCESS if advanced > 0 else TaskStatus.SKIPPED
    if not ok_home and status == TaskStatus.SUCCESS:
        status = TaskStatus.RECOVERY
    return _outcome(item, status, "quest_advanced" if advanced > 0 else "quest_no_progress",
                    t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=(advanced > 0), cleanup_ok=ok_home,
                    details={"advanced": advanced, "stages": stages_seen, "difficulty": difficulty, "team": team})


def _run_live_sim(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    params = item.params_dict()
    branches = list(params.get("branches", ("main",)))
    if not branches:
        return _outcome(item, TaskStatus.SKIPPED, "sim_empty_branches", t0=t0, writes=0, last_frame_id=None)

    ok_lv, lf = live.go_to_levels(item_id=item.item_id, task="sim", perm=perm)
    if not ok_lv:
        return _outcome(item, TaskStatus.RECOGNITION, "sim_levels_hub_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)
    btn = lf.find_text("模拟战", "模拟")
    xy = btn.box.center() if btn else (826, 458)
    live.tap(lf, xy[0], xy[1], detail="sim_enter", permission_key=perm, item_id=item.item_id, task="sim")
    live.sleep_cancellable(1.2)

    # Card centres on the 1280x720 branch selector. Main stages can carry
    # the same attribute title as a limited branch, but have no daily counter.
    cards = {"main": (640, 250), "aggressive": (330, 428), "smart": (950, 428),
             "shy": (330, 556), "cute": (950, 556)}
    teams = params.get("teams") or {}
    per_branch: dict[str, int] = {}
    locked: list[str] = []
    wins_total = 0
    reason = "sim_no_wins"

    def on_selector(f: LiveFrame) -> bool:
        return f.has_any("模拟战斗") and f.has_any("排名") and f.has_any("ATTRIBUTES", "SIMULATE", "解锁")

    def stage_number(f: LiveFrame) -> int | None:
        label = "".join(t.text for t in f.texts if _box_in_roi(t.box, Region(876, 634, 169, 85)))
        match = re.search(r"(\d{1,4})$", label.strip())
        return int(match[1]) if match and f.has_any("出击准备") else None

    for br in branches:
        if live.cancel_token.is_cancelled:
            break
        selector = _read_until(live, item, on_selector)
        if not on_selector(selector):
            reason = "sim_selector_unverified"
            break
        x, y = cards[br]
        per_branch[br] = 0
        if br != "main":
            roi = Region(x - 290, y - 53, 580, 106)
            if (selector.find_text("解锁", "未开放", "UTC", roi=roi)
                    or selector.image_bgr[y-45:y+45, x-250:x+250].mean() < 90):
                locked.append(br)
                continue
        live.tap(selector, x, y, detail=f"sim_branch_{br}", permission_key=perm, item_id=item.item_id, task="sim")
        live.sleep_cancellable(1.2)
        limit = int(params.get("main_limit", 1)) if br == "main" else 10
        previous = remaining = None
        for _ in range(limit):
            if live.cancel_token.is_cancelled:
                break
            stage = _read_until(live, item, lambda f: stage_number(f) not in (None, previous))
            number = stage_number(stage)
            if number is None or (previous is not None and number != previous + 1):
                reason = "sim_stage_unverified"
                break
            counter = "".join(t.text for t in stage.texts if _box_in_roi(t.box, Region(1040, 610, 230, 47)))
            count = _parse_remaining_count(counter.replace(" ", ""))
            if ((br == "main") != (count is None) or (remaining is not None and count != remaining - 1)):
                reason = "sim_counter_unverified"
                break
            if count == 0:
                break
            previous, remaining = number, count
            go = stage.find_text("出击准备", roi=Region(1040, 650, 235, 65))
            if not go or not is_pink_or_active_button(stage.image_bgr, go.box):
                reason = "sim_prep_unverified"
                break
            live.tap(stage, *go.box.center(), detail=f"sim_prep_{br}", permission_key=perm, item_id=item.item_id, task="sim")
            live.sleep_cancellable(1.0)
            prep = _wait_for_prep(live, item)
            if not prep.has_any("关卡准备", "编队列表", "一键编队"):
                reason = "sim_prep_unverified"
                break
            prep = _apply_battle_team(live, prep, str(teams.get(br, "default")),
                                      item_id=item.item_id, task="sim", perm=perm)
            if prep is None:
                reason = "team_not_loaded"
                break
            start = prep.find_text("出击", "开始战斗", roi=Region(960, 610, 310, 100))
            if not start or not prep.has_any("关卡准备", "一键编队"):
                reason = "sim_start_unverified"
                break
            op_id = live.scoped_op_id("sim", f"{br}_stage_{number}")
            try:
                state = live.begin_op(op_id, "sim", br, item_id=item.item_id, expected_cost=int(br != "main"),
                                      pre_evidence=f"stage={number};remaining={count}")
            except PendingOperationError as exc:
                return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0,
                                last_frame_id=prep.frame_id, pending_op=op_id, cleanup_ok=False)
            if state != "CREATED":
                reason = "sim_already_recorded"
                break
            st_deliv, why = _tap_delivery(live, prep, *start.box.center(), detail=f"sim_start_{br}",
                                          permission_key=perm, item_id=item.item_id, task="sim")
            if st_deliv == DELIVERY_SENT_UNKNOWN:
                live.unknown_op(op_id, reason="sim_start_delivery_unknown")
                return _outcome(item, TaskStatus.UNKNOWN, "sim_start_delivery_unknown", t0=t0,
                                writes=live.total_writes - w0, last_frame_id=prep.frame_id,
                                pending_op=op_id, cleanup_ok=False)
            if st_deliv != DELIVERY_SENT_OK:
                live.reject_op(op_id, reason=why)
                reason = "sim_start_not_sent"
                break
            if live.cancel_token.is_cancelled:
                live.unknown_op(op_id, reason="cancelled_after_sim_start")
                return _outcome(item, TaskStatus.UNKNOWN, "cancelled_after_sim_start", t0=t0,
                                writes=live.total_writes - w0, last_frame_id=prep.frame_id,
                                pending_op=op_id, cleanup_ok=False)
            res, end = _play_battle_and_settle(live, item=item, task="sim", perm=perm, max_wait_s=240)
            if res == "lose":
                live.confirm_op(op_id, actual_cost=0, post_evidence=f"defeat:{br}", reason="defeat_no_retry")
                reason = "sim_defeat_stopped_no_retry"
                break
            if res != "win":
                live.unknown_op(op_id, reason=f"sim_result:{res}")
                return _outcome(item, TaskStatus.UNKNOWN, f"sim_{res}", t0=t0, writes=live.total_writes - w0,
                                last_frame_id=end.frame_id, pending_op=op_id, cleanup_ok=False)
            if br != "main" and remaining is not None:
                expected_rem = remaining - 1
                verified_rem = None
                for _q in range(4):
                    lf_q = live.capture_and_read(task_hint="sim", item_id=item.item_id, fast=False)
                    if _is_unusable_post_frame(lf_q, min_frame_id=end.frame_id):
                        live.sleep_cancellable(0.5)
                        continue
                    counter_q = "".join(t.text for t in lf_q.texts if _box_in_roi(t.box, Region(1040, 610, 230, 47)))
                    cur_rem = _parse_remaining_count(counter_q.replace(" ", ""))
                    if cur_rem == expected_rem:
                        verified_rem = cur_rem
                        end = lf_q
                        break
                    live.sleep_cancellable(0.6)
                if verified_rem != expected_rem:
                    live.unknown_op(op_id, reason="sim_quota_unverified")
                    return _outcome(item, TaskStatus.UNKNOWN, "sim_quota_unverified", t0=t0,
                                    writes=live.total_writes - w0, last_frame_id=end.frame_id,
                                    pending_op=op_id, cleanup_ok=False)
            live.confirm_op(op_id, actual_cost=int(br != "main"), post_evidence=f"win:{br}:{number}")
            wins_total += 1
            per_branch[br] += 1
            reason = "sim_completed"
            live.sleep_cancellable(1.0)
        if reason not in ("sim_completed", "sim_no_wins") or br == branches[-1]:
            break
        current = _read_until(live, item, lambda f: on_selector(f) or stage_number(f) is not None)
        if not on_selector(current) and stage_number(current) is not None:
            live.tap(current, *BACK_BTN_XY, detail=f"sim_back_{br}", permission_key=NAV_PERM, item_id=item.item_id, task="sim")
            live.sleep_cancellable(0.9)

    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="sim")
    status = TaskStatus.SUCCESS if wins_total else TaskStatus.SKIPPED
    if reason.endswith("unverified") or reason == "team_not_loaded":
        status = TaskStatus.RECOGNITION
    if not ok_home:
        status = TaskStatus.RECOVERY
    return _outcome(item, status, reason, t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=bool(wins_total), cleanup_ok=ok_home,
                    details={"wins_total": wins_total, "branches": per_branch, "locked": locked})


DAILY_ROI_TABS = Region(0, 180, 220, 420)
DAILY_ROI_CLAIM = Region(1000, 612, 280, 108)
_DAILY_CHILD_LABELS: dict[str, tuple[str, ...]] = {
    "sim_main": ("模拟战",),
    "dig_normal": ("采掘", "采矿"),
    "activity": ("课外活动", "派遣"),
    "enhance": ("角色强化", "学员强化", "等级链接", "强化角色"),
}
_DAILY_COMPLETE_WORDS: tuple[str, ...] = ("已通关每日任务", "已通关", "距离下次任务更新", "已全部领取")
_DAILY_PAID_OR_DONE_WORDS: tuple[str, ...] = ("快速", "付费", "购买", "钻石", "矿石", "已完成", "已领取")


def probe_daily_rois_readonly(ocr: OcrEngine | None, image_bgr: Any, *, frame_id: int) -> dict[str, Any]:
    """Read-only dual-ROI precheck for daily tabs + claim button (never decides clicks or payments)."""
    if ocr is None:
        return {
            "ok": False,
            "should_full_recheck": True,
            "tab_texts": [],
            "claim_texts": [],
            "roi_ms": 0.0,
            "device_writes": 0,
            "error": "ocr_not_initialized",
        }
    t0 = time.perf_counter()
    res = ocr.recognize_regions(
        image_bgr,
        (DAILY_ROI_TABS, DAILY_ROI_CLAIM),
        frame_id=frame_id,
        min_score=0.45,
    )
    roi_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if res.status not in (VisionStatus.HIT, VisionStatus.NOT_HIT):
        return {
            "ok": False,
            "should_full_recheck": True,
            "tab_texts": [],
            "claim_texts": [],
            "roi_ms": roi_ms,
            "device_writes": 0,
            "error": res.error or str(res.status),
        }
    tab_texts: list[str] = []
    claim_texts: list[str] = []
    for m in res.matches:
        if _box_in_roi(m.box, DAILY_ROI_TABS):
            tab_texts.append(m.text)
        elif _box_in_roi(m.box, DAILY_ROI_CLAIM):
            claim_texts.append(m.text)
    should_full_recheck = (
        not tab_texts
        or any(k in t for t in claim_texts for k in ("一键领取", "批量领取", "全部领取"))
        or any(k in t for t in tab_texts for k in ("每日", "每周", "成就"))
    )
    return {
        "ok": True,
        "should_full_recheck": should_full_recheck,
        "tab_texts": tab_texts,
        "claim_texts": claim_texts,
        "roi_ms": roi_ms,
        "device_writes": 0,
        "error": "",
    }


def _daily_tab_active(frame: LiveFrame, label: str) -> bool:
    tab = frame.find_text(label, roi=DAILY_ROI_TABS)
    if tab is None or frame.is_blank or frame.read_error:
        return False
    _, y = tab.box.center()
    patch = frame.image_bgr[y-22:y+22, 24:138]
    if not patch.size:
        return False
    h, sat, val = cv2.split(cv2.cvtColor(patch, cv2.COLOR_BGR2HSV))
    return float(((h > 89) & (h < 123) & (sat > 120) & (val > 155)).mean()) > 0.45


def _daily_claim_button(frame: LiveFrame):
    return frame.find_text("一键领取", "批量领取", "全部领取", roi=DAILY_ROI_CLAIM)


def _daily_enabled(frame: LiveFrame, button: TextMatch) -> bool:
    # Disabled buttons are still magenta. Only the luminous pink fill is actionable.
    x, y = button.box.center()
    patch = frame.image_bgr[y-17:y+17, x-80:x+80]
    if not patch.size:
        return False
    h, sat, val = cv2.split(cv2.cvtColor(patch, cv2.COLOR_BGR2HSV))
    return float(((h >= 145) & (sat > 86) & (val >= 212)).mean()) > 0.35


def _daily_pending_detail(frame: LiveFrame, child: str) -> tuple[bool, tuple[int, int] | None, str]:
    """Return (is_pending, (cur, total) | None, reason_code) using strict same-card row matching.

    In 720p mission cards, the progress fraction sits inside the same card directly below the
    title (dy around +55..+68 px) and left of the reward icon (x < 760). Adjacent cards are
    ~120 px apart; intervening card titles cut off the search band to prevent cross-row reads.
    """
    if not _daily_tab_active(frame, "每日"):
        return False, None, "tab_not_active"
    if frame.has_any("已通关每日任务", "距离下次任务更新", "已全部领取"):
        return False, None, "completed"
    target_labels = _DAILY_CHILD_LABELS[child]
    other_labels = tuple(k for key, vals in _DAILY_CHILD_LABELS.items() if key != child for k in vals)
    saw_paid_or_done = False
    saw_label_ambiguous = False
    for text in frame.texts:
        x, y = text.box.center()
        if not 220 < x < 1010 or not any(k in text.text for k in target_labels):
            continue
        # Detect the nearest intervening card title below this label (prevents cross-row bleed)
        cutoff_y = y + 78
        for other in frame.texts:
            if other is text:
                continue
            ox, oy = other.box.center()
            if 165 < ox < 760 and (y + 20) < oy <= cutoff_y:
                otxt = other.text.strip()
                if any(k in otxt for k in other_labels):
                    cutoff_y = min(cutoff_y, oy - 1)
                elif not re.search(r"\d+\s*[/／]\s*\d+", otxt) and len(otxt) >= 4 and not otxt.startswith(("×", "x", "+")):
                    cutoff_y = min(cutoff_y, oy - 1)
        band_texts = [
            t for t in frame.texts
            if -12 <= (t.box.center()[1] - y) <= (cutoff_y - y) and 165 < t.box.center()[0] < 1020
        ]
        row = " ".join(t.text for t in band_texts)
        if any(word in row for word in _DAILY_PAID_OR_DONE_WORDS):
            saw_paid_or_done = True
            continue
        prog_row = " ".join(t.text for t in band_texts if 165 < t.box.center()[0] < 760)
        values = re.findall(r"(\d+)\s*[/／]\s*(\d+)", prog_row)
        if len(values) > 1:
            return False, None, "recognition_insufficient"
        if len(values) == 1:
            cur, total = int(values[0][0]), int(values[0][1])
            if total <= 0:
                return False, None, "recognition_insufficient"
            if cur < total:
                return True, (cur, total), "deficit"
            return False, (cur, total), "completed"
        saw_label_ambiguous = True
    if saw_label_ambiguous:
        return False, None, "recognition_insufficient"
    if saw_paid_or_done:
        return False, None, "completed"
    return False, None, "recognition_insufficient"


def _daily_pending(frame: LiveFrame, child: str) -> bool:
    """Require both a known task label and unfinished progress on the same card."""
    return _daily_pending_detail(frame, child)[0]


def _build_daily_summary(
    tab_results: Mapping[str, str],
    child_results: Mapping[str, str],
    claimed_count: int,
) -> tuple[dict[str, int], str]:
    completed = sum(1 for v in child_results.values() if v == "completed")
    rec_insuff = sum(1 for v in child_results.values() if v == "recognition_insufficient")
    rec_insuff += sum(1 for v in tab_results.values() if v == "claim_button_unrecognized")
    unauth = sum(1 for v in child_results.values() if v == "unauthorized")
    already = sum(1 for v in child_results.values() if v == "already_attempted")
    changed = sum(1 for v in child_results.values() if v == "progress_changed")
    tab_err = sum(1 for v in tab_results.values() if v in ("tab_missing", "tab_switch_failed", "tab_not_verified", "error"))
    breakdown = {
        "claimed_tabs": int(claimed_count),
        "completed": completed,
        "recognition_insufficient": rec_insuff,
        "unauthorized": unauth,
        "already_attempted": already,
        "progress_changed": changed,
        "tab_errors": tab_err,
    }
    parts = [f"成功领取 {claimed_count} 个页签"]
    if completed:
        parts.append(f"{completed} 项已完成")
    if rec_insuff:
        parts.append(f"{rec_insuff} 项识别不足")
    if unauth:
        parts.append(f"{unauth} 项未授权")
    if already:
        parts.append(f"{already} 项本轮已尝试")
    if changed:
        parts.append(f"{changed} 项进度变化")
    if tab_err:
        parts.append(f"{tab_err} 个页签异常")
    return breakdown, "，".join(parts)


def _daily_child_item(parent: QueueItem, key: str) -> QueueItem:
    params = {"dig_normal": {"rapid": False, "max_diamonds": 0},
              "sim_main": {"branches": ["main"], "main_limit": 1}}
    return QueueItem(f"{parent.item_id}:{key}", DAILY_CHILD_TASKS[key], params.get(key, {}))


def _run_live_daily(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    selected = tuple(item.params.get("allow_children", ()) or ())
    child_results: dict[str, str] = {
        k: ("pending" if k in selected else "unauthorized")
        for k in DAILY_CHILD_TASKS
    }
    if selected and ("daily.allow_children" not in live.allowed_capabilities or
                     any(k not in DAILY_CHILD_TASKS or DAILY_CHILD_TASKS[k] not in live.allowed_tasks for k in selected)):
        breakdown, summary_text = _build_daily_summary({}, child_results, 0)
        return _outcome(item, TaskStatus.BLOCKED, "daily_child_not_authorized", t0=t0, writes=0, last_frame_id=None,
                        details={"children": child_results, "summary_breakdown": breakdown, "summary_text": summary_text})
    ok_home, lf, _ = live.ensure_home(item_id=item.item_id, task="daily", max_steps=6)
    if not ok_home:
        breakdown, summary_text = _build_daily_summary({}, child_results, 0)
        return _outcome(item, TaskStatus.RECOGNITION, "daily_home_missing", t0=t0, writes=live.total_writes - w0,
                        last_frame_id=lf.frame_id, cleanup_ok=False,
                        details={"children": child_results, "summary_breakdown": breakdown, "summary_text": summary_text})

    opened, why = live.tap(lf, *HOME_TASKS_XY, detail="daily_open_tasks", permission_key=perm, item_id=item.item_id, task="daily")
    if not opened:
        breakdown, summary_text = _build_daily_summary({}, child_results, 0)
        return _outcome(item, TaskStatus.BLOCKED, why, t0=t0, writes=live.total_writes-w0, last_frame_id=lf.frame_id,
                        details={"children": child_results, "summary_breakdown": breakdown, "summary_text": summary_text})
    live.sleep_cancellable(1.2)

    tabs = [("daily", "每日"), ("weekly", "每周"), ("achievement", "成就")]
    tab_results: dict[str, str] = {}
    claimed_count = 0
    any_error = False
    for key, label in tabs:
        if live.cancel_token.is_cancelled:
            breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
            return _outcome(item, TaskStatus.STOPPED, "cancelled", t0=t0, writes=live.total_writes - w0,
                            last_frame_id=lf.frame_id,
                            details={"tabs": tab_results, "children": child_results, "summary_breakdown": breakdown, "summary_text": summary_text})
        lf_t = _read_until(live, item, lambda f: f.find_text(label, roi=DAILY_ROI_TABS),
                           attempts=16 if key == "daily" else 4)
        tab_b = lf_t.find_text(label, roi=DAILY_ROI_TABS)
        if not tab_b:
            tab_results[key] = "tab_missing"
            any_error = True
            break
        if not _daily_tab_active(lf_t, label):
            ok_tab, _ = live.tap(lf_t, *tab_b.box.center(), detail=f"daily_tab_{key}", permission_key=perm, item_id=item.item_id, task="daily")
            if not ok_tab:
                tab_results[key] = "tab_switch_failed"
                any_error = True
                break
            live.sleep_cancellable(0.8)
            lf_t = _read_until(live, item, lambda f: _daily_tab_active(f, label))
        if not _daily_tab_active(lf_t, label):
            tab_results[key] = "tab_not_verified"
            any_error = True
            break
        if key == "daily":
            for child in selected:
                child_item = _daily_child_item(item, child)
                if child_item.task in live.daily_attempted:
                    child_results[child] = "already_attempted"
                    continue
                ok1, prog1, why1 = _daily_pending_detail(lf_t, child)
                if not ok1:
                    child_results[child] = why1
                    continue
                check = live.capture_and_read(task_hint="daily", item_id=item.item_id, fast=False)
                if check.frame_id <= lf_t.frame_id or check.read_error or check.is_blank:
                    child_results[child] = "recognition_insufficient"
                    lf_t = check
                    continue
                ok2, prog2, why2 = _daily_pending_detail(check, child)
                if not ok2:
                    child_results[child] = "progress_changed" if why2 == "completed" else why2
                    lf_t = check
                    continue
                if prog1 != prog2:
                    child_results[child] = "progress_changed"
                    lf_t = check
                    continue
                lf_t = check
                live.daily_attempted.add(child_item.task)
                home, current, _ = live.ensure_home(item_id=item.item_id, task="daily")
                if not home:
                    breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
                    return _outcome(item, TaskStatus.RECOVERY, "daily_child_navigation", t0=t0, writes=live.total_writes-w0,
                                    last_frame_id=current.frame_id, cleanup_ok=False,
                                    details={"tabs": tab_results, "children": child_results, "summary_breakdown": breakdown, "summary_text": summary_text})
                result = LIVE_TASK_HANDLERS[child_item.task](live, child_item)
                child_results[child] = result.reason
                if (result.status not in (TaskStatus.SUCCESS, TaskStatus.SKIPPED) or not result.cleanup_ok
                        or result.pending_operation_id or result.details.get("halt_queue")):
                    breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
                    return _outcome(item, result.status, f"child_failed:{child}:{result.reason}", t0=t0,
                                    writes=live.total_writes-w0, last_frame_id=result.last_frame_id,
                                    pending_op=result.pending_operation_id, cleanup_ok=False,
                                    details={"tabs": tab_results, "children": child_results, "halt_queue": True,
                                             "summary_breakdown": breakdown, "summary_text": summary_text})
                # Reopen tasks and verify the daily tab is actually active before another child or claim.
                home, current, _ = live.ensure_home(item_id=item.item_id, task="daily")
                if not home or not live.tap(current, *HOME_TASKS_XY, detail="daily_reopen_tasks", permission_key=perm,
                                            item_id=item.item_id, task="daily")[0]:
                    breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
                    return _outcome(item, TaskStatus.RECOVERY, "daily_reopen_failed", t0=t0,
                                    writes=live.total_writes-w0, last_frame_id=current.frame_id, cleanup_ok=False,
                                    details={"tabs": tab_results, "children": child_results, "summary_breakdown": breakdown, "summary_text": summary_text})
                lf_t = _read_until(live, item, lambda f: _daily_tab_active(f, "每日"))
                if not _daily_tab_active(lf_t, "每日"):
                    breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
                    return _outcome(item, TaskStatus.RECOGNITION, "daily_tab_lost", t0=t0,
                                    writes=live.total_writes-w0, last_frame_id=lf_t.frame_id, cleanup_ok=False,
                                    details={"tabs": tab_results, "children": child_results, "summary_breakdown": breakdown, "summary_text": summary_text})
        claim_b = _daily_claim_button(lf_t)
        if claim_b is not None and _daily_tab_active(lf_t, label) and _daily_enabled(lf_t, claim_b):
            op_id = live.scoped_op_id("daily", f"tab_{key}")
            try:
                st = live.begin_op(op_id, "daily", key, item_id=item.item_id, expected_cost=0, pre_evidence=f"tab={key}_active")
            except PendingOperationError as exc:
                breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
                return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0,
                                last_frame_id=lf_t.frame_id, pending_op=op_id, cleanup_ok=False,
                                details={"tabs": tab_results, "children": child_results, "summary_breakdown": breakdown, "summary_text": summary_text})
            if st == "ALREADY_CONFIRMED":
                tab_results[key] = "already_confirmed"
                continue
            if st != "CREATED":
                tab_results[key] = f"ledger_{st.lower()}"
                continue
            pre_fid = lf_t.frame_id
            dlv, rsn = _tap_delivery(live, lf_t, *claim_b.box.center(), detail=f"daily_claim_{key}", permission_key=perm, item_id=item.item_id, task="daily")
            if dlv == DELIVERY_SENT_OK:
                live.sleep_cancellable(1.1)
                saw_reward = False
                btn_cleared = False
                lf_post = lf_t
                for _v in range(10):
                    cand = live.capture_and_read(task_hint="daily", item_id=item.item_id, fast=False)
                    if _is_unusable_post_frame(cand, min_frame_id=pre_fid):
                        lf_post = cand
                        live.sleep_cancellable(0.55)
                        continue
                    lf_post = cand
                    post_claim = _daily_claim_button(lf_post)
                    saw_reward = _has_explicit_reward_popup(lf_post) or (
                        lf_post.has_any("获得", "奖励") and lf_post.find_text("OK", "确定", "确认", roi=Region(360, 420, 560, 290)) is not None)
                    btn_cleared = _daily_tab_active(lf_post, label) and (
                        (post_claim is not None and not _daily_enabled(lf_post, post_claim))
                        or lf_post.has_any(*_DAILY_COMPLETE_WORDS))
                    if saw_reward or btn_cleared:
                        break
                    live.sleep_cancellable(0.55)
                if saw_reward:
                    _dismiss_reward_popups(live, item, task="daily", max_steps=3)
                if saw_reward or btn_cleared:
                    tab_results[key] = "claimed"
                    claimed_count += 1
                    live.confirm_op(op_id, actual_cost=0, post_evidence=f"tab={key}_claimed")
                else:
                    live.unknown_op(op_id, reason=f"daily_claim_unverified:{key}")
                    breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
                    return _outcome(item, TaskStatus.UNKNOWN, f"daily_claim_unverified:{key}", t0=t0,
                                    writes=live.total_writes - w0, last_frame_id=lf_post.frame_id, pending_op=op_id,
                                    cleanup_ok=False,
                                    details={"tabs": tab_results, "children": child_results, "halt_queue": True,
                                             "summary_breakdown": breakdown, "summary_text": summary_text})
            elif dlv == DELIVERY_SENT_UNKNOWN:
                live.unknown_op(op_id, reason=f"daily_tap_delivery_unknown:{key}")
                breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
                return _outcome(item, TaskStatus.UNKNOWN, f"daily_tap_delivery_unknown:{key}", t0=t0,
                                writes=live.total_writes - w0, last_frame_id=lf_t.frame_id, pending_op=op_id,
                                cleanup_ok=False,
                                details={"tabs": tab_results, "children": child_results, "halt_queue": True,
                                         "summary_breakdown": breakdown, "summary_text": summary_text})
            else:
                live.reject_op(op_id, reason=f"tap_failed:{rsn}")
                tab_results[key] = "error"
                any_error = True
        elif claim_b is None:
            if lf_t.has_any(*_DAILY_COMPLETE_WORDS):
                tab_results[key] = "nothing_to_claim"
            else:
                tab_results[key] = "claim_button_unrecognized"
                any_error = True
        else:
            tab_results[key] = "nothing_to_claim"

    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="daily")
    if any_error:
        status = TaskStatus.RECOGNITION
        reason = "daily_tab_error"
    elif not ok_home:
        status = TaskStatus.RECOVERY
        reason = "daily_cleanup_incomplete"
    elif claimed_count > 0:
        status = TaskStatus.SUCCESS
        reason = "daily_tabs_verified"
    else:
        status = TaskStatus.SKIPPED
        reason = "daily_nothing_to_claim"
    breakdown, summary_text = _build_daily_summary(tab_results, child_results, claimed_count)
    return _outcome(item, status, reason,
                    t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=(claimed_count > 0), cleanup_ok=ok_home,
                    details={"tabs": tab_results, "claimed_tabs": claimed_count, "children": child_results,
                             "summary_breakdown": breakdown, "summary_text": summary_text})


def _load_date_avatar_templates(live: LiveRuntimeSession) -> list[tuple[str, np.ndarray]]:
    if live._date_avatar_tpls is not None:
        return live._date_avatar_tpls
    tpls: list[tuple[str, np.ndarray]] = []
    av_dir = live.resource_dir / "date_avatars"
    if av_dir.is_dir():
        for p in sorted(av_dir.glob("*.png")):
            try:
                raw = np.fromfile(str(p), dtype=np.uint8)
                img = cv2.imdecode(raw, cv2.IMREAD_COLOR)
                if img is not None and img.size > 0:
                    tpls.append((p.stem, img))
            except Exception:
                continue
    live._date_avatar_tpls = tpls
    return tpls


def _find_date_avatars_on_map(
    live: LiveRuntimeSession,
    lf: LiveFrame,
    *,
    roi: Region = Region(120, 170, 1080, 440),
    threshold: float = 0.68,
) -> list[tuple[float, str, int, int]]:
    """Match resource/date_avatars/*.png inside ROI and return deduplicated hits sorted by score."""
    if lf.image_bgr is None or lf.image_bgr.size == 0:
        return []
    h, w = lf.image_bgr.shape[:2]
    x0 = max(0, min(w - 1, roi.x))
    y0 = max(0, min(h - 1, roi.y))
    x1 = max(x0 + 1, min(w, roi.x + roi.w))
    y1 = max(y0 + 1, min(h, roi.y + roi.h))
    crop = lf.image_bgr[y0:y1, x0:x1]
    raw_hits: list[tuple[float, str, int, int]] = []
    for name, tpl in _load_date_avatar_templates(live):
        th, tw = tpl.shape[:2]
        if th > crop.shape[0] or tw > crop.shape[1]:
            continue
        res = cv2.matchTemplate(crop, tpl, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if max_val >= threshold:
            cx = x0 + int(max_loc[0]) + tw // 2
            cy = y0 + int(max_loc[1]) + th // 2
            raw_hits.append((float(max_val), name, cx, cy))
    raw_hits.sort(key=lambda t: t[0], reverse=True)
    deduped: list[tuple[float, str, int, int]] = []
    for hit in raw_hits:
        if all((hit[2] - d[2]) ** 2 + (hit[3] - d[3]) ** 2 > 38 * 38 for d in deduped):
            deduped.append(hit)
    return deduped


def _stabilize_date_campus(live: LiveRuntimeSession, *, item_id: str, max_checks: int = 8) -> tuple[LiveFrame, int]:
    """Wait after date settlement so delayed affinity LEVEL UP popup is caught & dismissed cleanly."""
    delayed_popups_caught = 0
    stable_streak = 0
    last_lf = live.capture_and_read(task_hint="date", item_id=item_id, fast=False)
    for _ in range(max_checks):
        if live.cancel_token.is_cancelled:
            break
        # Check overlays BEFORE campus map: DATE AREA / 今日剩余次数 remain OCR-visible behind dimmed overlays!
        if last_lf.has_any("约会圆满成功", "DATE SUCCESSFUL", "亲密度"):
            live.tap(last_lf, 846, 257, detail="date_settle_dismiss", permission_key=NAV_PERM, item_id=item_id, task="date")
            stable_streak = 0
            live.sleep_cancellable(1.4)
            last_lf = live.capture_and_read(task_hint="date", item_id=item_id, fast=False)
            continue
        if last_lf.has_any("LEVEL UP", "等级提升", "亲密等级", "提升至") or (
            last_lf.has_any("好感度") and last_lf.has_any("HP", "ATK", "DEF", "(+1)")
        ):
            delayed_popups_caught += 1
            live.emit("decision", {"item_id": item_id, "task": "date", "frame_id": last_lf.frame_id,
                                   "intent": "dismiss_delayed_affinity_popup", "reason": "delayed_popup_caught"})
            live.tap(last_lf, 638, 242, detail="date_levelup_dismiss", permission_key=NAV_PERM, item_id=item_id, task="date")
            stable_streak = 0
            live.sleep_cancellable(1.2)
            last_lf = live.capture_and_read(task_hint="date", item_id=item_id, fast=False)
            continue
        if last_lf.has_any("获得", "奖励"):
            live.dismiss_safe_popups(last_lf, item_id=item_id, task="date")
            stable_streak = 0
            live.sleep_cancellable(1.0)
            last_lf = live.capture_and_read(task_hint="date", item_id=item_id, fast=False)
            continue
        if last_lf.has_any("DATE AREA", "DRTE", "今日剩余次数") or REMAINING_NUM_RE.search(last_lf.joined_text):
            stable_streak += 1
            if stable_streak >= 2:
                return last_lf, delayed_popups_caught
        live.sleep_cancellable(0.9)
        last_lf = live.capture_and_read(task_hint="date", item_id=item_id, fast=False)
    return last_lf, delayed_popups_caught


def _date_target_stems(resource_dir: Path, characters: list[str]) -> set[str]:
    if not characters:
        return set()
    folder = resource_dir / "date_avatars"
    try:
        catalog = json.loads((folder / "catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {Path(fn).stem for entry in catalog
            if set(characters).intersection({entry.get("name"), *(entry.get("aliases") or ())})
            for fn in entry.get("templates", ()) if (folder / fn).is_file()}


def _date_name(text: str) -> str:
    # Do NOT collapse distinct kanji like 壬 (Jin) vs 王 (Ou); only normalize separator/variant of 濑
    return re.sub(r"[\s·•・.．]", "", text).replace("瀬", "濑")


def _date_names(resource_dir: Path, chars: list[str]) -> set[str]:
    names = {_date_name(c) for c in chars if c.strip()}
    try:
        entries = json.loads((resource_dir / "date_avatars/catalog.json").read_text("utf8"))
    except (ValueError, OSError):
        return names
    for entry in entries:
        canon = entry["name"]
        aliases = {canon, *entry.get("aliases", [])}
        # Strict match on exact character name or non-ambiguous full alias
        if canon in chars or any(c == a for c in chars for a in aliases if len(a) >= len(canon)):
            names.update(_date_name(a) for a in aliases if len(a) >= len(canon))
    return names


def _date_rooms(frame: LiveFrame) -> list[tuple[int, int]]:
    """Detect the paired cyan/blue edges of campus bubbles, including multi-person rooms."""
    if not frame.has_any("区域详情") or frame.image_bgr is None:
        return []
    img = frame.image_bgr
    top = cv2.inRange(img, (242, 185, 25), (255, 220, 95))
    bottom = cv2.inRange(img, (242, 110, 50), (255, 155, 125))
    aligned = cv2.dilate(bottom, np.ones((7, 3), np.uint8))[66:]
    pairs = cv2.bitwise_and(top[:-66], aligned)
    edges = cv2.dilate(pairs, np.ones((5, 9), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return sorted((x + w // 2, y + 36) for x, y, w, h in map(cv2.boundingRect, contours)
                  if 120 < x < 1140 and 180 < y < 565 and h <= 14
                  and min(abs(w - n) for n in (54, 107, 161, 214)) <= 9)


def _date_card_button(frame: LiveFrame, names: set[str]) -> TextMatch | None:
    if not frame.has_any("请选择想要约会的角色", "DATE PLAN", "DATEPLAN"):
        return None
    for label in frame.texts:
        if _date_name(label.text) not in names or not _box_in_roi(label.box, Region(120, 172, 1040, 48)):
            continue
        choices = [btn for btn in frame.texts if btn.text.strip() == "约会"
                   and 615 <= btn.box.center()[1] <= 685
                   and abs(btn.box.center()[0] - label.box.center()[0]) < 125]
        if len(choices) == 1:
            return choices[0]
    return None


def _date_confirm_matches(frame: LiveFrame, names: set[str]) -> bool:
    return frame.has_any("是否与所选学员进行约会") and any(
        _box_in_roi(t.box, Region(425, 272, 480, 45)) and _date_name(t.text) in names
        for t in frame.texts
    )


def _run_live_date(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    params = item.params_dict()
    times = int(params.get("times", 1))
    pref_chars = [str(c).strip() for c in (params.get("characters") or ()) if str(c).strip()]
    allow_fallback = bool(params.get("allow_fallback", False))
    pref_stems = _date_target_stems(live.resource_dir, pref_chars)
    strict_names = _date_names(live.resource_dir, pref_chars)
    scan_names = bool(strict_names and any(not _date_target_stems(live.resource_dir, [c]) for c in pref_chars))
    ok_home, lf, _ = live.ensure_home(item_id=item.item_id, task="date", max_steps=6)
    if not ok_home:
        return _outcome(item, TaskStatus.RECOGNITION, "date_home_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)

    # Open 学园场景: 学员 (bottom tab) -> 学园场景 button (909, 412)
    stu_btn = lf.find_text("学员", roi=Region(780, 625, 220, 95))
    sxy = stu_btn.box.center() if stu_btn else HOME_STUDENTS_XY
    live.tap(lf, sxy[0], sxy[1], detail="date_open_students", permission_key=perm, item_id=item.item_id, task="date")
    live.sleep_cancellable(1.2)
    lf_s = live.capture_and_read(task_hint="date", item_id=item.item_id)
    d_btn = lf_s.find_text("学园场景", "约会", "DATE", roi=Region(760, 320, 290, 180))
    dxy = d_btn.box.center() if d_btn else (909, 412)
    live.tap(lf_s, dxy[0], dxy[1], detail="date_enter_campus", permission_key=perm, item_id=item.item_id, task="date")
    live.sleep_cancellable(1.6)

    dates_done = 0
    delayed_popups_total = 0
    last_rem: int | None = None
    campus_cursor = 0
    list_scrolled = False
    target_absent_after_scan = False
    tried_xy: set[tuple[int, int]] = set()
    last_lf = lf_s
    max_iters = max(times + 8, 10) + (64 if scan_names else 0) + (10 if allow_fallback else 0)
    for idx in range(max_iters):
        if dates_done >= times:
            break
        if live.cancel_token.is_cancelled:
            return _outcome(item, TaskStatus.STOPPED, "cancelled", t0=t0, writes=live.total_writes - w0, last_frame_id=last_lf.frame_id)
        lf_c, caught = _stabilize_date_campus(live, item_id=item.item_id, max_checks=4 if idx == 0 else 8)
        delayed_popups_total += caught
        last_lf = lf_c
        counter = "".join(t.text for t in lf_c.texts if _box_in_roi(t.box, Region(520, 95, 275, 54)))
        m = re.search(r"(?<!\d)([0-5])\s*/\s*5(?!\d)", counter)
        rem = int(m.group(1)) if m else None
        if rem is not None:
            last_rem = rem
        if rem == 0:
            break
        if rem is None:
            break

        # Pick campus/character: NEVER tap bottom-right 约会 preset badge (1162, 543) — click a campus row on the LEFT!
        if lf_c.has_any("CHARACTER SLOT", "预约中", "设置了约定"):
            live.tap(lf_c, BACK_BTN_XY[0], BACK_BTN_XY[1], detail="date_exit_preset_edit", permission_key=NAV_PERM, item_id=item.item_id, task="date")
            live.sleep_cancellable(1.0)
            lf_c = live.capture_and_read(task_hint="date", item_id=item.item_id, fast=False)
            last_lf = lf_c

        on_map = lf_c.has_any("区域详情")
        if not on_map and lf_c.has_any("DATE AREA", "DRTE", "学园场景") and not lf_c.has_any("是否与所选学员进行约会", "跳过剧情"):
            # Scan all 8 campuses: 0..3 top, 4..7 after scrolling down left campus list
            if campus_cursor >= 8 and strict_names:
                if not allow_fallback:
                    target_absent_after_scan = True
                    break
                live.emit("decision", {"item_id": item.item_id, "task": "date", "intent": "date_fallback_after_scan"})
                strict_names.clear()
                pref_stems.clear()
                scan_names = False
            c_idx = campus_cursor % 8
            if c_idx >= 4 and not list_scrolled:
                live.swipe(380, 540, 380, 180, duration_ms=450, lf=lf_c)
                live.sleep_cancellable(1.1)
                lf_c = live.capture_and_read(task_hint="date", item_id=item.item_id, fast=False)
                last_lf = lf_c
                list_scrolled = True
            elif c_idx == 0 and list_scrolled:
                live.swipe(380, 180, 380, 540, duration_ms=450, lf=lf_c)
                live.sleep_cancellable(1.1)
                lf_c = live.capture_and_read(task_hint="date", item_id=item.item_id, fast=False)
                last_lf = lf_c
                list_scrolled = False
            campus_y = (200, 305, 415, 530, 195, 315, 435, 550)[c_idx]
            campus_cursor += 1
            tried_xy.clear()
            live.tap(lf_c, 380, campus_y, detail=f"date_pick_campus_{c_idx}_{campus_y}", permission_key=perm, item_id=item.item_id, task="date")
            live.sleep_cancellable(1.2)
            lf_c = _read_until(
                live,
                item,
                lambda f: f.has_any("区域详情") or f.has_any("是否与所选学员进行约会", "跳过剧情"),
                attempts=4,
            )
            last_lf = lf_c

        if not lf_c.has_any("是否与所选学员进行约会", "跳过剧情"):
            # Detect exact avatar bubbles using resource/date_avatars/*.png template matching!
            if not lf_c.has_any("区域详情"):
                break
            hits = [] if scan_names and not pref_stems else _find_date_avatars_on_map(
                live, lf_c, roi=Region(120, 170, 1080, 440), threshold=0.62)
            # Prioritize preferred character stems if configured
            if pref_stems:
                pref_hits = [h for h in hits if h[1] in pref_stems]
                if pref_hits:
                    hits = pref_hits
                else:
                    hits = []
            if scan_names:
                hits = [h for h in hits if h[1] in pref_stems]
                hits.extend((0.0, "name_check", x, y) for x, y in _date_rooms(lf_c))
            fresh_hits = [h for h in hits if all((h[2] - tx) ** 2 + (h[3] - ty) ** 2 > 42 * 42 for tx, ty in tried_xy)]
            if fresh_hits:
                score, av_name, ax, ay = fresh_hits[0]
                tried_xy.add((ax, ay))
                live.emit("decision", {"item_id": item.item_id, "task": "date", "frame_id": lf_c.frame_id,
                                       "intent": "date_tap_avatar", "avatar": av_name, "score": round(score, 3), "x": ax, "y": ay})
                live.tap(lf_c, ax, ay, detail=f"date_avatar_{av_name}", permission_key=perm, item_id=item.item_id, task="date")
            elif not hits and lf_c.has_any("区域详情"):
                # No avatars left on this campus — return to campus list (game resets scroll to top!)
                live.tap(lf_c, BACK_BTN_XY[0], BACK_BTN_XY[1], detail="date_back_to_campus_list", permission_key=NAV_PERM, item_id=item.item_id, task="date")
                list_scrolled = False
                live.sleep_cancellable(1.0)
                continue
            elif hits:
                # All matched hits on this campus were already tried — return to campus list (game resets scroll to top!)
                live.tap(lf_c, BACK_BTN_XY[0], BACK_BTN_XY[1], detail="date_campus_exhausted", permission_key=NAV_PERM, item_id=item.item_id, task="date")
                list_scrolled = False
                live.sleep_cancellable(1.0)
                continue
            else:
                continue
            live.sleep_cancellable(1.1)
            lf_c = _read_until(
                live,
                item,
                lambda f: f.has_any("是否与所选学员进行约会", "跳过剧情", "请选择想要约会的角色", "DATE PLAN", "DATEPLAN"),
                attempts=4,
            )
            last_lf = lf_c

        if strict_names and lf_c.has_any("请选择想要约会的角色", "DATE PLAN", "DATEPLAN"):
            choice = _date_card_button(lf_c, strict_names)
            if choice is None:
                live.tap(lf_c, 1253, 27, detail="date_close_unmatched_cards", permission_key=NAV_PERM, item_id=item.item_id, task="date")
                live.sleep_cancellable(0.7)
                continue
            live.tap(lf_c, *choice.box.center(), detail="date_named_card", permission_key=perm, item_id=item.item_id, task="date")
            live.sleep_cancellable(1.0)
            lf_c = _read_until(live, item, lambda f: f.has_any("是否与所选学员进行约会", "跳过剧情"), attempts=4)
            if not lf_c.has_any("是否与所选学员进行约会"):
                break

        # After clicking an avatar bubble, a bottom character selector bar or room preview may appear
        if not lf_c.has_any("是否与所选学员进行约会", "跳过剧情"):
            if strict_names:
                break
            bar_hits = _find_date_avatars_on_map(live, lf_c, roi=Region(180, 520, 920, 195), threshold=0.65)
            if bar_hits:
                _, av_name, bx, by = bar_hits[0]
                live.tap(lf_c, bx, by, detail=f"date_char_bar_{av_name}", permission_key=perm, item_id=item.item_id, task="date")
            else:
                # Check if an explicit confirm/date button appeared at bottom
                dt_btn = lf_c.find_text("约会", "进行约会", "开始约会", "确定", roi=Region(220, 520, 860, 190))
                if dt_btn is not None:
                    live.tap(lf_c, *dt_btn.box.center(), detail="date_pick_action_btn", permission_key=perm, item_id=item.item_id, task="date")
                else:
                    live.tap(lf_c, 640, 648, detail="date_pick_char_bar", permission_key=perm, item_id=item.item_id, task="date")
            live.sleep_cancellable(1.1)
            lf_c = live.capture_and_read(task_hint="date", item_id=item.item_id, fast=False)
            last_lf = lf_c

        if not lf_c.has_any("是否与所选学员进行约会", "跳过剧情"):
            # Maybe opened a non-date room — try next avatar on this campus
            continue

        if strict_names and not _date_confirm_matches(lf_c, strict_names):
            cancel = lf_c.find_text("取消", roi=Region(380, 485, 235, 115))
            if cancel is None:
                break
            live.tap(lf_c, *cancel.box.center(), detail="date_cancel_unmatched", permission_key=NAV_PERM, item_id=item.item_id, task="date")
            live.sleep_cancellable(0.7)
            continue

        # Zero-diamond guard before confirming date!
        if any(k in lf_c.joined_text for k in PAID_CONFIRM_KEYWORDS):
            live.emit("guard", {"item_id": item.item_id, "task": "date", "reason": "date_paid_confirm_blocked"})
            break

        # Turn 跳过剧情 toggle ON before tapping 确定!
        off_toggle = lf_c.find_text("OFF", roi=Region(660, 455, 160, 65))
        if off_toggle is not None:
            live.tap(lf_c, 737, 487, detail="date_toggle_skip_on", permission_key=perm, item_id=item.item_id, task="date")
            live.sleep_cancellable(0.6)
            lf_c = live.capture_and_read(task_hint="date", item_id=item.item_id, fast=False)
            last_lf = lf_c

        # Confirm dialog shows 确定 at (757, 545).
        conf_b = lf_c.find_text("确定", "确认", roi=Region(640, 480, 320, 120))
        if conf_b is None or any(k in lf_c.joined_text for k in PAID_CONFIRM_KEYWORDS):
            break
        if strict_names and not _date_confirm_matches(lf_c, strict_names):
            break
        cxy = conf_b.box.center()
        op_id = live.scoped_op_id("date", f"d_{dates_done}_{rem}")
        try:
            state = live.begin_op(op_id, "date", f"slot_{dates_done}", item_id=item.item_id, expected_cost=1, pre_evidence=f"rem={rem}")
        except PendingOperationError as exc:
            return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0,
                            last_frame_id=lf_c.frame_id, pending_op=op_id, cleanup_ok=False, details={"dates_done": dates_done})
        if state != "CREATED":
            break
        st_deliv, rsn = _tap_delivery(live, lf_c, cxy[0], cxy[1], detail="date_confirm", permission_key=perm, item_id=item.item_id, task="date")
        if st_deliv == DELIVERY_SENT_UNKNOWN:
            live.unknown_op(op_id, reason="date_confirm_delivery_unknown")
            return _outcome(item, TaskStatus.UNKNOWN, "date_confirm_delivery_unknown", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=lf_c.frame_id, pending_op=op_id,
                            cleanup_ok=False, details={"dates_done": dates_done})
        if st_deliv != DELIVERY_SENT_OK:
            live.reject_op(op_id, reason=rsn)
            break
        if live.cancel_token.is_cancelled:
            live.unknown_op(op_id, reason="cancelled_during_date")
            return _outcome(item, TaskStatus.UNKNOWN, "cancelled_during_date", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=lf_c.frame_id, pending_op=op_id,
                            cleanup_ok=False, details={"dates_done": dates_done})

        # Advance story / handle choices until settlement returns (handle delayed LEVEL UP popup!)
        settled = False
        for _ in range(30):
            if live.cancel_token.is_cancelled:
                live.unknown_op(op_id, reason="cancelled_during_date")
                return _outcome(item, TaskStatus.UNKNOWN, "cancelled_during_date", t0=t0, writes=live.total_writes - w0, last_frame_id=last_lf.frame_id, pending_op=op_id)
            live.sleep_cancellable(1.0)
            lf_st = live.capture_and_read(task_hint="date", item_id=item.item_id)
            last_lf = lf_st
            # Never tap during loading screens
            if (
                lf_st.is_blank
                or lf_st.classification.page == "blocker:loading"
                or lf_st.has_any("LOADING", "LO>DING", "O>DING")
            ):
                continue
            # Abort cleanly if unexpectedly returned to title or home
            if (
                lf_st.classification.page in ("blocker:login_or_title", "home")
                or lf_st.has_any("TOUCH TO START", "世界01")
            ):
                break
            # Check overlays BEFORE campus map (DATE AREA stays OCR-visible behind dimmed overlays!)
            if lf_st.has_any("约会圆满成功", "DATE SUCCESSFUL", "亲密度"):
                live.tap(lf_st, 846, 257, detail="date_settle_ok", permission_key=NAV_PERM, item_id=item.item_id, task="date")
                settled = True
                break
            if lf_st.has_any("LEVEL UP", "等级提升", "亲密等级") or (
                lf_st.has_any("好感度") and lf_st.has_any("HP", "ATK", "DEF", "(+1)")
            ):
                delayed_popups_total += 1
                live.tap(lf_st, 638, 242, detail="date_levelup_dismiss", permission_key=NAV_PERM, item_id=item.item_id, task="date")
                settled = True
                live.sleep_cancellable(1.2)
                continue
            m2 = REMAINING_NUM_RE.search(lf_st.joined_text)
            if m2 and rem is not None and int(m2.group(1)) == rem - 1 and lf_st.has_any("DATE AREA", "DRTE", "学园场景", "区域详情"):
                settled = True
                break
            # Never tap ALL SKIP (757, 43) — it cancels the date!
            # Handle pink dialogue choice pills if unread story plays
            if is_pink_or_active_button(lf_st.image_bgr, Box(520, 295, 650, 50), min_sat=90.0, min_val=160.0):
                live.tap(lf_st, 700, 320, detail="date_story_choice_1", permission_key=perm, item_id=item.item_id, task="date")
                continue
            sk = lf_st.find_text("跳过", "SKIP", roi=Region(900, 10, 360, 100))
            if sk is not None and "ALL" not in sk.text.upper():
                live.tap(lf_st, *sk.box.center(), detail="date_story_skip", permission_key=perm, item_id=item.item_id, task="date")
                continue
            live.tap(lf_st, 700, 560, detail="date_story_advance", permission_key=perm, item_id=item.item_id, task="date")
        if settled:
            dates_done += 1
            live.confirm_op(op_id, actual_cost=1, post_evidence="date_settled")
            tried_xy.clear()
        else:
            live.unknown_op(op_id, reason="date_settlement_missing")
            return _outcome(item, TaskStatus.UNKNOWN, "date_settlement_missing", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=last_lf.frame_id, pending_op=op_id,
                            cleanup_ok=False, details={"dates_done": dates_done})

    # Wait one final stabilize pass if we completed at least one date so delayed LEVEL UP popup is caught
    if dates_done > 0:
        lf_post, caught_end = _stabilize_date_campus(live, item_id=item.item_id, max_checks=6)
        delayed_popups_total += caught_end
        m_end = REMAINING_NUM_RE.search(lf_post.joined_text)
        if m_end:
            last_rem = int(m_end.group(1))

    # Close any lingering date confirm/selection overlay before returning Home.
    if last_lf.has_any("是否与所选学员进行约会", "取消") and last_lf.find_text("取消", roi=Region(380, 485, 235, 115)) is not None:
        cancel_b = last_lf.find_text("取消", roi=Region(380, 485, 235, 115))
        live.tap(last_lf, *cancel_b.box.center(), detail="date_cleanup_cancel", permission_key=NAV_PERM, item_id=item.item_id, task="date")
        live.sleep_cancellable(0.7)
    elif last_lf.has_any("请选择想要约会的角色", "DATE PLAN", "DATEPLAN"):
        live.tap(last_lf, 1253, 27, detail="date_cleanup_close_cards", permission_key=NAV_PERM, item_id=item.item_id, task="date")
        live.sleep_cancellable(0.7)

    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="date")
    if dates_done > 0:
        status = TaskStatus.SUCCESS if ok_home else TaskStatus.RECOVERY
        reason = "date_completed"
    elif last_rem == 0:
        status = TaskStatus.SKIPPED
        reason = "date_remaining_zero"
    elif target_absent_after_scan:
        status = TaskStatus.SKIPPED
        reason = "date_target_not_present"
    else:
        status = TaskStatus.RECOGNITION
        reason = "date_no_confirmation"
    return _outcome(item, status, reason,
                    t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id,
                    confirmed=(dates_done > 0), cleanup_ok=ok_home,
                    details={"beta": True, "dates_done": dates_done, "last_rem": last_rem,
                             "campuses_scanned": campus_cursor, "delayed_popups_caught": delayed_popups_total})


def _extract_maze_area(frame: LiveFrame) -> int | None:
    for tm in frame.texts:
        txt = tm.text.strip()
        if any(k in txt.upper() for k in ("AREA", "区域", "區域", "区", "區")):
            m = AREA_RE.search(txt)
            if m:
                val = int(m.group(1))
                if 1 <= val <= 200:
                    return val
    return None


def _extract_maze_hp_pct(frame: LiveFrame) -> int | None:
    joined = frame.joined_text
    m = re.search(r"(?:HP|hp|血量)[：:\s]*(\d{1,3})\s*%", joined)
    if m:
        val = int(m.group(1))
        if 0 <= val <= 100:
            return val
    return None


def _extract_maze_floor_candidates(frame: LiveFrame) -> list[dict[str, object]]:
    if not frame.has_any("路线", "路线选择", "SELECT"):
        return []
    out: list[dict[str, object]] = []
    for tm in frame.texts:
        txt = tm.text.strip()
        kind = ""
        if "休息" in txt:
            kind = "rest"
        elif "战斗" in txt or "强敌" in txt:
            kind = "battle"
        elif "宝箱" in txt:
            kind = "treasure"
        elif "事件" in txt:
            kind = "event"
        if not kind:
            continue
        cx, cy = tm.box.center()
        out.append(
            {
                "name": txt,
                "kind": kind,
                "in_select_col": True,
                "disabled": False,
                "broken_band": False,
                "xy": (cx, cy),
            }
        )
    return out


def _run_live_maze(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    """Base maze exploration with STRICT ZERO ore & ZERO diamond consumption (T15-B)."""
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    params = item.params_dict()
    if bool(params.get("auto_upgrade", False)):
        return _outcome(item, TaskStatus.BLOCKED, "maze_auto_upgrade_disabled", t0=t0, writes=0, last_frame_id=None)
    ex = params.get("exchange") or {}
    if any(v for v in ex.values()):
        return _outcome(item, TaskStatus.BLOCKED, "maze_exchange_disabled", t0=t0, writes=0, last_frame_id=None)
    raw_loop = int(params.get("loop", 1) or 1)
    if raw_loop == -1:
        return _outcome(item, TaskStatus.BLOCKED, "maze_infinite_loop_disabled", t0=t0, writes=0, last_frame_id=None)
    loop_count = max(1, min(10, raw_loop))
    target_area = int(params.get("area", 0) or 0)
    hp_threshold = max(0, min(100, int(params.get("hp_threshold", 30) if params.get("hp_threshold") is not None else 30)))
    base_round = max(1, int(params.get("round_index", 1) or 1))
    readonly_detect_only = bool(params.get("readonly_detect_only", False))

    ok_lv, lf = live.go_to_levels(item_id=item.item_id, task="maze", perm=perm)
    if not ok_lv:
        return _outcome(item, TaskStatus.RECOGNITION, "maze_levels_hub_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)

    maze_btn = lf.find_text("迷宫", "迷宮")
    if maze_btn is None:
        return _outcome(item, TaskStatus.RECOGNITION, "maze_entry_not_found", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)
    live.tap(lf, *maze_btn.box.center(), detail="maze_enter_hub", permission_key=perm, item_id=item.item_id, task="maze")
    live.sleep_cancellable(1.5)

    lf_m = live.capture_and_read(task_hint="maze", item_id=item.item_id, fast=False)
    for _w in range(4):
        if lf_m.has_any("迷宫探索", "START AREA", "探索准备", "开始探索", "继续探索", "探索开始区域"):
            break
        live.sleep_cancellable(0.9)
        lf_m = live.capture_and_read(task_hint="maze", item_id=item.item_id, fast=False)

    if readonly_detect_only:
        return _home_outcome(
            live,
            item,
            TaskStatus.SKIPPED,
            "maze_readonly_detect_only",
            t0=t0,
            w0=w0,
            details={"current_area": _extract_maze_area(lf_m), "ore_spent": 0, "diamonds_spent": 0, "readonly_detect_only": True},
        )

    floors_cleared = 0
    defeats = 0
    rounds_completed = 0
    shop_skipped = 0
    paused_saved = False
    outcome_kind = "unverified"
    area_key = str(params.get("area", "default") or "default").replace(":", "_")

    for r_idx in range(loop_count):
        if r_idx > 0:
            lf_m = live.capture_and_read(task_hint="maze", item_id=item.item_id, fast=False)
        if target_area > 0:
            selector = AreaSelector(target=target_area)
            for _step in range(10):
                cur_area = _extract_maze_area(lf_m)
                tf = TaskFrame(
                    frame_id=lf_m.frame_id,
                    page_tag="maze_lobby",
                    is_blank=bool(lf_m.is_blank),
                    extra={"current_area": cur_area, "monotonic_ms": int(time.monotonic() * 1000)},
                )
                mv = selector.observe(tf)
                if mv == "ready":
                    break
                if mv == "mismatch":
                    return _home_outcome(
                        live,
                        item,
                        TaskStatus.BLOCKED,
                        "maze_unexpected_area",
                        t0=t0,
                        w0=w0,
                        details={"target_area": target_area, "current_area": cur_area, "outcome_kind": "blocked_area",
                                 "ore_spent": 0, "diamonds_spent": 0},
                    )
                if mv in ("left", "right"):
                    arr_kw = ("<", "←", "左") if mv == "left" else (">", "→", "右")
                    arr_b = lf_m.find_text(*arr_kw)
                    if arr_b is not None:
                        live.tap(lf_m, *arr_b.box.center(), detail=f"maze_area_{mv}", permission_key=perm, item_id=item.item_id, task="maze")
                live.sleep_cancellable(0.4)
                lf_m = live.capture_and_read(task_hint="maze", item_id=item.item_id, fast=False)

        start_btn = lf_m.find_text("开始探索", "探索准备", "继续探索", "开始", "继续", "START", "RESUME", "出击", "出发", roi=Region(920, 520, 355, 190))
        if start_btn is not None:
            start_xy = start_btn.box.center()
        elif lf_m.has_any("迷宫探索", "START AREA", "探索开始区域") and _is_active_pink(
            lf_m.image_bgr, Box(1025, 560, 225, 65)
        ):
            start_xy = (1138, 595)
        else:
            if rounds_completed > 0:
                break
            ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="maze")
            return _outcome(item, TaskStatus.RECOGNITION, "maze_start_btn_missing", t0=t0, writes=live.total_writes - w0,
                            last_frame_id=lf_h.frame_id, cleanup_ok=ok_home,
                            details={"outcome_kind": "unverified", "ore_spent": 0, "diamonds_spent": 0})

        round_num = base_round + r_idx
        maze_target = f"area_{area_key}_r{round_num}"
        maze_pre_ev = f"zero_ore_zero_diamond;frame_id={lf_m.frame_id};run_id={getattr(live, 'run_id', '')}"
        try:
            if isinstance(live, LiveRuntimeSession):
                st_mz, op_id = live.begin_business_op(
                    "maze",
                    maze_target,
                    item_id=item.item_id,
                    expected_cost=0,
                    pre_evidence=maze_pre_ev,
                )
            else:
                op_id = live.scoped_op_id("maze", maze_target)
                st_mz = live.begin_op(
                    op_id,
                    "maze",
                    "base_explore",
                    item_id=item.item_id,
                    expected_cost=0,
                    pre_evidence=maze_pre_ev,
                )
        except PendingOperationError as exc:
            op_id = live.scoped_op_id("maze", maze_target)
            return _outcome(item, TaskStatus.UNKNOWN, str(exc), t0=t0, writes=live.total_writes - w0,
                            last_frame_id=lf_m.frame_id, pending_op=op_id, cleanup_ok=False)
        if st_mz == "ALREADY_CONFIRMED":
            if loop_count == 1:
                return _home_outcome(live, item, TaskStatus.SKIPPED, "maze_already_confirmed", t0=t0, w0=w0, confirmed=True)
            continue
        if st_mz != "CREATED":
            if loop_count == 1:
                return _home_outcome(live, item, TaskStatus.SKIPPED, f"maze_ledger_state:{st_mz}", t0=t0, w0=w0)
            break
        st_deliv, rsn = _tap_delivery(live, lf_m, start_xy[0], start_xy[1], detail="maze_start_explore", permission_key=perm, item_id=item.item_id, task="maze")
        if st_deliv == DELIVERY_SENT_UNKNOWN:
            live.unknown_op(op_id, reason="maze_start_delivery_unknown")
            return _outcome(item, TaskStatus.UNKNOWN, "maze_start_delivery_unknown", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=lf_m.frame_id, pending_op=op_id, cleanup_ok=False)
        if st_deliv != DELIVERY_SENT_OK:
            live.reject_op(op_id, reason=rsn)
            return _home_outcome(live, item, TaskStatus.BLOCKED, rsn, t0=t0, w0=w0)
        live.sleep_cancellable(1.5)

        op_settled = False
        round_defeated = False
        last_lf = lf_m
        for _ in range(18):
            if live.cancel_token.is_cancelled:
                live.unknown_op(op_id, reason="cancelled_during_maze")
                return _outcome(item, TaskStatus.UNKNOWN, "cancelled_during_maze", t0=t0, writes=live.total_writes - w0, last_frame_id=last_lf.frame_id, pending_op=op_id)
            lf_n = live.capture_and_read(task_hint="maze", item_id=item.item_id)
            last_lf = lf_n
            if lf_n.is_blank or lf_n.classification.page == "blocker:loading":
                live.sleep_cancellable(0.9)
                continue
            if has_network_error(lf_n.joined_text):
                live.unknown_op(op_id, reason="offline_during_maze")
                return _outcome(item, TaskStatus.UNKNOWN, "offline_during_maze", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_n.frame_id, pending_op=op_id)

            # Shop safety: NEVER buy anything, just exit/leave shop!
            if lf_n.has_any("商店", "兑换", "龙宫矿", "龍宮礦") and lf_n.has_any("离开", "返回", "跳过"):
                shop_skipped += 1
                leave_b = lf_n.find_text("离开", "跳过", "返回")
                if leave_b:
                    live.tap(lf_n, *leave_b.box.center(), detail="maze_shop_skip_zero_spend", permission_key=NAV_PERM, item_id=item.item_id, task="maze")
                    live.sleep_cancellable(1.0)
                    continue

            # Floor route selection with HP threshold guard (T15-B)
            cands = _extract_maze_floor_candidates(lf_n)
            if len(cands) >= 2:
                route, r_reason = choose_floor_route(cands, hp_pct=_extract_maze_hp_pct(lf_n), hp_threshold=hp_threshold)
                if route is None:
                    live.unknown_op(op_id, reason=r_reason)
                    return _outcome(
                        item,
                        TaskStatus.RECOGNITION,
                        r_reason,
                        t0=t0,
                        writes=live.total_writes - w0,
                        last_frame_id=lf_n.frame_id,
                        pending_op=op_id,
                        cleanup_ok=False,
                        details={"outcome_kind": "blocked_route", "floors_cleared": floors_cleared, "shop_skipped": shop_skipped,
                                 "ore_spent": 0, "diamonds_spent": 0},
                    )
                rxy = route["xy"]
                live.tap(lf_n, int(rxy[0]), int(rxy[1]), detail=f"maze_route_{route['kind']}", permission_key=perm, item_id=item.item_id, task="maze")
                live.sleep_cancellable(1.0)
                continue

            # On 关卡准备 screen for maze, apply configured team & tap bottom-right 探索 button (1160, 677)
            if lf_n.has_any("关卡准备") and lf_n.has_any("区域", "PLAYER", "BONUS"):
                mz_team = str(params.get("team", "default"))
                if mz_team != "default" and lf_n.has_any("编队列表", "一键编队"):
                    lf_n = _apply_battle_team(live, lf_n, mz_team, item_id=item.item_id, task="maze", perm=perm)
                    if lf_n is None:
                        live.reject_op(op_id, reason="team_not_loaded")
                        return _home_outcome(live, item, TaskStatus.RECOGNITION, "team_not_loaded", t0=t0, w0=w0)
                ex_b = lf_n.find_text("探索", "出击", "开始探索", roi=Region(960, 610, 310, 100))
                exy = ex_b.box.center() if ex_b is not None else BATTLE_START_XY
                live.tap(lf_n, exy[0], exy[1], detail="maze_prep_confirm", permission_key=perm, item_id=item.item_id, task="maze")
                live.sleep_cancellable(1.5)
                continue

            # Completion / defeat / receipt (avoid matching "通关区域" on maze prep card!)
            if lf_n.has_any("探索完成", "通关成功", "AREA CLEAR", "VICTORY", "DEFEAT", "探索失败") and not lf_n.has_any("探索准备", "开始探索", "通关区域"):
                if lf_n.has_any("DEFEAT", "探索失败"):
                    live.confirm_op(op_id, actual_cost=0, post_evidence="maze_defeat_zero_spend")
                    defeats += 1
                    round_defeated = True
                    outcome_kind = "defeat"
                    op_settled = True
                    break
                nxt = lf_n.find_text("下一步", "确定", "确认", "返回", roi=Region(760, 560, 510, 150))
                if nxt:
                    live.tap(lf_n, *nxt.box.center(), detail="maze_settle_next", permission_key=perm, item_id=item.item_id, task="maze")
                floors_cleared += 1
                rounds_completed += 1
                outcome_kind = "cleared"
                live.confirm_op(op_id, actual_cost=0, post_evidence="maze_clear_zero_spend")
                op_settled = True
                break

            # Free relic / route / battle
            sk = lf_n.find_text("SKIP", "跳过", roi=Region(1080, 20, 190, 100))
            if sk is not None:
                live.tap(lf_n, *sk.box.center(), detail="maze_battle_skip", permission_key=perm, item_id=item.item_id, task="maze")
                live.sleep_cancellable(1.0)
                continue
            act_candidates = [
                tm for tm in lf_n.find_all_text("开始探索", "出发", "出击", "选择", "领取", "前进", "继续")
                if tm.box.center()[1] >= 110
                and not any(bad in tm.text for bad in ("购买", "投入", "兑换", "升级", "商店", "调装", "路线选择", "区域选择"))
            ]
            if act_candidates:
                live.tap(lf_n, *act_candidates[0].box.center(), detail="maze_step", permission_key=perm, item_id=item.item_id, task="maze")
                live.sleep_cancellable(1.2)
                continue
            live.sleep_cancellable(1.0)

        if not op_settled:
            # Pause-save dialog handling before returning home — ONLY tap OCR-verified 暂时离开, NEVER blind coords!
            if last_lf.has_any("中断探索", "暂时中断", "保存并退出"):
                ps = last_lf.find_text("中断探索", "暂时中断", "保存并退出", "确定")
                if ps:
                    live.tap(last_lf, *ps.box.center(), detail="maze_pause_save", permission_key=NAV_PERM, item_id=item.item_id, task="maze")
                    live.sleep_cancellable(1.0)
                    lf_cf = live.capture_and_read(task_hint="maze", item_id=item.item_id)
                    pause_b = lf_cf.find_text("暂时离开", "暫時離開", roi=Region(480, 480, 320, 120))
                    if pause_b is not None:
                        st_p, _ = _tap_delivery(live, lf_cf, *pause_b.box.center(), detail="maze_pause_confirm_temp_leave", permission_key=NAV_PERM, item_id=item.item_id, task="maze")
                        if st_p == DELIVERY_SENT_UNKNOWN:
                            live.unknown_op(op_id, reason="maze_pause_delivery_unknown")
                            return _outcome(
                                item,
                                TaskStatus.UNKNOWN,
                                "maze_pause_delivery_unknown",
                                t0=t0,
                                writes=live.total_writes - w0,
                                last_frame_id=lf_cf.frame_id,
                                pending_op=op_id,
                                cleanup_ok=False,
                                details={"floors_cleared": floors_cleared, "defeats": defeats, "rounds_completed": rounds_completed,
                                         "shop_skipped": shop_skipped, "paused_saved": False, "outcome_kind": "unverified",
                                         "ore_spent": 0, "diamonds_spent": 0},
                            )
                        if st_p == DELIVERY_SENT_OK:
                            for _pv in range(4):
                                live.sleep_cancellable(0.8)
                                lf_after = live.capture_and_read(task_hint="maze", item_id=item.item_id)
                                last_lf = lf_after
                                if _is_unusable_post_frame(lf_after, min_frame_id=lf_cf.frame_id):
                                    continue
                                if lf_after.has_any("已保存", "中断保存", "探索已保存", "继续探索", "RESUME"):
                                    paused_saved = True
                                    outcome_kind = "paused_saved"
                                    live.confirm_op(op_id, actual_cost=0, post_evidence="maze_paused_temp_leave_verified")
                                    break
            if not paused_saved:
                live.unknown_op(op_id, reason="maze_progress_unverified_no_temp_leave")
                return _outcome(
                    item,
                    TaskStatus.UNKNOWN,
                    "maze_progress_unverified",
                    t0=t0,
                    writes=live.total_writes - w0,
                    last_frame_id=last_lf.frame_id,
                    pending_op=op_id,
                    cleanup_ok=False,
                    details={"floors_cleared": floors_cleared, "defeats": defeats, "rounds_completed": rounds_completed,
                             "shop_skipped": shop_skipped, "paused_saved": False, "outcome_kind": "unverified",
                             "ore_spent": 0, "diamonds_spent": 0},
                )
            break
        if round_defeated:
            break

    # Pause & save safely if still inside maze so progress is never lost
    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="maze", max_steps=10)
    if floors_cleared > 0:
        status = TaskStatus.SUCCESS if ok_home else TaskStatus.RECOVERY
        reason = "maze_floor_cleared" if ok_home else "maze_cleanup_incomplete"
    elif defeats > 0:
        status = TaskStatus.SKIPPED if ok_home else TaskStatus.RECOVERY
        reason = "maze_defeat_stopped" if ok_home else "maze_cleanup_incomplete"
    elif paused_saved:
        status = TaskStatus.SKIPPED if ok_home else TaskStatus.RECOVERY
        reason = "maze_paused_saved_zero_spend" if ok_home else "maze_cleanup_incomplete"
    else:
        status = TaskStatus.SKIPPED if ok_home else TaskStatus.RECOVERY
        reason = "maze_zero_spend_checked" if ok_home else "maze_cleanup_incomplete"
    return _outcome(
        item,
        status,
        reason,
        t0=t0,
        writes=live.total_writes - w0,
        last_frame_id=lf_h.frame_id,
        confirmed=(floors_cleared > 0 or defeats > 0 or paused_saved),
        cleanup_ok=ok_home,
        details={
            "floors_cleared": floors_cleared,
            "defeats": defeats,
            "rounds_completed": rounds_completed,
            "shop_skipped": shop_skipped,
            "paused_saved": paused_saved,
            "outcome_kind": outcome_kind,
            "ore_spent": 0,
            "diamonds_spent": 0,
        },
    )


def _is_event_hub(frame: LiveFrame) -> bool:
    return (
        (frame.has_any("ACCESS", "兑换所") and frame.has_any("活动", "STORY"))
        or (frame.find_text("活动", roi=Region(0, 0, 260, 100)) is not None and frame.has_any("兑换", "兑换所"))
    )


def _is_event_hub_blank(frame: LiveFrame) -> bool:
    """Detect when the event hub chrome rendered but body UI failed to load (flat-grey or transparent wallpaper)."""
    if frame.image_bgr is None or not _is_event_hub(frame):
        return False
    h, w = frame.image_bgr.shape[:2]
    if h < 620 or w < 1200:
        return False
    body_texts = [t for t in frame.texts if 90 <= t.box.center()[1] <= 610 and t.box.center()[0] < 1220]
    if body_texts:
        return False
    body = frame.image_bgr[120:600, 80:1200]
    # Either flat-grey placeholder OR transparent hub showing home wallpaper with zero event controls.
    return float(np.max(body.std(axis=(0, 1)))) < 5.0 or (
        frame.find_text("活动", roi=Region(0, 0, 260, 100)) is not None
        and frame.find_text("兑换", roi=Region(650, 0, 240, 80)) is not None
    )


def _challenge_remaining(text: str) -> int | None:
    # The event end date above the counter also contains slashes.
    match = re.fullmatch(r"(?:今日)?(?:挑战次数)?[：:]?(\d)/(\d)", re.sub(r"\s+", "", text))
    if match and 0 <= int(match[1]) <= int(match[2]) and int(match[2]):
        return int(match[1])
    return None


def _run_live_event(live: LiveRuntimeSession, item: QueueItem) -> ItemOutcome:
    """Event all-in-one: auto-enter active event, clear unplayed story/challenge stages, claim event missions."""
    t0 = time.monotonic()
    w0 = live.total_writes
    perm = f"live.{item.task}"
    params = item.params_dict()
    do_story = bool(params.get("do_story", True))
    difficulty = str(params.get("difficulty", "both"))
    do_challenge = bool(params.get("do_challenge", True))
    claim_missions = bool(params.get("claim_missions", True))
    team = str(params.get("team", "default"))
    max_stages = max(1, min(50, int(params.get("max_stages", 20))))
    readonly_detect_only = bool(params.get("readonly_detect_only", False))

    ok_home, lf, _ = live.ensure_home(item_id=item.item_id, task="event", max_steps=6)
    if not ok_home:
        return _outcome(item, TaskStatus.RECOGNITION, "event_home_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf.frame_id, cleanup_ok=False)

    # Enter active event banner on Home (bottom-right 进行中 前半段/后半段 at ~1160, 505)
    ev_b = lf.find_text("进行中", "前半段", "后半段", roi=Region(1040, 420, 235, 175))
    ev_xy = (1160, 505) if ev_b is not None else None
    if ev_xy is None:
        # Fallback: check levels hub for active event
        ok_lv, lf_lv = live.go_to_levels(item_id=item.item_id, task="event", perm=perm)
        if not ok_lv:
            # X12: Unloaded levels hub means event state is UNKNOWN, must NOT silently skip & continue!
            return _outcome(item, TaskStatus.RECOGNITION, "event_levels_hub_missing", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_lv.frame_id, cleanup_ok=False)
        ev_lv = lf_lv.find_text("EVENT", "活动", "前半段", "后半段", roi=Region(20, 420, 620, 200))
        if ev_lv is None:
            ok_h, lf_h, _ = live.ensure_home(item_id=item.item_id, task="event")
            return _outcome(
                item,
                TaskStatus.SKIPPED,
                "event_no_active_event",
                t0=t0,
                writes=live.total_writes - w0,
                last_frame_id=lf_h.frame_id,
                cleanup_ok=ok_h,
                details={
                    "window_status": "awaiting_window",
                    "story_result": "not_run",
                    "challenge_result": "not_run",
                    "missions_result": "not_run",
                    "diamonds_spent": 0,
                },
            )
        ev_xy = ev_lv.box.center()
        lf = lf_lv

    live.tap(lf, ev_xy[0], ev_xy[1], detail="event_enter_hub", permission_key=perm, item_id=item.item_id, task="event")
    live.sleep_cancellable(1.4)
    lf_hub = _read_until(live, item, _is_event_hub, attempts=6)
    if not _is_event_hub(lf_hub):
        ok_h, lf_h, _ = live.ensure_home(item_id=item.item_id, task="event")
        return _outcome(item, TaskStatus.RECOGNITION, "event_hub_not_reached", t0=t0, writes=live.total_writes - w0, last_frame_id=lf_h.frame_id, cleanup_ok=ok_h)
    if _is_event_hub_blank(lf_hub):
        # Wait briefly in case the remote event bundle is still rendering before giving up honestly.
        live.sleep_cancellable(2.5)
        lf_hub = live.capture_and_read(task_hint="event", item_id=item.item_id, fast=False)
        if _is_event_hub_blank(lf_hub):
            ok_h, lf_h, _ = live.ensure_home(item_id=item.item_id, task="event")
            body_std = [round(float(v), 2) for v in lf_hub.image_bgr[120:600, 80:1200].std(axis=(0, 1))]
            return _outcome(item, TaskStatus.RECOGNITION, "event_hub_blank_or_unloaded", t0=t0,
                            writes=live.total_writes - w0, last_frame_id=lf_h.frame_id, cleanup_ok=ok_h,
                            details={"body_std_bgr": body_std, "window_status": "unloaded",
                                     "story_result": "not_run", "challenge_result": "not_run", "missions_result": "not_run"})

    if readonly_detect_only:
        return _home_outcome(
            live,
            item,
            TaskStatus.SKIPPED,
            "event_readonly_detect_only",
            t0=t0,
            w0=w0,
            details={
                "window_status": "active",
                "story_result": "skipped_readonly",
                "challenge_result": "skipped_readonly",
                "missions_result": "skipped_readonly",
                "readonly_detect_only": True,
                "diamonds_spent": 0,
            },
        )

    story_wins = 0
    challenge_wins = 0
    missions_claimed = 0
    stages_done = 0
    stages_log: list[str] = []
    challenge_state = "stage_limit" if do_challenge else "disabled"
    story_result = "not_run" if do_story else "disabled"
    challenge_result = "not_run" if do_challenge else "disabled"
    missions_result = "not_run" if claim_missions else "disabled"

    def stop_event(reason: str, pending: str = "") -> ItemOutcome:
        ok, last, _ = live.ensure_home(item_id=item.item_id, task="event") if not pending else (False, lf_hub, 0)
        return _outcome(item, TaskStatus.UNKNOWN if pending else TaskStatus.RECOGNITION, reason,
                        t0=t0, writes=live.total_writes - w0, last_frame_id=last.frame_id,
                        cleanup_ok=ok, pending_op=pending, confirmed=bool(stages_log),
                        details={"stages": stages_log, "story_wins": story_wins,
                                 "challenge_wins": challenge_wins, "challenge_state": challenge_state,
                                 "window_status": "active", "story_result": story_result,
                                 "challenge_result": challenge_result, "missions_result": missions_result})

    def begin_stage(key: str, target: str, cost: int, evidence: str) -> str:
        # A rejected attempt never dispatched the start. Keep each retry auditable.
        attempt = 0
        while not live.cancel_token.is_cancelled:
            suffix = f"retry{attempt}" if attempt > 1 else ("retry" if attempt else "")
            op_id = live.scoped_op_id("event", key, suffix)
            state = live.begin_op(op_id, "event", target, item_id=item.item_id,
                                  expected_cost=cost, pre_evidence=evidence)
            if state != "PREVIOUSLY_REJECTED":
                return op_id if state == "CREATED" else ""
            attempt += 1
        return ""

    team_failed = False

    def start_event_battle(detail: str) -> tuple[str, str]:
        nonlocal team_failed
        prep = _wait_for_prep(live, item)
        if not prep.has_any("关卡准备", "编队列表", "一键编队"):
            return DELIVERY_NOT_SENT, "prep_not_reached"
        prep = _apply_battle_team(live, prep, team, item_id=item.item_id, task="event", perm=perm)
        if prep is None:
            team_failed = True
            return DELIVERY_NOT_SENT, "team_not_loaded"
        btn = prep.find_text("出击", "开始战斗", roi=Region(960, 610, 310, 100))
        if not btn or not prep.has_any("关卡准备", "一键编队"):
            return DELIVERY_NOT_SENT, "start_btn_missing"
        return _tap_delivery(live, prep, *btn.box.center(), detail=detail, permission_key=perm,
                             item_id=item.item_id, task="event")

    def _return_to_event_hub(current: LiveFrame) -> LiveFrame:
        if current.has_any("剧情活动", "修改难度", "挑战任务", "挑战次数"):
            live.tap(current, *BACK_BTN_XY, detail="event_back_to_hub", permission_key=NAV_PERM,
                     item_id=item.item_id, task="event")
            live.sleep_cancellable(1.2)
        for _ in range(3):
            current = live.capture_and_read(task_hint="event", item_id=item.item_id)
            if _is_event_hub(current):
                break
            live.sleep_cancellable(0.45)
        return current

    # Sub-phase A: Story Quest (unplayed stages in normal / hard / both)
    if do_story and stages_done < max_stages and not live.cancel_token.is_cancelled:
        live.tap(lf_hub, 1180, 186, detail="event_open_story", permission_key=perm, item_id=item.item_id, task="event")
        live.sleep_cancellable(2.0)
        diffs = ("normal", "hard") if difficulty == "both" else (difficulty,)
        for d in diffs:
            if stages_done >= max_stages or live.cancel_token.is_cancelled:
                break
            def story_ready(frame: LiveFrame) -> bool:
                return (frame.has_any("剧情活动", "EVENTQUEST", "EVENT QUEST", "修改难度")
                        and frame.find_text("修改难度", roi=Region(1060, 520, 210, 70)) is not None
                        and _detect_quest_difficulty(frame.image_bgr) is not None)

            lf_s = _read_until(live, item, story_ready)
            if not story_ready(lf_s):
                return stop_event("event_story_not_reached")
            lf_s = _ensure_quest_difficulty(live, lf_s, d, item_id=item.item_id, task="event", perm=perm)
            if _detect_quest_difficulty(lf_s.image_bgr) != d:
                lf_s = _read_until(live, item, lambda f: story_ready(f) and _detect_quest_difficulty(f.image_bgr) == d)
            if _detect_quest_difficulty(lf_s.image_bgr) != d:
                ok_h, lf_h, _ = live.ensure_home(item_id=item.item_id, task="event")
                return _outcome(item, TaskStatus.RECOGNITION, "event_difficulty_unverified", t0=t0,
                                writes=live.total_writes - w0, last_frame_id=lf_h.frame_id, cleanup_ok=ok_h)
            while stages_done < max_stages and not live.cancel_token.is_cancelled:
                btn_roi = Region(980, 580, 290, 130)
                for attempt in range(4):
                    btn_txt = " ".join(t.text for t in lf_s.texts if _box_in_roi(t.box, btn_roi))
                    if (_detect_quest_difficulty(lf_s.image_bgr) == d
                            and ("CLEAR" in btn_txt.upper() or STAGE_RE.search(btn_txt))):
                        break
                    if has_network_error(lf_s.joined_text) or live.cancel_token.is_cancelled:
                        return stop_event("event_story_interrupted")
                    live.sleep_cancellable(0.5)
                    lf_s = live.capture_and_read(task_hint="event", item_id=item.item_id, fast=False)
                else:
                    return stop_event("event_stage_unverified")
                if "CLEAR" in btn_txt.upper() and "开始" not in btn_txt:
                    # Current focused stage is already cleared -> this difficulty is done!
                    if story_wins == 0 and story_result == "not_run":
                        story_result = "already_clear"
                    break
                m_st = STAGE_RE.search(btn_txt)
                if not m_st:
                    return stop_event("event_stage_unverified")
                st_label = f"{d}:{m_st.group(1)}-{m_st.group(2)}"
                go_b = lf_s.find_text("开始关卡", "出击", "挑战", "开始", roi=btn_roi)
                if go_b is None:
                    return stop_event("event_stage_button_missing")
                gxy = go_b.box.center()
                op_id = begin_stage(f"story_{st_label.replace(':', '_')}", st_label, 0, f"event_story={st_label}")
                if not op_id:
                    break
                live.tap(lf_s, gxy[0], gxy[1], detail=f"event_story_prep_{d}", permission_key=perm, item_id=item.item_id, task="event")
                live.sleep_cancellable(1.3)
                st_ev, rsn_ev = start_event_battle(f"event_story_start_{d}")
                if st_ev == DELIVERY_SENT_UNKNOWN:
                    live.unknown_op(op_id, reason="event_story_delivery_unknown")
                    return stop_event("event_story_delivery_unknown", op_id)
                if st_ev != DELIVERY_SENT_OK:
                    live.reject_op(op_id, reason=f"event_start_not_sent:{rsn_ev}")
                    return stop_event("team_not_loaded" if team_failed else "event_story_start_not_sent")
                if live.cancel_token.is_cancelled:
                    live.unknown_op(op_id, reason="cancelled_after_event_story_start")
                    return stop_event("event_story_cancelled", op_id)
                res, lf_end = _play_battle_and_settle(live, item=item, task="event", perm=perm, allow_skip=True)
                if res == "win":
                    story_wins += 1
                    stages_done += 1
                    story_result = "cleared"
                    stages_log.append(st_label)
                    live.confirm_op(op_id, actual_cost=0, post_evidence=f"win:{st_label}")
                    if stages_done >= max_stages and not claim_missions:
                        break
                    live.sleep_cancellable(1.2)
                    lf_s = live.capture_and_read(task_hint="event", item_id=item.item_id, fast=False)
                    # Check if stage actually advanced or became CLEAR
                    new_btn_txt = " ".join(t.text for t in lf_s.texts if _box_in_roi(t.box, btn_roi))
                    m_new = STAGE_RE.search(new_btn_txt)
                    if m_st and m_new and (m_new.group(1), m_new.group(2)) == (m_st.group(1), m_st.group(2)):
                        break
                    continue
                if res == "lose":
                    story_result = "defeat"
                    live.confirm_op(op_id, actual_cost=0, post_evidence=f"defeat:{st_label}", reason="defeat_no_retry")
                    break
                live.unknown_op(op_id, reason=f"event_story:{res}")
                return stop_event(f"event_story_{res}", op_id)
        if not live.cancel_token.is_cancelled and (claim_missions or (do_challenge and stages_done < max_stages)):
            lf_hub = _return_to_event_hub(lf_s)
            if not _is_event_hub(lf_hub):
                return stop_event("event_hub_return_failed")

    # Sub-phase B: Challenge Quest (only when 今日挑战次数 > 0)
    if do_challenge and stages_done < max_stages and not live.cancel_token.is_cancelled:
        live.tap(lf_hub, 1179, 340, detail="event_open_challenge", permission_key=perm, item_id=item.item_id, task="event")
        live.sleep_cancellable(2.0)
        lf_c = live.capture_and_read(task_hint="event", item_id=item.item_id, fast=False)
        def read_counter(frame: LiveFrame) -> tuple[str, int | None]:
            label = "".join(t.text for t in frame.texts if _box_in_roi(t.box, Region(90, 142, 270, 48)))
            return label, _challenge_remaining(label) if frame.has_any("挑战任务", "挑战次数") else None

        counter, rem_ch = read_counter(lf_c)
        if rem_ch is None:
            live.sleep_cancellable(0.5)
            lf_c = live.capture_and_read(task_hint="event", item_id=item.item_id, fast=False)
            counter, rem_ch = read_counter(lf_c)
        if rem_ch is None:
            return stop_event("event_challenge_unreadable")
        challenge_state = "exhausted" if not rem_ch else "available"
        if not rem_ch:
            challenge_result = "exhausted"
        live.emit("decision", {"item_id": item.item_id, "task": "event", "intent": "challenge_quota",
                               "counter": counter, "remaining": rem_ch, "frame_id": lf_c.frame_id})
        if rem_ch > 0:
            # Find first un-cleared card (cards sit at 01:553,270  02:829,271  03:1100,270  04:554,562  05:829,563)
            card_coords = [("01", 553, 270), ("02", 829, 271), ("03", 1100, 270), ("04", 554, 562), ("05", 829, 563)]
            for cid, cx, cy in card_coords:
                if rem_ch <= 0 or stages_done >= max_stages or live.cancel_token.is_cancelled:
                    break
                card_txt = " ".join(t.text for t in lf_c.texts if abs(t.box.center()[0] - cx) < 120 and abs(t.box.center()[1] - cy) < 110)
                if not card_txt or "CLEAR" in card_txt.upper() or any(k in card_txt for k in ("次数不足", "未解锁", "未开放")):
                    continue
                op_id = begin_stage(f"ch_{cid}", f"challenge:{cid}", 1, f"rem={rem_ch}")
                if not op_id:
                    break
                live.tap(lf_c, cx, cy, detail=f"event_ch_pick_{cid}", permission_key=perm, item_id=item.item_id, task="event")
                live.sleep_cancellable(1.4)
                st_ev, rsn_ev = start_event_battle(f"event_ch_start_{cid}")
                if st_ev == DELIVERY_SENT_UNKNOWN:
                    live.unknown_op(op_id, reason="event_ch_delivery_unknown")
                    return stop_event("event_ch_delivery_unknown", op_id)
                if st_ev != DELIVERY_SENT_OK:
                    live.reject_op(op_id, reason=f"event_start_not_sent:{rsn_ev}")
                    return stop_event("team_not_loaded" if team_failed else "event_ch_start_not_sent")
                if live.cancel_token.is_cancelled:
                    live.unknown_op(op_id, reason="cancelled_after_event_ch_start")
                    return stop_event("event_ch_cancelled", op_id)
                res, _ = _play_battle_and_settle(live, item=item, task="event", perm=perm, allow_skip=True)
                if res == "win":
                    expected_rem = rem_ch - 1
                    live.sleep_cancellable(1.2)
                    lf_c = live.capture_and_read(task_hint="event", item_id=item.item_id, fast=False)
                    if read_counter(lf_c)[1] != expected_rem:
                        live.sleep_cancellable(0.5)
                        lf_c = live.capture_and_read(task_hint="event", item_id=item.item_id, fast=False)
                    # A05: verify quota decrement BEFORE confirming operation ledger!
                    if read_counter(lf_c)[1] != expected_rem:
                        live.unknown_op(op_id, reason="event_challenge_quota_unverified")
                        return stop_event("event_challenge_quota_unverified", op_id)
                    challenge_wins += 1
                    stages_done += 1
                    rem_ch = expected_rem
                    challenge_result = "cleared"
                    stages_log.append(f"challenge:{cid}")
                    live.confirm_op(op_id, actual_cost=1, post_evidence=f"win:challenge:{cid}:rem={rem_ch}")
                    challenge_state = "exhausted" if not rem_ch else "available"
                    continue
                if res == "lose":
                    challenge_result = "defeat"
                    live.confirm_op(op_id, actual_cost=0, post_evidence=f"defeat:challenge:{cid}", reason="defeat_no_retry")
                    break
                live.unknown_op(op_id, reason=f"event_ch:{res}")
                return stop_event(f"event_ch_{res}", op_id)
        if claim_missions:
            lf_hub = _return_to_event_hub(lf_c)
            if not _is_event_hub(lf_hub):
                return stop_event("event_hub_return_failed")

    # Sub-phase C: Event Missions claim (活动 -> 任务 -> 批量领取)
    if claim_missions and not live.cancel_token.is_cancelled:
        m_btn = lf_hub.find_text("任务", roi=Region(360, 540, 240, 65))
        mxy = m_btn.box.center() if m_btn is not None else (468, 571)
        live.tap(lf_hub, mxy[0], mxy[1], detail="event_open_missions", permission_key=perm, item_id=item.item_id, task="event")
        live.sleep_cancellable(1.6)
        lf_m = live.capture_and_read(task_hint="event", item_id=item.item_id, fast=False)
        cl_b = lf_m.find_text("批量领取", "一键领取", "全部领取", roi=Region(1000, 610, 270, 95))
        if cl_b is not None and _is_active_pink(lf_m.image_bgr, cl_b.box):
            claim_round = max(1, int(params.get("claim_round", 1) or 1))
            claim_target = "missions_batch_claim" if claim_round == 1 else f"missions_batch_claim_r{claim_round}"
            claim_pre_ev = f"batch_btn_active;frame_id={lf_m.frame_id};run_id={getattr(live, 'run_id', '')}"
            try:
                if isinstance(live, LiveRuntimeSession):
                    st_cl, op_id = live.begin_business_op(
                        "event",
                        claim_target,
                        item_id=item.item_id,
                        expected_cost=0,
                        pre_evidence=claim_pre_ev,
                    )
                else:
                    op_id = live.scoped_op_id("event", claim_target)
                    st_cl = live.begin_op(
                        op_id,
                        "event",
                        "missions_claim",
                        item_id=item.item_id,
                        expected_cost=0,
                        pre_evidence=claim_pre_ev,
                    )
            except PendingOperationError as exc:
                op_id = live.scoped_op_id("event", claim_target)
                return stop_event(str(exc), op_id)
            if st_cl == "ALREADY_CONFIRMED":
                missions_result = "already_confirmed"
            elif st_cl == "CREATED":
                pre_fid = lf_m.frame_id
                pre_reward = _has_explicit_reward_popup(lf_m)
                st_t, rsn_t = _tap_delivery(live, lf_m, *cl_b.box.center(), detail="event_missions_batch_claim", permission_key=perm, item_id=item.item_id, task="event")
                if st_t == DELIVERY_SENT_UNKNOWN:
                    live.unknown_op(op_id, reason="event_claim_delivery_unknown")
                    return stop_event("event_claim_delivery_unknown", op_id)
                if st_t == DELIVERY_SENT_OK:
                    live.sleep_cancellable(1.2)
                    verified = False
                    for _ in range(3):
                        lf_pop = live.capture_and_read(task_hint="event", item_id=item.item_id)
                        if _is_unusable_post_frame(lf_pop, min_frame_id=pre_fid):
                            live.sleep_cancellable(0.5)
                            continue
                        if _has_explicit_reward_popup(lf_pop) and not pre_reward:
                            verified = True
                            live.dismiss_safe_popups(lf_pop, item_id=item.item_id, task="event")
                            live.sleep_cancellable(0.7)
                            break
                        after = lf_pop.find_text("批量领取", "一键领取", "全部领取", roi=Region(1000, 610, 270, 95))
                        if after and not _is_active_pink(lf_pop.image_bgr, after.box):
                            verified = True
                            break
                        live.sleep_cancellable(0.5)
                    if not verified:
                        live.unknown_op(op_id, reason="event_claim_unverified")
                        return stop_event("event_claim_unverified", op_id)
                    missions_claimed += 1
                    missions_result = "claimed"
                    live.confirm_op(op_id, actual_cost=0, post_evidence="event_missions_claimed")
                else:
                    live.reject_op(op_id, reason=f"tap_failed:{rsn_t}")
                    return stop_event("event_claim_not_sent")
        else:
            missions_result = "nothing_to_claim"

    ok_home, lf_h, _ = live.ensure_home(item_id=item.item_id, task="event")
    did_any = (story_wins + challenge_wins + missions_claimed) > 0
    status = TaskStatus.SUCCESS if did_any else TaskStatus.SKIPPED
    if not ok_home:
        status = TaskStatus.RECOVERY
    return _outcome(
        item,
        status,
        "event_cleanup_failed" if not ok_home else
        "event_completed" if did_any else
        "event_challenge_exhausted" if challenge_state == "exhausted" else "event_nothing_to_do",
        t0=t0,
        writes=live.total_writes - w0,
        last_frame_id=lf_h.frame_id,
        confirmed=did_any,
        cleanup_ok=ok_home,
        details={
            "window_status": "active",
            "story_result": story_result,
            "challenge_result": challenge_result,
            "missions_result": missions_result,
            "story_wins": story_wins,
            "challenge_wins": challenge_wins,
            "challenge_state": challenge_state,
            "missions_claimed": missions_claimed,
            "stages": stages_log,
            "difficulty": difficulty,
            "team": team,
            "diamonds_spent": 0,
        },
    )


LIVE_TASK_HANDLERS: dict[str, Callable[[LiveRuntimeSession, QueueItem], ItemOutcome]] = {
    "launch": _run_live_launch,
    "recover": _run_live_recover,
    "rank": _run_live_rank,
    "dig": _run_live_dig,
    "activity": _run_live_activity,
    "enhance": _run_live_enhance,
    "exercise": _run_live_exercise,
    "group": _run_live_group,
    "quest": _run_live_quest,
    "sim": _run_live_sim,
    "daily": _run_live_daily,
    "date": _run_live_date,
    "maze": _run_live_maze,
    "event": _run_live_event,
}
