"""Tests for R02 standalone updater safety checks and rollback."""

from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest
import zipfile

from standalone.adapters.ledger import LedgerStore
from standalone.updater import (
    UpdateError,
    UpdateRejectedError,
    select_release_asset,
    stage_and_apply_update,
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_valid_zip(path: Path, *, marker: str = "v2", prefix: str = "MuvStudio/", extra_entry: tuple[str, bytes] | None = None) -> str:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}python/python.exe", b"stub-python")
        zf.writestr(f"{prefix}MuvStudio.bat", b"@echo off\n")
        zf.writestr(f"{prefix}manifest.json", f'{{"version": "{marker}"}}'.encode("utf-8"))
        if extra_entry is not None:
            zf.writestr(extra_entry[0], extra_entry[1])
    return _sha256(path)


class ReleaseUpdaterTests(unittest.TestCase):
    def test_select_release_asset_rejects_wrong_product_and_downgrade(self) -> None:
        # Only legacy product -> rejected
        with self.assertRaises(UpdateRejectedError):
            select_release_asset(
                [{"name": "MuvLuvGGX-v9.9.9-win-x64.zip"}],
                current_version="0.2.0a1",
            )
        # Same version or downgrade -> rejected
        with self.assertRaises(UpdateRejectedError):
            select_release_asset(
                [
                    {"name": "MuvStudio-v0.1.9-win-x64.zip"},
                    {"name": "MuvStudio-v0.2.0a1-win-x64.zip"},
                ],
                current_version="0.2.0a1",
            )
        # Valid newer asset selected over legacy & older
        chosen = select_release_asset(
            [
                {"name": "MuvLuvGGX-v9.9.9-win-x64.zip"},
                {"name": "MuvStudio-v0.2.0a1-win-x64.zip"},
                {"name": "MuvStudio-v0.2.0b1-win-x64.zip"},
                {"name": "MuvStudio-v0.2.0-win-x64.zip"},
            ],
            current_version="0.2.0a1",
        )
        self.assertEqual(chosen.name, "MuvStudio-v0.2.0-win-x64.zip")
        self.assertEqual(chosen.version, "0.2.0")

    def test_rejects_bad_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zpath = root / "MuvStudio-v0.2.0-win-x64.zip"
            _make_valid_zip(zpath)
            with self.assertRaises(UpdateRejectedError):
                stage_and_apply_update(
                    zpath,
                    expected_sha256="0" * 64,
                    install_parent=root,
                    current_dir=root / "MuvStudio",
                )

    def test_rejects_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zpath = root / "evil.zip"
            sha = _make_valid_zip(zpath, extra_entry=("../escape.txt", b"boom"))
            with self.assertRaises(UpdateRejectedError):
                stage_and_apply_update(
                    zpath,
                    expected_sha256=sha,
                    install_parent=root,
                    current_dir=root / "MuvStudio",
                )
            self.assertFalse((root / "escape.txt").exists())

    def test_rejects_when_pending_ledger_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "ledger-live.sqlite3"
            with LedgerStore(db, mode="live") as store:
                store.begin_pending(
                    operation_id="op_pending_1",
                    run_id="r1",
                    item_id="i1",
                    anon_account_id="acct",
                    region="jp",
                    serial="DEV-A",
                    task_kind="dig",
                    target="stage_1",
                    period_key="2026-12-19",
                )
            zpath = root / "MuvStudio-v0.2.0-win-x64.zip"
            sha = _make_valid_zip(zpath)
            with self.assertRaises(UpdateRejectedError):
                stage_and_apply_update(
                    zpath,
                    expected_sha256=sha,
                    install_parent=root,
                    current_dir=root / "MuvStudio",
                    ledger_path=db,
                )

    def test_rollback_keeps_original_dir_on_switch_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "MuvStudio"
            current.mkdir()
            (current / "manifest.json").write_text('{"version": "v1"}', encoding="utf-8")

            zpath = root / "MuvStudio-v0.2.0-win-x64.zip"
            sha = _make_valid_zip(zpath, marker="v2")

            def _failing_switcher(_cur: Path, _stage: Path, _bak: Path) -> None:
                raise OSError("simulated switch failure")

            with self.assertRaises(UpdateError):
                stage_and_apply_update(
                    zpath,
                    expected_sha256=sha,
                    install_parent=root,
                    current_dir=current,
                    switcher=_failing_switcher,
                )
            self.assertEqual((current / "manifest.json").read_text(encoding="utf-8"), '{"version": "v1"}')

    def test_successful_side_by_side_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root / "MuvStudio"
            current.mkdir()
            (current / "manifest.json").write_text('{"version": "v1"}', encoding="utf-8")

            zpath = root / "MuvStudio-v0.2.0-win-x64.zip"
            sha = _make_valid_zip(zpath, marker="v2")
            res = stage_and_apply_update(
                zpath,
                expected_sha256=sha,
                install_parent=root,
                current_dir=current,
            )
            self.assertTrue(res.ok)
            self.assertEqual((current / "manifest.json").read_text(encoding="utf-8"), '{"version": "v2"}')
            self.assertTrue(Path(res.backup_dir).is_dir())
            self.assertEqual((Path(res.backup_dir) / "manifest.json").read_text(encoding="utf-8"), '{"version": "v1"}')


if __name__ == "__main__":
    unittest.main()
