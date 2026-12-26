"""Same-frame battle result classification and single-settle guard (T08)."""

from __future__ import annotations

from dataclasses import dataclass

from .task_base import TaskFrame

_DEFEAT_WORDS = ("败北", "失败", "DEFEAT", "LOSE")
_RETRY_WORDS = ("再战", "重新挑战", "RETRY")
_VICTORY_WORDS = ("VICTORY", "VIGTORY", "CTORY", "胜利")
_EXERCISE_SETTLE_CUES = ("下一步", "返回主页", "RANKING", "SCORE")


@dataclass(frozen=True)
class BattleOutcome:
    result: str  # "win" | "lose" | "unknown"
    reason: str
    frame_id: int
    retry_present: bool = False


def classify_battle_result(frame: TaskFrame) -> BattleOutcome:
    """Classify win/lose/unknown strictly from the SAME frame.

    Rules:
    - Defeat text or defeat+template conflict NEVER reports win.
    - '战斗报告' alone is NEVER win.
    - Retry button is flagged so callers never tap it.
    """
    retry_present = frame.has_any(*_RETRY_WORDS)
    if frame.has_any("限时抢购", "限時搶購", "FLASH SALE", "现在购买", "购买确认", "是否消耗", "付费钻石"):
        return BattleOutcome("unknown", "offer_over_battle_result", frame.frame_id, retry_present)
    has_defeat = frame.has_any(*_DEFEAT_WORDS)
    has_victory_text = frame.has_any(*_VICTORY_WORDS)
    has_victory_tpl = "sim/victory.png" in frame.templates

    if has_defeat and (has_victory_tpl or has_victory_text):
        return BattleOutcome("unknown", "victory_defeat_conflict", frame.frame_id, retry_present)
    if has_defeat:
        return BattleOutcome("lose", "defeat_detected", frame.frame_id, retry_present)
    if has_victory_tpl or has_victory_text:
        return BattleOutcome("win", "victory_tpl" if has_victory_tpl else "victory_text", frame.frame_id, retry_present)

    joined = " ".join(frame.texts)
    upper = joined.upper()
    has_finish_banner = ("FINISH" in upper) or ("伤害统计" in joined and "达成进度" in joined)
    has_settle_cue = any(cue in upper for cue in _EXERCISE_SETTLE_CUES)
    if has_finish_banner and has_settle_cue:
        return BattleOutcome("win", "exercise_finish_settled", frame.frame_id, retry_present)

    if frame.has_any("战斗报告"):
        return BattleOutcome("unknown", "report_title_alone_not_victory", frame.frame_id, retry_present)
    return BattleOutcome("unknown", "unrecognized_battle_result", frame.frame_id, retry_present)


class BattleSettler:
    """Ensures a single battle result screen is settled at most once."""

    def __init__(self) -> None:
        self._settled_keys: set[str] = set()

    def settle(self, settle_key: str, frame: TaskFrame) -> tuple[bool, BattleOutcome]:
        outcome = classify_battle_result(frame)
        if settle_key in self._settled_keys:
            return False, outcome
        if outcome.result in ("win", "lose"):
            self._settled_keys.add(settle_key)
            return True, outcome
        return False, outcome
