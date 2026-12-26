"""Post-build standalone package acceptance verifier (T13).

Verifies SHA-256 BEFORE extracting, audits ZIP purity (zero game images, avatars,
SQLite DBs, logs, or build-machine paths), extracts into a temp directory containing
both Chinese characters and spaces (`验收 测试`), and runs offline smoke checks from
the extracted runtime only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile
from typing import Any

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    "/date_avatars/",
    "/resource/image/",
    "/screen/",
    "/profiles/",
    "/logs/",
    "/settings.json",
)
FORBIDDEN_SUFFIXES: tuple[str, ...] = (
    ".sqlite3",
    ".db",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".log",
    ".pem.key",
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_expected_sha256(sums_path: Path, archive_name: str) -> str:
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and Path(parts[-1]).name == archive_name:
            return parts[0].lower()
    raise ValueError(f"未在 {sums_path} 中找到 {archive_name} 的 SHA-256 记录")


def audit_zip_purity(zip_path: Path, *, forbidden_host_paths: tuple[Path, ...] = ()) -> list[str]:
    violations: list[str] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            violations.append(f"corrupt_zip_member:{bad}")
        for name in zf.namelist():
            low = name.replace("\\", "/").lower()
            if any(tok in low for tok in FORBIDDEN_PATH_TOKENS):
                violations.append(f"forbidden_path:{name}")
            if low.endswith(FORBIDDEN_SUFFIXES):
                violations.append(f"forbidden_ext:{name}")
            if forbidden_host_paths and low.endswith((".py", ".json", ".js", ".html", ".css", ".md", ".txt", ".bat", ".pth")):
                raw = zf.read(name).lower()
                for hp in forbidden_host_paths:
                    for variant in (str(hp), hp.as_posix(), str(hp).replace("\\", "\\\\")):
                        if variant and variant.lower().encode("utf-8") in raw:
                            violations.append(f"host_path_leak:{name}")
                            break
    return violations


def _locate_extracted_root(extract_base: Path) -> Path:
    if (extract_base / "python" / "python.exe").is_file():
        return extract_base
    for child in extract_base.iterdir():
        if child.is_dir() and (child / "python" / "python.exe").is_file():
            return child
    raise RuntimeError(f"解压目录中未找到 python/python.exe: {extract_base}")


def verify_package(
    zip_path: Path,
    *,
    expected_sha256: str = "",
    sha256sums_path: Path | None = None,
    report_path: Path | None = None,
    forbidden_host_paths: tuple[Path, ...] = (),
    run_runtime_checks: bool = True,
) -> dict[str, Any]:
    archive = Path(zip_path).resolve()
    if not archive.is_file():
        raise FileNotFoundError(f"安装包不存在: {archive}")
    expected = expected_sha256.strip().lower()
    if not expected and sha256sums_path is not None:
        expected = parse_expected_sha256(Path(sha256sums_path), archive.name)
    actual = sha256_file(archive).lower()
    if not expected:
        raise ValueError("必须提供 expected_sha256 或 sha256sums_path")
    if actual != expected:
        raise ValueError(f"SHA-256 校验失败: expected={expected}, actual={actual}")

    violations = audit_zip_purity(archive, forbidden_host_paths=forbidden_host_paths)
    report: dict[str, Any] = {
        "ok": len(violations) == 0,
        "archive": archive.name,
        "sha256": actual,
        "expected_sha256": expected,
        "purity_violations": violations,
        "runtime_checks": None,
    }
    if violations:
        if report_path is not None:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    if run_runtime_checks:
        with tempfile.TemporaryDirectory(prefix="muv_") as td:
            extract_dir = Path(td) / "验收 测试"
            extract_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive, "r") as zf:
                zf.extractall(extract_dir)
            pkg_root = _locate_extracted_root(extract_dir)
            py_exe = pkg_root / "python" / "python.exe"
            probe = (
                "import json, standalone; "
                "from standalone.games.ggx.catalog import GGX_CATALOG; "
                "print(json.dumps({'version': standalone.__version__, 'file': standalone.__file__, 'tasks': len(GGX_CATALOG.tasks)}))"
            )
            r_ver = subprocess.run(
                [str(py_exe), "-I", "-B", "-c", probe],
                cwd=str(pkg_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=CREATE_NO_WINDOW,
            )
            if r_ver.returncode != 0:
                raise RuntimeError(f"解压副本版本检查失败: {r_ver.stderr.strip()}")
            ver_info = json.loads(r_ver.stdout.strip().splitlines()[-1])
            if ver_info.get("tasks") != 14:
                raise RuntimeError(f"期望 14 项目录，实际: {ver_info}")

            r_doc = subprocess.run(
                [str(py_exe), "-I", "-B", "-m", "standalone", "doctor", "--offline", "--resource-dir", str(pkg_root / "resource"), "--json"],
                cwd=str(pkg_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=CREATE_NO_WINDOW,
            )
            if r_doc.returncode != 0:
                raise RuntimeError(f"解压副本离线自检失败: {r_doc.stderr.strip() or r_doc.stdout.strip()}")

            r_rep = subprocess.run(
                [str(py_exe), "-I", "-B", "-m", "standalone", "replay", "--case", "HOME-02", "--json"],
                cwd=str(pkg_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=CREATE_NO_WINDOW,
            )
            if r_rep.returncode != 0:
                raise RuntimeError(f"解压副本 HOME-02 回放失败: {r_rep.stderr.strip() or r_rep.stdout.strip()}")

            report["runtime_checks"] = {
                "extract_dir_has_cjk_and_space": True,
                "version": ver_info["version"],
                "module_file": ver_info["file"],
                "task_count": ver_info["tasks"],
                "doctor_offline_ok": True,
                "home_02_replay_ok": True,
            }

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify standalone package SHA-256, purity, and offline acceptance")
    parser.add_argument("--zip", type=Path, required=True)
    parser.add_argument("--sha256", default="")
    parser.add_argument("--sha256sums", type=Path, default=None)
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--skip-runtime", action="store_true")
    args = parser.parse_args(argv)
    rep = verify_package(
        args.zip,
        expected_sha256=args.sha256,
        sha256sums_path=args.sha256sums,
        report_path=args.report,
        forbidden_host_paths=(Path.home(),),
        run_runtime_checks=not args.skip_runtime,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
