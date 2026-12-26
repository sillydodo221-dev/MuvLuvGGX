"""Tests for page_reader, BusinessLogStore, VM binding, and zero-double-tap IPC (F01-F05, L06, S02)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from standalone.adapters.adb import BoundDevice
from standalone.adapters.capture import MuMuIpcCapturer, verify_mumu_vm_binding
from standalone.adapters.live_driver import make_fast_tap_callback
from standalone.business_log import BusinessLogStore
from standalone.engine.dispatch import WriteIntent
from standalone.games.ggx.pages.page_reader import read_page_snapshot
from standalone.games.ggx.shared.task_base import TaskFrame


class _UnknownIpc(MuMuIpcCapturer):
    def __init__(self) -> None:
        super().__init__(Path("."), vm_index=0)
        self.calls = 0

    def tap_status(self, x: int, y: int) -> str:
        self.calls += 1
        return "SENT_UNKNOWN"


class PageLogAndSafetyTests(unittest.TestCase):
    def test_page_reader_masks_sensitive_and_keeps_occluded_null(self) -> None:
        f_sens = TaskFrame(1, page_tag="login_form", texts=("账号登录", "请输入密码"))
        s_sens = read_page_snapshot(f_sens, task_hint="launch")
        self.assertEqual(s_sens.state, "sensitive")
        self.assertEqual(s_sens.evidence_texts, ())

        f_occ = TaskFrame(2, page_tag="sim_prep", texts=("剩余次数",), extra={"remaining": None})
        s_occ = read_page_snapshot(f_occ, task_hint="sim")
        self.assertIn("remaining_occluded", s_occ.missing_signals)
        rem_field = next(f for f in s_occ.fields if f.key == "sim_remaining")
        self.assertFalse(rem_field.available)
        self.assertIsNone(rem_field.value)

    def test_business_log_redaction_and_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BusinessLogStore(Path(tmp))
            store.append({"v": 1, "run_id": "r1", "seq": 1, "type": "field_changed", "field": "ore", "value": 706, "password": "secret!", "token": "abc"})
            store.append({"v": 1, "run_id": "r1", "seq": 2, "type": "verified", "status": "SUCCESS", "reason": "ok"})
            q = store.query(run_id="r1", limit=1, offset=0)
            self.assertEqual(q["total"], 2)
            self.assertTrue(q["has_more"])
            q2 = store.query(run_id="r1", limit=10, offset=0)
            blob = str(q2["items"])
            self.assertNotIn("secret!", blob)
            self.assertNotIn("password", blob)

    def test_mumu_vm_binding_and_no_double_tap_on_sent_unknown(self) -> None:
        b0 = BoundDevice(adb_path=Path("adb.exe"), serial="127.0.0.1:16384", state="device", model="", session_id="s0")
        ok0, _ = verify_mumu_vm_binding(b0, 0)
        self.assertTrue(ok0)
        ok_bad, reason = verify_mumu_vm_binding(b0, 1)
        self.assertFalse(ok_bad)
        self.assertIn("mismatch", reason)

        # make_fast_tap_callback MUST return False without calling adb when IPC reports SENT_UNKNOWN
        ipc = _UnknownIpc()
        cb = make_fast_tap_callback(b0, mumu_ipc=ipc)
        intent = WriteIntent("tap", 100, 100, "test", "pilot_return_home", 1, 1, "127.0.0.1:16384")
        self.assertFalse(cb(intent))
        self.assertEqual(ipc.calls, 1)


if __name__ == "__main__":
    unittest.main()
