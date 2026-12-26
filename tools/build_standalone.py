"""Offline standalone packager and post-build purity auditor (R01).

Builds:
  - release/standalone-v<version>/MuvStudio-v<version>-source.zip
  - release/standalone-v<version>/MuvStudio-v<version>-win-x64.zip
  - release/standalone-v<version>/SHA256SUMS.txt
  - release/standalone-v<version>/manifest.json
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

EXPECTED_OCR_SHA256: dict[str, str] = {
    "det.onnx": "767e663dded50813dca0abc9a49859e345e0f74a48b387661188f096a9211d74",
    "rec.onnx": "da4815ea386ee8083be319da8d20e70f4fdb0b6404ba0d2da7f675831e1b37fa",
    "keys.txt": "28b2362ad4ab2dc38769aa72feb535e3a9ddb3fd2a7585a05920e6393b1dc7f7",
}

FORBIDDEN_NAME_TOKENS: tuple[str, ...] = (
    "maaframework.dll",
    "maafw",
    "maaagentbinary",
    "agent/main.py",
    "interface.json",
    "mfaavalonia",
    "config/settings.json",
    "appsettings.json",
)

FORBIDDEN_DIR_PREFIXES: tuple[str, ...] = (
    "screen/",
    "logs/",
    "debug/",
    "backup/",
)

SOURCE_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "requirements-standalone-py312.lock.txt",
    "README.md",
    "CHANGELOG.md",
    "docs/standalone-deps-lock.md",
    "docs/studio-design-spec.md",
    "tools/check_standalone.py",
    "tools/check_monitor_settings.py",
    "tools/measure_monitor.py",
    "tools/verify_a06_runtime.py",
    "tools/verify_package_acceptance.py",
    "tools/build_standalone.py",
    "tools/build_public.py",
    "tools/build_launcher_exe.py",
    "tools/run_soak_test.py",
    "LICENSE",
    "LICENSE-PaddleOCR.txt",
    "THIRD_PARTY.md",
)

SOURCE_DIRS: tuple[str, ...] = (
    "src/standalone",
    "tests/standalone",
    "tools/public",
)


def _atomic_copy_file(src: Path, dest: Path) -> None:
    """Copy a file to a sibling `.tmp` and atomically replace `dest`."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _collect_git_provenance(repo_root: Path | None = None) -> dict[str, Any]:
    """Collect reproducible source commit, dirty state, diff digest, lockfile digest, and build ID."""
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    commit = "unknown"
    dirty = False
    diff_sha = ""
    try:
        r_head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        if r_head.returncode == 0 and r_head.stdout.strip():
            commit = r_head.stdout.strip()
        r_st = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        if r_st.returncode == 0 and r_st.stdout.strip():
            dirty = True
            r_diff = subprocess.run(
                ["git", "diff", "HEAD"],
                cwd=str(root),
                capture_output=True,
                timeout=15,
                creationflags=CREATE_NO_WINDOW,
            )
            diff_bytes = (r_diff.stdout if r_diff.returncode == 0 else b"") + r_st.stdout.encode("utf-8")
            diff_sha = hashlib.sha256(diff_bytes).hexdigest()
    except (OSError, subprocess.SubprocessError):
        pass

    lock_path = root / "requirements-standalone-py312.lock.txt"
    lock_sha = _sha256_file(lock_path) if lock_path.is_file() else ""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    short = commit[:8] if commit != "unknown" else "nogit"
    suffix = "dirty" if dirty else "clean"
    build_id = f"{ts}-{short}-{suffix}"
    return {
        "source_commit": commit,
        "source_dirty": dirty,
        "source_diff_sha256": diff_sha,
        "lockfile_sha256": lock_sha,
        "build_id": build_id,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_version() -> str:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    if not m:
        raise RuntimeError("Could not parse version from pyproject.toml")
    return m.group(1)


def _should_skip_py_file(rel: Path) -> bool:
    parts_lower = {p.lower() for p in rel.parts}
    if "__pycache__" in parts_lower:
        return True
    if rel.suffix.lower() in {".pyc", ".pyo", ".pdb"}:
        return True
    return False


def _verify_ocr_assets(resource_dir: Path) -> dict[str, dict[str, object]]:
    ocr_dir = resource_dir / "model" / "ocr"
    meta: dict[str, dict[str, object]] = {}
    for name, expected in EXPECTED_OCR_SHA256.items():
        path = ocr_dir / name
        if not path.is_file():
            raise RuntimeError(f"Missing OCR asset: {path}")
        actual = _sha256_file(path)
        if actual != expected:
            raise RuntimeError(f"OCR asset SHA-256 mismatch for {name}: expected={expected} actual={actual}")
        meta[name] = {"sha256": actual, "size": path.stat().st_size}
    return meta


def _write_launchers(stage_root: Path) -> None:
    studio_bat = (
        "@echo off\r\n"
        "setlocal\r\n"
        "chcp 65001 >nul\r\n"
        "set PYTHONUTF8=1\r\n"
        "set PYTHONIOENCODING=utf-8\r\n"
        "\"%~dp0python\\python.exe\" -I -m standalone studio %*\r\n"
    )
    cli_bat = (
        "@echo off\r\n"
        "setlocal\r\n"
        "chcp 65001 >nul\r\n"
        "set PYTHONUTF8=1\r\n"
        "set PYTHONIOENCODING=utf-8\r\n"
        "\"%~dp0python\\python.exe\" -I -m standalone %*\r\n"
    )
    (stage_root / "MuvStudio.bat").write_text(studio_bat, encoding="utf-8", newline="")
    (stage_root / "MuvCLI.bat").write_text(cli_bat, encoding="utf-8", newline="")


def _write_readme(stage_root: Path, version: str) -> None:
    readme = rf"""# MuvStudio v{version} (Standalone Portable)

这是完全脱离 MaaFramework 与旧版界面运行的独立便携包（CPython 3.12.10 + 本地 PP-OCRv4 zh_cn ONNX + Liquid Glass Studio）。

## 快速开始
1. 完整解压到本地文件夹，双击 `MuvStudio.exe`。系统需要 Microsoft Edge WebView2 运行时。
2. 启动模拟器并开启 ADB 调试，在「设备与环境」中自动扫描或填写 adb.exe 的完整路径，点击「重新扫描」。
3. 选择在线设备以保存路径和设备序列号。点击「设备只读观察」检查连接，确认设备与游戏画面正确后再运行任务。
4. 可在设置中更改默认 ADB 路径和设备序列号。配置和运行记录保存在 `%LOCALAPPDATA%\muv-standalone`。

## 目录内容
- `python/`：独立嵌入版 Python 3.12.10 与锁定的离线依赖（不含旧版 `maafw` 或 `src/muv`）
- `resource/model/ocr/`：经过 SHA-256 校验的本地 OCR 模型资产
- `MuvStudio.bat`：启动 Liquid Glass 桌面工作台（需要系统 Microsoft Edge WebView2 Runtime）
- `MuvCLI.bat`：启动独立命令行（`--version`、`catalog --json`、`doctor --offline`、`replay --case HOME-02`）
- `manifest.json`：包版本、构建时间与文件摘要清单
- `requirements-standalone-py312.lock.txt`：依赖锁定记录
- `LICENSE` / `THIRD_PARTY.md`：许可证与第三方声明

## 常用自检命令
```bat
MuvCLI.bat --version
MuvCLI.bat catalog --json
MuvCLI.bat doctor --offline --resource-dir ".\resource" --json
MuvCLI.bat replay --case HOME-02
```
"""
    (stage_root / "README-standalone.md").write_text(readme, encoding="utf-8")


def _build_pure_wheel(out_dir: Path, version: str) -> Path:
    """Build a deterministic pure-Python wheel using stdlib only (no pip/network required)."""
    import base64

    pkg_src = REPO_ROOT / "src" / "standalone"
    dist_info = f"muv_standalone-{version}.dist-info"
    whl_path = out_dir / f"muv_standalone-{version}-py3-none-any.whl"
    metadata = (
        f"Metadata-Version: 2.1\n"
        f"Name: muv-standalone\n"
        f"Version: {version}\n"
        f"Summary: Standalone Muv-Luv Studio execution engine and UI\n"
    ).encode("utf-8")
    wheel_txt = (
        "Wheel-Version: 1.0\n"
        "Generator: build_standalone.py\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")
    entry_points = (
        "[console_scripts]\n"
        "muv-standalone = standalone.cli:main\n"
        "[gui_scripts]\n"
        "muv-studio = standalone.studio.app:main\n"
    ).encode("utf-8")

    records: list[str] = []

    def _rec(name: str, data: bytes) -> None:
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        records.append(f"{name},sha256={digest},{len(data)}")

    with zipfile.ZipFile(whl_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(p for p in pkg_src.rglob("*") if p.is_file()):
            rel = file_path.relative_to(pkg_src)
            if _should_skip_py_file(rel):
                continue
            arc = f"standalone/{rel.as_posix()}"
            data = file_path.read_bytes()
            zf.writestr(arc, data)
            _rec(arc, data)
        for name, data in (
            (f"{dist_info}/METADATA", metadata),
            (f"{dist_info}/WHEEL", wheel_txt),
            (f"{dist_info}/entry_points.txt", entry_points),
        ):
            zf.writestr(name, data)
            _rec(name, data)
        rec_name = f"{dist_info}/RECORD"
        records.append(f"{rec_name},,")
        zf.writestr(rec_name, ("\n".join(records) + "\n").encode("utf-8"))
    return whl_path


def _install_wheel_into_python(py_dir: Path, wheel_path: Path) -> None:
    sp_dir = py_dir / "Lib" / "site-packages"
    if not sp_dir.is_dir():
        raise RuntimeError(f"Expected site-packages directory missing: {sp_dir}")
    # Remove any previous standalone package files in the staged copy only
    old_pkg = sp_dir / "standalone"
    if old_pkg.exists():
        shutil.rmtree(old_pkg)
    for info in sp_dir.glob("muv_standalone-*.dist-info"):
        shutil.rmtree(info)
    for pth in sp_dir.glob("muv_standalone-*.pth"):
        pth.unlink()
    # Extract wheel directly into site-packages (pure Python wheel, zero subprocess quirks)
    with zipfile.ZipFile(wheel_path, "r") as zf:
        zf.extractall(sp_dir)


def _zip_directory(src_dir: Path, zip_path: Path, arc_prefix: str = "") -> int:
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(p for p in src_dir.rglob("*") if p.is_file()):
            rel = file_path.relative_to(src_dir)
            if _should_skip_py_file(rel):
                continue
            arcname = f"{arc_prefix}{rel.as_posix()}"
            zf.write(file_path, arcname)
            count += 1
    return count


def _build_source_zip(zip_path: Path) -> int:
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel_str in SOURCE_FILES:
            full = REPO_ROOT / rel_str
            if not full.is_file():
                raise RuntimeError(f"Required source file missing: {full}")
            zf.write(full, rel_str)
            count += 1
        for rel_dir in SOURCE_DIRS:
            base = REPO_ROOT / rel_dir
            if not base.is_dir():
                raise RuntimeError(f"Required source dir missing: {base}")
            for file_path in sorted(p for p in base.rglob("*") if p.is_file()):
                rel = file_path.relative_to(REPO_ROOT)
                if _should_skip_py_file(rel):
                    continue
                zf.write(file_path, rel.as_posix())
                count += 1
    return count


def _audit_zip(zip_path: Path, forbidden_paths: list[str], *, check_text_paths: bool) -> list[str]:
    violations: list[str] = []
    lower_forbidden = [p.lower() for p in forbidden_paths if p]

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            low = name.lower()

            if low.endswith(".pdb"):
                violations.append(f"{zip_path.name}: forbidden PDB file: {name}")
            if "__pycache__/" in low or low.endswith(".pyc") or low.endswith(".pyo"):
                violations.append(f"{zip_path.name}: forbidden cache/bytecode: {name}")
            for token in FORBIDDEN_NAME_TOKENS:
                if token in low:
                    violations.append(f"{zip_path.name}: forbidden legacy artifact ({token}): {name}")
            # Strip optional single top-level folder (e.g. MuvStudio/) before prefix check
            inner = low.split("/", 1)[1] if "/" in low and not check_text_paths else low
            for prefix in FORBIDDEN_DIR_PREFIXES:
                if inner.startswith(prefix) or low.startswith(prefix):
                    # Allow standalone/studio/ etc.; only flag root-level legacy dirs
                    violations.append(f"{zip_path.name}: forbidden directory ({prefix}): {name}")

            # Check dev-machine absolute paths inside our text files (skip third-party site-packages)
            is_our_text = (
                name.endswith((".bat", ".md", ".txt", ".json", ".toml"))
                and "/python/lib/site-packages/" not in low
                and not low.startswith("python/lib/site-packages/")
            )
            if check_text_paths and name.endswith(".py"):
                is_our_text = True
            if is_our_text and info.file_size <= 512 * 1024:
                try:
                    text = zf.read(info).decode("utf-8", errors="ignore").lower()
                except Exception:
                    continue
                for needle in lower_forbidden:
                    if needle in text:
                        violations.append(f"{zip_path.name}: dev path leak ({needle}) in {name}")
    return violations


def build_release(
    *,
    py312_dir: Path,
    resource_dir: Path,
    wheel_path: Path | None,
    out_dir: Path | None,
) -> dict[str, object]:
    version = _read_version()
    target_out = (REPO_ROOT / "release" / f"standalone-v{version}") if out_dir is None else Path(out_dir)

    if not (py312_dir / "python.exe").is_file():
        raise RuntimeError(f"CPython 3.12 runtime not found at: {py312_dir}")

    ocr_meta = _verify_ocr_assets(resource_dir)
    exe_src = REPO_ROOT / "MuvStudio.exe"
    if not exe_src.is_file():
        raise RuntimeError(f"Required native launcher missing: {exe_src}")
    build_time = datetime.now(timezone.utc).isoformat()

    with tempfile.TemporaryDirectory(prefix="muv_pkg_") as tmp:
        tmp_path = Path(tmp)
        stage_out = tmp_path / "release_stage"
        stage_out.mkdir(parents=True, exist_ok=True)

        # Build pure-Python wheel cleanly (works offline even when embeddable Python lacks pip)
        if wheel_path is None:
            wdir = tmp_path / "wheel"
            wdir.mkdir()
            built_wheel = _build_pure_wheel(wdir, version)
        else:
            built_wheel = Path(wheel_path)
            if not built_wheel.is_file():
                raise RuntimeError(f"Wheel not found: {built_wheel}")

        # 1. Source zip (staged until audit passes)
        source_zip_name = f"MuvStudio-v{version}-source.zip"
        source_zip_path = stage_out / source_zip_name
        source_count = _build_source_zip(source_zip_path)

        # 2. Portable win-x64 staging directory
        stage_root = tmp_path / "MuvStudio"
        stage_root.mkdir()
        stage_py = stage_root / "python"
        shutil.copytree(
            py312_dir,
            stage_py,
            ignore=shutil.ignore_patterns("__pycache__", "sitecustomize.py", "*.pyc", "*.pyo", "*.pdb"),
        )
        _install_wheel_into_python(stage_py, built_wheel)

        # Copy verified OCR model assets + all game image/avatar templates + icon
        stage_ocr = stage_root / "resource" / "model" / "ocr"
        stage_ocr.mkdir(parents=True, exist_ok=True)
        for name in EXPECTED_OCR_SHA256:
            shutil.copy2(resource_dir / "model" / "ocr" / name, stage_ocr / name)
        img_src = resource_dir / "image"
        if img_src.is_dir():
            shutil.copytree(img_src, stage_root / "resource" / "image", dirs_exist_ok=True)
        avatars_src = resource_dir / "date_avatars"
        if avatars_src.is_dir():
            shutil.copytree(avatars_src, stage_root / "resource" / "date_avatars", dirs_exist_ok=True)
        icon_src = resource_dir / "ui" / "app_icon.ico"
        if icon_src.is_file():
            stage_ui = stage_root / "resource" / "ui"
            stage_ui.mkdir(parents=True, exist_ok=True)
            shutil.copy2(icon_src, stage_ui / "app_icon.ico")
        shutil.copy2(exe_src, stage_root / "MuvStudio.exe")

        _write_launchers(stage_root)
        _write_readme(stage_root, version)
        for fname in ("LICENSE", "LICENSE-PaddleOCR.txt", "THIRD_PARTY.md", "requirements-standalone-py312.lock.txt"):
            shutil.copy2(REPO_ROOT / fname, stage_root / fname)

        inner_manifest = {
            "product": "MuvStudio",
            "version": version,
            "built_at_utc": build_time,
            "runtime": "CPython 3.12.10",
            "ocr_assets": ocr_meta,
            "maa_free": True,
        }
        (stage_root / "manifest.json").write_text(
            json.dumps(inner_manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        win_zip_name = f"MuvStudio-v{version}-win-x64.zip"
        win_zip_path = stage_out / win_zip_name
        win_count = _zip_directory(stage_root, win_zip_path, arc_prefix="MuvStudio/")

        # Audit both archives BEFORE replacing target_out (R01: preserve old release on failure!)
        forbidden_paths = [
            str(REPO_ROOT),
            REPO_ROOT.as_posix(),
            str(py312_dir),
            py312_dir.as_posix(),
            str(Path.home()),
            Path.home().as_posix(),
        ]
        violations: list[str] = []
        violations.extend(_audit_zip(source_zip_path, forbidden_paths, check_text_paths=True))
        violations.extend(_audit_zip(win_zip_path, forbidden_paths, check_text_paths=False))
        if violations:
            for v in violations:
                print(f"AUDIT FAIL: {v}", file=sys.stderr)
            raise SystemExit(1)

        source_sha = _sha256_file(source_zip_path)
        win_sha = _sha256_file(win_zip_path)

        sums_lines = [
            f"{source_sha}  {source_zip_name}",
            f"{win_sha}  {win_zip_name}",
        ]
        (stage_out / "SHA256SUMS.txt").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

        provenance = _collect_git_provenance(REPO_ROOT)
        outer_manifest = {
            "product": "MuvStudio",
            "channel": "standalone",
            "version": version,
            "built_at_utc": build_time,
            "maa_free": True,
            "audit_passed": True,
            **provenance,
            "archives": {
                source_zip_name: {
                    "sha256": source_sha,
                    "size": source_zip_path.stat().st_size,
                    "entries": source_count,
                },
                win_zip_name: {
                    "sha256": win_sha,
                    "size": win_zip_path.stat().st_size,
                    "entries": win_count,
                },
            },
            "ocr_assets": ocr_meta,
        }
        (stage_out / "manifest.json").write_text(
            json.dumps(outer_manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # Write immutable build directory first, verify SHA-256, then atomically replace top-level pointers
        immutable_dir = target_out / "builds" / str(provenance["build_id"])
        immutable_dir.mkdir(parents=True, exist_ok=True)
        for item in stage_out.iterdir():
            _atomic_copy_file(item, immutable_dir / item.name)
        if _sha256_file(immutable_dir / source_zip_name) != source_sha or _sha256_file(immutable_dir / win_zip_name) != win_sha:
            raise RuntimeError("Immutable build archive SHA-256 verification failed")

        target_out.mkdir(parents=True, exist_ok=True)
        for item in stage_out.iterdir():
            _atomic_copy_file(item, target_out / item.name)
    return outer_manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone MuvStudio release archives")
    parser.add_argument("--py312-dir", required=True, help="Path to clean CPython 3.12 runtime directory")
    parser.add_argument("--resource-dir", default=str(REPO_ROOT / "resource"), help="Path to resource directory with OCR models")
    parser.add_argument("--wheel", default="", help="Optional prebuilt muv_standalone wheel path")
    parser.add_argument("--out-dir", default="", help="Optional output directory")
    args = parser.parse_args()

    manifest = build_release(
        py312_dir=Path(args.py312_dir),
        resource_dir=Path(args.resource_dir),
        wheel_path=Path(args.wheel) if args.wheel else None,
        out_dir=Path(args.out_dir) if args.out_dir else None,
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
