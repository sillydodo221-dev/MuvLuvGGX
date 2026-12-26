"""Independent product updater with strict package naming, SHA-256, and atomic rollback (R02/T14).

Note: This module is standalone-module-verified and is NOT yet auto-triggered from a formal
UI/CLI update entry point.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import time
from typing import Any, Callable, Sequence
import zipfile

from .adapters.device_lock import UserWriterLock, WriterLockError
from .adapters.ledger import CorruptLedgerError, LedgerError, LedgerStore, default_ledger_path

PRODUCT_ASSET_RE = re.compile(r"^MuvStudio-v([0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?)-win-x64\.zip$")
_VERSION_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)(?:(a|b|rc)([0-9]+))?$")
REQUIRED_ARCHIVE_FILES: tuple[str, ...] = (
    "python/python.exe",
    "MuvStudio.bat",
    "manifest.json",
)


class UpdateError(Exception):
    """Base error for standalone update verification and switching."""


class UpdateRejectedError(UpdateError):
    """Raised when a candidate release asset or archive violates safety rules."""


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    version: str
    url: str = ""
    sha256: str = ""


@dataclass(frozen=True)
class UpdateResult:
    ok: bool
    stage_dir: str
    current_dir: str
    backup_dir: str
    sha256: str
    files_extracted: int


def parse_version_key(version: str) -> tuple[int, int, int, int, int]:
    """Parse semver + PEP 440 prerelease tag into a sortable tuple."""
    clean = version.strip().lstrip("vV")
    m = _VERSION_RE.match(clean)
    if not m:
        raise UpdateRejectedError(f"非法版本号格式: {version}")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_tag = m.group(4) or ""
    pre_num = int(m.group(5)) if m.group(5) is not None else 0
    tag_rank = {"a": 0, "b": 1, "rc": 2, "": 3}[pre_tag]
    return (major, minor, patch, tag_rank, pre_num)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def select_release_asset(assets: Sequence[dict[str, Any]], *, current_version: str) -> ReleaseAsset:
    """Select the newest strictly newer `MuvStudio-v<version>-win-x64.zip` asset.

    Never selects legacy `MuvLuvGGX-v*` or other products, and rejects downgrades/same-version.
    """
    current_key = parse_version_key(current_version)
    candidates: list[tuple[tuple[int, int, int, int, int], ReleaseAsset]] = []
    saw_matching_product = False

    for raw in assets:
        name = str(raw.get("name", "")).strip()
        m = PRODUCT_ASSET_RE.match(name)
        if not m:
            continue
        saw_matching_product = True
        ver = m.group(1)
        ver_key = parse_version_key(ver)
        if ver_key <= current_key:
            continue
        candidates.append(
            (
                ver_key,
                ReleaseAsset(
                    name=name,
                    version=ver,
                    url=str(raw.get("browser_download_url") or raw.get("url") or ""),
                    sha256=str(raw.get("sha256") or "").strip().lower(),
                ),
            )
        )

    if not candidates:
        if saw_matching_product:
            raise UpdateRejectedError(f"未发现高于当前版本 {current_version} 的 MuvStudio 更新包（拒绝降级/同版本覆盖）")
        raise UpdateRejectedError("未发现符合命名规范的 MuvStudio-v<version>-win-x64.zip 更新包（拒绝混选旧产品）")

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _validate_member_path(member_name: str) -> PurePosixPath:
    if "\x00" in member_name:
        raise UpdateRejectedError(f"压缩包包含空字节路径: {member_name!r}")
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise UpdateRejectedError(f"压缩包包含绝对路径，已拒绝: {member_name}")
    posix = PurePosixPath(normalized)
    if ".." in posix.parts:
        raise UpdateRejectedError(f"压缩包包含路径穿越片段 '..'，已拒绝: {member_name}")
    return posix


def _detect_archive_prefix(file_paths: set[str]) -> str:
    if all(req in file_paths for req in REQUIRED_ARCHIVE_FILES):
        return ""
    top_dirs = {p.split("/", 1)[0] for p in file_paths if "/" in p}
    if len(top_dirs) == 1:
        prefix = next(iter(top_dirs)) + "/"
        if all((prefix + req) in file_paths for req in REQUIRED_ARCHIVE_FILES):
            return prefix
    missing = [req for req in REQUIRED_ARCHIVE_FILES if req not in file_paths]
    raise UpdateRejectedError(f"更新包缺少必要文件: {', '.join(missing)}")


def _assert_no_pending_ledger(ledger_path: Path | None) -> None:
    target = default_ledger_path("live") if ledger_path is None else Path(ledger_path)
    if not target.is_file():
        return
    try:
        with LedgerStore(target, mode="live", read_only=True) as store:
            pending = store.list_pending()
            if pending:
                ids = ", ".join(r.operation_id for r in pending[:5])
                raise UpdateRejectedError(f"存在 {len(pending)} 条待核实账本记录（{ids}），禁止更新")
    except (CorruptLedgerError, LedgerError) as exc:
        raise UpdateRejectedError(f"账本异常，已阻断更新: {exc}") from exc


def recover_interrupted_switch(install_parent: Path, current_name: str) -> dict[str, Any]:
    """Recover from an interrupted side-by-side switch where `current` was moved to `.bak-*`."""
    parent = Path(install_parent).resolve()
    current = parent / current_name
    if current.exists():
        return {"recovered": False, "action": "current_present", "current_dir": str(current), "backup_dir": ""}
    prefix = f"{current_name}.bak-"
    backups = sorted(
        (p for p in parent.iterdir() if p.is_dir() and p.name.startswith(prefix)),
        key=lambda p: p.name,
        reverse=True,
    ) if parent.is_dir() else []
    if not backups:
        return {"recovered": False, "action": "no_backup", "current_dir": str(current), "backup_dir": ""}
    chosen = backups[0]
    os.replace(chosen, current)
    return {
        "recovered": True,
        "action": "restored_backup",
        "current_dir": str(current),
        "backup_dir": str(chosen),
    }


def stage_and_apply_update(
    zip_path: Path,
    *,
    expected_sha256: str,
    install_parent: Path,
    current_dir: Path,
    ledger_path: Path | None = None,
    lock_path: Path | None = None,
    is_running_check: Callable[[], bool] | None = None,
    switcher: Callable[[Path, Path, Path], None] | None = None,
) -> UpdateResult:
    """Verify, stage side-by-side, and atomically switch to the new standalone package."""
    lock = UserWriterLock(lock_path)
    try:
        lock.acquire(session_id="updater", generation=0, serial="updater", adb_path="updater")
    except WriterLockError as exc:
        raise UpdateRejectedError(f"全局写锁已被占用（可能正在运行实跑任务），禁止更新: {exc}") from exc
    try:
        if is_running_check is not None and is_running_check():
            raise UpdateRejectedError("任务正在运行中，禁止执行更新")
        _assert_no_pending_ledger(ledger_path)

        archive = Path(zip_path)
        if not archive.is_file():
            raise UpdateRejectedError(f"更新包不存在: {archive}")

        expected = expected_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise UpdateRejectedError("expected_sha256 必须是 64 位十六进制 SHA-256 摘要")

        actual_sha = _sha256_file(archive).lower()
        if actual_sha != expected:
            raise UpdateRejectedError(f"更新包 SHA-256 不匹配: expected={expected}, actual={actual_sha}")

        parent = Path(install_parent).resolve()
        current = Path(current_dir).resolve()
        parent.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d%H%M%S")
        stage_dir = parent / f".stage-{current.name}-{ts}"
        backup_dir = parent / f"{current.name}.bak-{ts}"

        try:
            with zipfile.ZipFile(archive, "r") as zf:
                infos = zf.infolist()
                valid_entries: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
                file_paths: set[str] = set()
                for info in infos:
                    # Reject Unix symlinks
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == 0o120000:
                        raise UpdateRejectedError(f"更新包包含符号链接，已拒绝: {info.filename}")
                    rel = _validate_member_path(info.filename)
                    if info.is_dir():
                        continue
                    rel_str = rel.as_posix()
                    file_paths.add(rel_str)
                    valid_entries.append((info, rel))

                prefix = _detect_archive_prefix(file_paths)
                if stage_dir.exists():
                    shutil.rmtree(stage_dir)
                stage_dir.mkdir(parents=True, exist_ok=True)

                stage_root = stage_dir.resolve()
                extracted = 0
                for info, rel in valid_entries:
                    rel_str = rel.as_posix()
                    if prefix and not rel_str.startswith(prefix):
                        continue
                    stripped = rel_str[len(prefix):] if prefix else rel_str
                    if not stripped:
                        continue
                    dest = (stage_root / stripped).resolve()
                    try:
                        dest.relative_to(stage_root)
                    except ValueError as exc:
                        raise UpdateRejectedError(f"解压目标越界，已拒绝: {info.filename}") from exc
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src, dest.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted += 1
        except zipfile.BadZipFile as exc:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            raise UpdateRejectedError(f"更新包不是有效的 ZIP 文件: {exc}") from exc
        except Exception:
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            raise

        # Atomic side-by-side switch with rollback on failure
        moved_old = False
        try:
            if switcher is not None:
                switcher(current, stage_dir, backup_dir)
            else:
                if current.exists():
                    os.replace(current, backup_dir)
                    moved_old = True
                os.replace(stage_dir, current)
        except Exception as exc:
            # Roll back: restore original directory if we moved it aside
            if moved_old and backup_dir.exists() and not current.exists():
                try:
                    os.replace(backup_dir, current)
                except OSError:
                    pass
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            raise UpdateError(f"版本切换失败，已保留原目录回滚: {exc}") from exc

        return UpdateResult(
            ok=True,
            stage_dir=str(stage_dir),
            current_dir=str(current),
            backup_dir=str(backup_dir) if backup_dir.exists() else "",
            sha256=actual_sha,
            files_extracted=extracted,
        )
    finally:
        lock.release()
