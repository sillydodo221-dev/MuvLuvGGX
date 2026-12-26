"""Safe navigation fallback paths with and without optional nav_home.png (K07)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from ....adapters.vision.types import TemplateMatch, TextMatch
from ..pages.home import MAIN_TABS

BOTTOM_HOME_TAB_POS = (455, 668)


@dataclass(frozen=True)
class NavStep:
    action: str  # "tap" | "hold" | "unknown"
    target_xy: tuple[int, int] | None
    discard_frame: bool
    reason: str


def choose_return_nav(
    texts: Sequence[TextMatch],
    *,
    nav_home_match: TemplateMatch | None = None,
    nav_home_template_available: bool = True,
    nav_threshold: float = 0.8,
) -> NavStep:
    """Choose a verified return-to-home navigation step without blind back spam."""
    # 1. Explicit text button on result pages
    for tm in texts:
        if "返回主页" in tm.text or "返回首页" in tm.text:
            return NavStep("tap", tm.box.center(), True, f"text_button:{tm.text}")

    # 2. Bottom navigation bar text fallback (works even without nav_home.png)
    bottom_hits = [w for w in MAIN_TABS if any(w in tm.text and tm.box.y >= 625 for tm in texts)]
    if len(bottom_hits) >= 3:
        home_btn = next((tm for tm in texts if "首页" in tm.text and tm.box.y >= 625), None)
        xy = home_btn.box.center() if home_btn else BOTTOM_HOME_TAB_POS
        return NavStep("tap", xy, True, f"bottom_nav_tabs:{len(bottom_hits)}")

    # 3. Optional top house icon template match when available
    if nav_home_template_available and nav_home_match is not None and nav_home_match.score >= nav_threshold:
        return NavStep("tap", nav_home_match.box.center(), True, f"nav_home_template:{nav_home_match.score:.3f}")

    # 4. Insufficient evidence -> safe exit rather than blind back clicks
    reason = "nav_home_template_missing_no_text_nav" if not nav_home_template_available else "insufficient_nav_evidence"
    return NavStep("hold", None, False, reason)
