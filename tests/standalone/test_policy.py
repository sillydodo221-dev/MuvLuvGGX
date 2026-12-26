"""Tests for K04 separate device, region, and account identity policy."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.engine.policy import (
    IdentityGuard,
    PermissionPhase,
    sanitize_identity_log,
    verify_region_exact,
)


class PolicyTests(unittest.TestCase):
    def test_exact_region_matching_and_log_sanitization(self) -> None:
        self.assertTrue(verify_region_exact("server", "A", "server", "A"))
        self.assertFalse(verify_region_exact("server", "A2", "server", "A"))
        self.assertFalse(verify_region_exact("world", "世界01-02", "world", "世界01-01"))
        redacted = sanitize_identity_log("user=alice@example.com password=secret123 token=abc")
        self.assertNotIn("alice@example.com", redacted)
        self.assertNotIn("secret123", redacted)
        self.assertNotIn("abc", redacted)

    def test_home_alone_does_not_authorize_business_and_reconnect_invalidates_token(self) -> None:
        g = IdentityGuard(
            session_id="s1",
            bound_serial="DEV-A",
            target_region_kind="server",
            target_region_name="Asia",
        )
        gen1 = g.state.generation

        # Launch navigation allowed even before identity confirmed
        self.assertTrue(g.check_permission(PermissionPhase.LAUNCH_NAV, current_serial="DEV-A", token_gen=gen1).allowed)

        # Region mismatch (Asia2 != Asia) blocks business
        self.assertFalse(g.verify_region("server", "Asia2", frame_id=1, token_gen=gen1))
        self.assertFalse(g.check_permission(PermissionPhase.BUSINESS, current_serial="DEV-A", token_gen=gen1).allowed)

        # Region matched, but only on home screen without operator confirmation -> still blocked!
        self.assertTrue(g.verify_region("server", "Asia", frame_id=2, token_gen=gen1))
        d = g.check_permission(PermissionPhase.BUSINESS, current_serial="DEV-A", token_gen=gen1, on_home_screen=True)
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason, "home_only_not_account_verified")

        # Operator confirms -> business allowed
        self.assertTrue(g.confirm_operator_identity(serial="DEV-A", token_gen=gen1))
        self.assertTrue(g.check_permission(PermissionPhase.BUSINESS, current_serial="DEV-A", token_gen=gen1).allowed)

        # Device mismatch -> blocked
        self.assertFalse(g.check_permission(PermissionPhase.BUSINESS, current_serial="DEV-B", token_gen=gen1).allowed)

        # Reconnect invalidates old generation token
        g.on_reconnect("DEV-A")
        self.assertFalse(g.check_permission(PermissionPhase.BUSINESS, current_serial="DEV-A", token_gen=gen1).allowed)
        gen2 = g.state.generation
        self.assertGreater(gen2, gen1)
        self.assertFalse(g.check_permission(PermissionPhase.BUSINESS, current_serial="DEV-A", token_gen=gen2).allowed)

        # Login form blocks operator confirmation
        g.observe_login_form(True)
        self.assertFalse(g.confirm_operator_identity(serial="DEV-A", token_gen=g.state.generation))


if __name__ == "__main__":
    unittest.main(verbosity=2)
