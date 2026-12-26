"""Separate verification of device binding, region, and account identity (K04)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re


class PermissionPhase(str, Enum):
    LAUNCH_NAV = "LAUNCH_NAV"
    BUSINESS = "BUSINESS"


def verify_region_exact(
    observed_kind: str,
    observed_name: str,
    target_kind: str,
    target_name: str,
) -> bool:
    """Exact match only: 'A' must NEVER match 'A2', and worlds must match verbatim."""
    if not target_kind or not target_name:
        return True
    return observed_kind.strip() == target_kind.strip() and observed_name.strip() == target_name.strip()


def sanitize_identity_log(text: str) -> str:
    """Strip password/token/email-like fragments from logs."""
    cleaned = re.sub(r"(?i)(password|passwd|token|secret)\s*[:=]\s*\S+", r"\1=<redacted>", text)
    cleaned = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<redacted_email>", cleaned)
    return cleaned


@dataclass(frozen=True)
class IdentityDecision:
    allowed: bool
    reason: str


@dataclass
class SessionIdentity:
    session_id: str
    bound_serial: str
    generation: int = 1
    target_region_kind: str = ""
    target_region_name: str = ""
    region_verified: bool = False
    region_frame_id: int | None = None
    operator_confirmed: bool = False
    operator_confirmed_serial: str = ""
    operator_confirmed_gen: int = 0
    login_form_seen: bool = False


class IdentityGuard:
    """Enforces that home screen alone never proves account identity."""

    def __init__(
        self,
        *,
        session_id: str,
        bound_serial: str,
        target_region_kind: str = "",
        target_region_name: str = "",
        generation: int = 1,
    ) -> None:
        self.state = SessionIdentity(
            session_id=session_id,
            bound_serial=bound_serial,
            generation=generation,
            target_region_kind=target_region_kind,
            target_region_name=target_region_name,
        )

    def _invalidate(self) -> None:
        self.state.generation += 1
        self.state.region_verified = False
        self.state.region_frame_id = None
        self.state.operator_confirmed = False
        self.state.operator_confirmed_serial = ""
        self.state.operator_confirmed_gen = 0

    def on_reconnect(self, new_serial: str) -> None:
        self.state.bound_serial = new_serial
        self._invalidate()

    def on_region_change(self) -> None:
        self._invalidate()

    def on_relogin(self) -> None:
        self._invalidate()

    def observe_login_form(self, seen: bool) -> None:
        self.state.login_form_seen = bool(seen)
        if seen:
            self._invalidate()

    def verify_region(self, observed_kind: str, observed_name: str, *, frame_id: int, token_gen: int) -> bool:
        if token_gen != self.state.generation:
            return False
        matched = verify_region_exact(
            observed_kind,
            observed_name,
            self.state.target_region_kind,
            self.state.target_region_name,
        )
        self.state.region_verified = matched
        self.state.region_frame_id = frame_id if matched else None
        return matched

    def confirm_operator_identity(self, *, serial: str, token_gen: int) -> bool:
        if token_gen != self.state.generation or serial != self.state.bound_serial:
            return False
        if self.state.login_form_seen:
            return False
        self.state.operator_confirmed = True
        self.state.operator_confirmed_serial = serial
        self.state.operator_confirmed_gen = token_gen
        return True

    def check_permission(
        self,
        phase: PermissionPhase,
        *,
        current_serial: str,
        token_gen: int,
        on_home_screen: bool = False,
    ) -> IdentityDecision:
        if token_gen != self.state.generation:
            return IdentityDecision(False, "stale_generation_token")
        if current_serial != self.state.bound_serial:
            return IdentityDecision(False, "device_serial_mismatch")
        if phase == PermissionPhase.LAUNCH_NAV:
            return IdentityDecision(True, "launch_nav_allowed")

        # BUSINESS phase requires full checks; home screen alone is NEVER sufficient
        if self.state.login_form_seen:
            return IdentityDecision(False, "login_form_present")
        if self.state.target_region_kind and not self.state.region_verified:
            return IdentityDecision(False, "region_not_verified")
        if (
            not self.state.operator_confirmed
            or self.state.operator_confirmed_serial != current_serial
            or self.state.operator_confirmed_gen != self.state.generation
        ):
            reason = "home_only_not_account_verified" if on_home_screen else "operator_account_not_confirmed"
            return IdentityDecision(False, reason)
        return IdentityDecision(True, "business_authorized")
