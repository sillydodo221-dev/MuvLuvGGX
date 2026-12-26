"""Pure, side-effect-free decision rules shared by replay and live executors (T16-A).

Rules receive immutable observation dataclasses and return action recommendations
with ledger confirmation flags. They perform NO device I/O, NO ledger I/O, and NO
cancellation management, and preserve existing thresholds verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RankObservation:
    page_tag: str = ""
    has_rank_entry_tpl: bool = False
    has_rank_entry_ocr: bool = False
    allow_template: bool = True
    batch_btn_visible: bool = False
    batch_btn_active: bool = False
    already_claimed: bool = False
    reward_visible: bool = False
    is_blocker: bool = False
    is_home: bool = False
    home_confirm_count: int = 0
    frame_usable: bool = True


@dataclass(frozen=True)
class RankDecision:
    action: str  # "enter_tpl" | "enter_ocr" | "claim" | "dismiss_reward" | "skip_already_claimed" | "confirm_claim" | "confirm_home" | "wait" | "recognition_error"
    reason: str
    should_confirm_op: bool = False
    needs_ledger_begin: bool = False


def decide_rank_entry(obs: RankObservation) -> RankDecision:
    if obs.is_blocker or not obs.frame_usable:
        return RankDecision(action="wait", reason="blocker_or_unusable")
    if obs.allow_template and obs.has_rank_entry_tpl:
        return RankDecision(action="enter_tpl", reason="rank_entry_tpl")
    if obs.has_rank_entry_ocr:
        return RankDecision(action="enter_ocr", reason="rank_entry_ocr")
    return RankDecision(action="recognition_error", reason="rank_entry_not_found")


def decide_rank_pre_claim(obs: RankObservation) -> RankDecision:
    if not obs.frame_usable or obs.is_blocker:
        return RankDecision(action="wait", reason="blocker_or_unusable")
    if obs.already_claimed or (obs.batch_btn_visible and not obs.batch_btn_active):
        return RankDecision(action="skip_already_claimed", reason="rank_already_claimed")
    if obs.batch_btn_visible and obs.batch_btn_active:
        return RankDecision(action="claim", reason="rank_batch_claim", needs_ledger_begin=True)
    return RankDecision(action="recognition_error", reason="rank_batch_btn_missing")


def decide_rank_post_claim(obs: RankObservation, *, pre_reward_visible: bool = False) -> RankDecision:
    if not obs.frame_usable or obs.is_blocker:
        return RankDecision(action="wait", reason="unusable_post_frame")
    if obs.reward_visible and not pre_reward_visible:
        return RankDecision(action="dismiss_reward", reason="rank_reward_popup", should_confirm_op=True)
    if obs.already_claimed or (obs.batch_btn_visible and not obs.batch_btn_active):
        return RankDecision(action="confirm_claim", reason="rank_reward_verified", should_confirm_op=True)
    return RankDecision(action="wait", reason="awaiting_claim_receipt")


def decide_rank_home_cleanup(obs: RankObservation) -> RankDecision:
    if obs.is_home and obs.home_confirm_count >= 2:
        return RankDecision(action="confirm_home", reason="rank_claimed_and_returned")
    return RankDecision(action="wait", reason="awaiting_double_home")


@dataclass(frozen=True)
class EnhanceObservation:
    on_level_link: bool = False
    level: int | None = None
    button_enabled: bool = False
    missing_materials: bool = False
    diamond_cost: int = 0
    popup_blocking: bool = False
    frame_usable: bool = True


@dataclass(frozen=True)
class EnhanceDecision:
    action: str  # "upgrade_once" | "skip_unavailable" | "block_unsafe" | "recognition_error" | "confirm_upgrade" | "wait" | "unverified"
    reason: str
    should_confirm_op: bool = False
    expected_level_after: int | None = None


def decide_enhance_pre_upgrade(obs: EnhanceObservation) -> EnhanceDecision:
    if not obs.frame_usable or not obs.on_level_link:
        return EnhanceDecision(action="recognition_error", reason="level_link_not_reached")
    if obs.diamond_cost != 0 or obs.popup_blocking:
        return EnhanceDecision(action="block_unsafe", reason="enhance_unsafe")
    if not obs.button_enabled or obs.missing_materials:
        return EnhanceDecision(action="skip_unavailable", reason="enhance_unavailable_or_no_materials")
    if type(obs.level) is not int or obs.level < 1:
        return EnhanceDecision(action="recognition_error", reason="enhance_level_unknown")
    return EnhanceDecision(action="upgrade_once", reason="enhance_upgrade_once", expected_level_after=obs.level + 1)


def decide_enhance_post_upgrade(obs: EnhanceObservation, *, level_before: int) -> EnhanceDecision:
    expected = level_before + 1
    if not obs.frame_usable:
        return EnhanceDecision(action="wait", reason="unusable_post_frame", expected_level_after=expected)
    if type(obs.level) is int and obs.level == expected:
        return EnhanceDecision(
            action="confirm_upgrade",
            reason="enhance_verified",
            should_confirm_op=True,
            expected_level_after=expected,
        )
    if type(obs.level) is int and obs.level != level_before:
        return EnhanceDecision(
            action="unverified",
            reason=f"enhance_level_mismatch:{level_before}->{obs.level}",
            expected_level_after=expected,
        )
    return EnhanceDecision(action="wait", reason="awaiting_level_increment", expected_level_after=expected)
