"""构建免安装 Windows x64 便携绿色包（内置 python/ + Muv-Luv.exe，无需启动助手.bat）。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp
from urllib.request import Request, urlopen
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from muv.env import _strip_jsonc  # noqa: E402
from muv.local_assets import OCR_FILES  # noqa: E402
import prepare_windows  # noqa: E402

EMBED_PY_VERSION = "3.12.10"
EMBED_PY_MAJOR_MINOR = "3.12"
EMBED_PY_TAG = "312"
EMBED_PY_NAME = f"python-{EMBED_PY_VERSION}-embed-amd64.zip"
EMBED_PY_URL = f"https://www.python.org/ftp/python/{EMBED_PY_VERSION}/{EMBED_PY_NAME}"

PORTABLE_EXE_NAME = "Muv-Luv.exe"
PORTABLE_AGENT_EXEC = "{PROJECT_DIR}/python/python.exe"

PORTABLE_STATIC_FILES = (
    "main.py",
    "tools/selftest.py",
    "tools/portable_update.py",
    "tools/setup_resources.py",
    "README.md",
    "LICENSE",
    "THIRD_PARTY.md",
    "LICENSE-MaaFramework.md",
    "LICENSE-GPL-3.0.txt",
    "LICENSE-PaddleOCR.txt",
    "LICENSE-MaaCommonAssets.txt",
    "requirements.txt",
    "interface.json",
    "config/settings.example.json",
    "config/config.template.json",
    "resource/default_pipeline.json",
    "resource/mfa_layout.json",
    "resource/ui/pink.png",
    "resource/announcement/使用须知.md",
    *(f"resource/announcement/{code}/notice.md" for code in ("zh-Hant", "en-US", "ja-JP", "ko-KR")),
)
ICONS = ("activity", "daily", "date", "dig", "enhance", "exercise", "group", "launch", "maze", "quest", "rank", "sim")


def configure_portable_interface(interface_path: Path) -> None:
    """将便携包内的 interface.json 绑定到内置 python/python.exe 并启用无缓冲输出。"""
    raw = interface_path.read_text(encoding="utf-8-sig")

    def _patch_agent(match: re.Match[str]) -> str:
        block = match.group(0)
        block = re.sub(
            r'("child_exec"\s*:\s*)"[^"]*"',
            rf'\1"{PORTABLE_AGENT_EXEC}"',
            block,
            count=1,
        )
        if '"-u"' not in block:
            block = re.sub(
                r'("child_args"\s*:\s*\[\s*)',
                r'\1"-u", ',
                block,
                count=1,
            )
        return block

    updated, count = re.subn(
        r'"agent"\s*:\s*\{[^{}]*\}',
        _patch_agent,
        raw,
        count=1,
        flags=re.DOTALL,
    )
    if count != 1:
        raise ValueError("interface.json 中未找到合法的 agent 配置段")

    parsed = json.loads(_strip_jsonc(updated))
    agent = parsed.get("agent") or {}
    if agent.get("child_exec") != PORTABLE_AGENT_EXEC:
        raise ValueError("便携包 interface.json 绑定 agent.child_exec 失败")
    if "-u" not in (agent.get("child_args") or []):
        raise ValueError("便携包 interface.json 绑定 agent.child_args 失败")

    interface_path.write_text(updated, encoding="utf-8")


def _download_file(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        req = Request(url, headers={"User-Agent": "MuvLuvGGX-Portable-Builder"})
        with urlopen(req, timeout=60) as src, tmp_path.open("wb") as out:
            shutil.copyfileobj(src, out)
        tmp_path.replace(dest)
    finally:
        tmp_path.unlink(missing_ok=True)
    return dest


def ensure_cached_embed_python(cache_dir: Path, archive: Path | None = None) -> Path:
    if archive is not None:
        if not archive.is_file():
            raise FileNotFoundError(f"指定的嵌入式 Python 归档不存在：{archive}")
        return archive
    cached = cache_dir / EMBED_PY_NAME
    if cached.is_file() and cached.stat().st_size > 5_000_000:
        return cached
    print(f"正在下载官方嵌入式 Python {EMBED_PY_VERSION} ({EMBED_PY_NAME})…", flush=True)
    return _download_file(EMBED_PY_URL, cached)


def ensure_cached_gui(cache_dir: Path, archive: Path | None = None) -> Path:
    if archive is not None:
        if not archive.is_file():
            raise FileNotFoundError(f"指定的 MFAAvalonia 归档不存在：{archive}")
        return archive
    cached = cache_dir / prepare_windows.GUI_NAME
    if cached.is_file() and prepare_windows.sha256_file(cached) == prepare_windows.GUI_DIGEST:
        return cached
    cached.parent.mkdir(parents=True, exist_ok=True)
    print(f"正在下载并校验官方 MFAAvalonia {prepare_windows.GUI_VERSION}…", flush=True)
    prepare_windows.download_gui(cached)
    if prepare_windows.sha256_file(cached) != prepare_windows.GUI_DIGEST:
        raise ValueError("下载的 MFAAvalonia 归档 SHA-256 校验失败")
    return cached


def setup_embedded_python(embed_zip: Path, dest_python: Path, requirements: Path) -> None:
    """解包官方嵌入式 Python，启用 site-packages 并安装 requirements.txt 全部依赖。"""
    if dest_python.exists():
        shutil.rmtree(dest_python)
    dest_python.mkdir(parents=True, exist_ok=True)
    with ZipFile(embed_zip) as zf:
        zf.extractall(dest_python)

    pth = dest_python / f"python{EMBED_PY_TAG}._pth"
    pth.write_text(
        f"python{EMBED_PY_TAG}.zip\n.\nLib/site-packages\n..\n../src\nimport site\n",
        encoding="utf-8",
    )

    site_packages = dest_python / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-m", "pip", "--disable-pip-version-check",
        "install",
        "--only-binary=:all:",
        "--no-compile",
        "--python-version", EMBED_PY_MAJOR_MINOR,
        "--platform", "win_amd64",
        "--implementation", "cp",
        "--upgrade",
        "--target", str(site_packages),
        "-r", str(requirements),
        "MaaAgentBinary==1.0.1", "StrEnum==0.5.0",
    ]
    print("正在为内置 python/ 安装依赖（maafw / numpy / pillow）…", flush=True)
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"为内置 python/ 安装依赖失败（退出码 {proc.returncode}）")

    trim_numpy(site_packages)


def prune_record(site_packages: Path, package: str, removed: tuple[str, ...]) -> None:
    """同步便携包的安装清单，只移除已裁剪的文件记录。"""
    for record in site_packages.glob(f"{package}-*.dist-info/RECORD"):
        with record.open(encoding="utf-8", newline="") as src:
            rows = [row for row in csv.reader(src) if not row[0].startswith(removed)]
        with record.open("w", encoding="utf-8", newline="") as dest:
            csv.writer(dest).writerows(rows)


def trim_numpy(site_packages: Path) -> None:
    """保留 numpy.testing 公共 API、运行库及 dist-info 中的许可文件。"""
    removed = []
    for tests in sorted((site_packages / "numpy").rglob("tests"), reverse=True):
        if tests.is_dir():
            removed.append(tests.relative_to(site_packages).as_posix() + "/")
            shutil.rmtree(tests)
    # pip --target 生成的开发工具启动器写死了构建机上的 Python 路径。
    for tool in ("f2py.exe", "numpy-config.exe"):
        (site_packages / "bin" / tool).unlink(missing_ok=True)
        removed.extend((f"../../bin/{tool}", f"bin/{tool}"))
    prune_record(site_packages, "numpy", tuple(removed))


def share_maa_runtime(portable_dir: Path) -> bool:
    """仅整套 DLL 与 GUI 逐个相同时共享，版本不一致时保留 Python 原生库。"""
    python = portable_dir / "python"
    bin_dir = python / "Lib/site-packages/maa/bin"
    native = portable_dir / "runtimes/win-x64/native"
    if not (bin_dir / "MaaFramework.dll").is_file():
        return False
    for path in bin_dir.rglob("*"):
        if path.is_dir():
            continue
        if path.suffix.lower() != ".dll":
            return False
        if path.parent == bin_dir:
            peer = native / path.name
        elif path.relative_to(bin_dir).as_posix() == "plugins/MaaPluginDemo.dll":
            peer = portable_dir / "plugins/win-x64" / path.name
        else:
            return False
        if not peer.is_file() or prepare_windows.sha256_file(path) != prepare_windows.sha256_file(peer):
            return False

    # 嵌入式 Python 的 ._pth 已开启 import site。按解压位置定位，覆盖父进程可能传入的旧路径。
    with (python / "sitecustomize.py").open("x", encoding="utf-8") as startup:
        startup.write(
            "import os\n"
            "from pathlib import Path\n\n"
            'os.environ["MAAFW_BINARY_PATH"] = str(Path(__file__).resolve().parents[1] / "runtimes/win-x64/native")\n'
        )
    shutil.rmtree(bin_dir)
    prune_record(python / "Lib/site-packages", "maafw", ("maa/bin/",))
    return True


def share_agent_assets(portable_dir: Path) -> None:
    """仅删除与前端逐字节一致的 Android 输入与截图工具，保留许可。"""
    packages = portable_dir / "python/Lib/site-packages"
    bundled = packages / "MaaAgentBinary"
    shared = portable_dir / "libs/MaaAgentBinary"
    for name in ("minitouch", "minicap", "maatouch"):
        folder = bundled / name
        if not folder.is_dir():
            continue
        for item in folder.rglob("*"):
            if item.is_file():
                peer = shared / item.relative_to(bundled)
                if not peer.is_file() or item.read_bytes() != peer.read_bytes():
                    raise ValueError(f"Android 工具版本不匹配：{item}")
    for name in ("minitouch", "minicap", "maatouch"):
        if (bundled / name).is_dir():
            shutil.rmtree(bundled / name)
            prune_record(packages, "MaaAgentBinary", (f"MaaAgentBinary/{name}/",))


def verify_portable_python(portable_dir: Path) -> None:
    """在隔离环境（清空 PATH / PYTHONPATH / PYTHONHOME）下验证内置 Python 可独立加载 Agent 依赖。"""
    py_exe = portable_dir / "python" / "python.exe"
    if not py_exe.is_file():
        raise FileNotFoundError(f"缺少便携 Python 可执行文件：{py_exe}")
    clean_env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "TEMP": os.environ.get("TEMP", r"C:\Windows\Temp"),
        "TMP": os.environ.get("TMP", r"C:\Windows\Temp"),
        "PATH": "",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
    }
    # Maa 客户端与 AgentServer 使用不同的原生库，必须分进程验证实际加载。
    probes = {
        "CLI": (
            "from maa.library import Library; "
            "Library.toolkit(); Library.agent_client(); "
            "print('PORTABLE_PY_OK', Library.version())"
        ),
        "Agent": (
            "import numpy, PIL; "
            "from muv.actions import register_all; "
            "from maa.library import Library; "
            "from muv.local_assets import setup_message; "
            "err = setup_message('resource'); "
            "assert not err, err; "
            "Library.agent_server(); "
            "print('PORTABLE_PY_OK', len(register_all()))"
        ),
    }
    for role, code in probes.items():
        proc = subprocess.run(
            [str(py_exe.resolve()), "-B", "-c", code],
            cwd=str(portable_dir),
            env=clean_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if proc.returncode != 0 or "PORTABLE_PY_OK" not in proc.stdout:
            raise RuntimeError(
                f"便携 Python {role} 独立自检失败 (rc={proc.returncode}):\n"
                f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
            )
        print(f"便携 Python {role} 独立自检通过：{proc.stdout.strip()}", flush=True)


def copy_project_files(root: Path, dest: Path) -> None:
    """复制项目核心文件与校验过的 OCR 模型（不含启动助手.bat、测试、隐私配置与日志）。"""
    rel_files = list(PORTABLE_STATIC_FILES) + [
        f"resource/locales/interface/{code}.json" for code in ("zh_cn", "zh_tw", "en_us", "ja_jp", "ko_kr")
    ] + [f"resource/ui/icons/{name}.png" for name in ICONS]
    for folder in ("agent", "src"):
        rel_files.extend(
            p.relative_to(root).as_posix()
            for p in (root / folder).rglob("*.py")
            if p.is_file() and "__pycache__" not in p.parts
        )
    rel_files.extend(
        p.relative_to(root).as_posix()
        for p in (root / "resource" / "pipeline").glob("*.json")
        if p.is_file()
    )
    if (avatars_dir := root / "resource" / "date_avatars").is_dir():
        rel_files.extend(
            p.relative_to(root).as_posix()
            for p in sorted(avatars_dir.iterdir())
            if p.is_file() and p.suffix.lower() in {".json", ".png"}
        )
    for filename, expected_sha in OCR_FILES.items():
        rel = f"resource/model/ocr/{filename}"
        src_path = root / rel
        if not src_path.is_file():
            raise FileNotFoundError(f"缺少 OCR 模型文件：{rel}")
        if hashlib.sha256(src_path.read_bytes()).hexdigest() != expected_sha:
            raise ValueError(f"{rel} 的 SHA-256 与固定上游版本不一致")
        rel_files.append(rel)

    for rel in sorted(set(rel_files)):
        src = root / rel
        if not src.is_file():
            raise FileNotFoundError(rel)
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)

    # 默认界面设置与更新检查配置（非强制）：由模板生成 appsettings.json 与 config/config.json
    shutil.copy2(root / "appsettings.example.json", dest / "appsettings.json")
    shutil.copy2(root / "config" / "config.template.json", dest / "config" / "config.json")
    configure_portable_interface(dest / "interface.json")


def install_portable_gui(
    gui_archive: Path,
    dest: Path,
    *,
    expected_digest: str = prepare_windows.GUI_DIGEST,
) -> Path:
    """解包并校验官方 MFAAvalonia，将主程序重命名为 Muv-Luv.exe。"""
    launcher = prepare_windows.install_gui(gui_archive, dest, expected_digest=expected_digest)
    target_exe = dest / PORTABLE_EXE_NAME
    if target_exe.exists():
        target_exe.unlink()
    launcher.rename(target_exe)
    manifest = dest / prepare_windows.GUI_MANIFEST
    if manifest.is_file():
        manifest.unlink()
    return target_exe


def zip_directory(source_dir: Path, output_zip: Path, *, overwrite: bool = False) -> int:
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output_zip.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
    count = 0
    try:
        with ZipFile(tmp_path, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(source_dir.rglob("*")):
                if path.is_file() and "__pycache__" not in path.parts and path.suffix not in {".pyc", ".pyo"}:
                    archive.write(path, path.relative_to(source_dir).as_posix())
                    count += 1
        if overwrite:
            tmp_path.replace(output_zip)
        else:
            output_zip.hardlink_to(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return count


def build_portable(
    root: Path = ROOT,
    *,
    stage_dir: Path | None = None,
    output_zip: Path | None = None,
    cache_dir: Path | None = None,
    gui_archive: Path | None = None,
    frontend: Path | None = None,
    python_archive: Path | None = None,
    overwrite: bool = False,
) -> tuple[Path, Path | None, int]:
    """构建完整免安装便携目录，并可选打包为发布 ZIP。"""
    iface = json.loads(_strip_jsonc((root / "interface.json").read_text(encoding="utf-8-sig")))
    version = str(iface["version"]).strip()
    cache = cache_dir or (root / "_tmp" / "portable_cache")
    dest = stage_dir or (root / "release" / f"MuvLuvGGX-v{version}-windows-x64")

    if output_zip and output_zip.exists() and not overwrite:
        raise FileExistsError(f"发布包已存在：{output_zip}")
    if stage_dir is None and dest.exists():
        dest = Path(mkdtemp(prefix=dest.name + "-", dir=dest.parent))
    if dest.exists() and any(dest.iterdir()):
        raise FileExistsError(f"便携目录非空，请用 --stage-dir 指定新的空目录：{dest}")
    dest.mkdir(parents=True, exist_ok=True)

    if frontend is None and gui_archive is None:
        frontend = root / "_tmp" / "frontend" / "publish"
    py_zip = ensure_cached_embed_python(cache, python_archive)

    print(f"正在组装便携目录：{dest}", flush=True)
    if frontend is None:
        install_portable_gui(ensure_cached_gui(cache, gui_archive), dest)
    else:
        shutil.copy2(frontend / "MFAAvalonia.exe", dest / PORTABLE_EXE_NAME)
        for folder in ("runtimes/win-x64/native", "plugins/win-x64", "libs/MaaAgentBinary"):
            shutil.copytree(frontend / folder, dest / folder)
        shutil.copy2(root / "resource/ui/logo.ico", dest / "logo.ico")
    copy_project_files(root, dest)
    setup_embedded_python(py_zip, dest / "python", root / "requirements.txt")
    if share_maa_runtime(dest):
        print("已校验并共享 GUI 的 MaaFramework 原生库。", flush=True)
    else:
        print("原生库不完全匹配，保留 Python 自带的 MaaFramework。", flush=True)
    if frontend is not None:
        share_agent_assets(dest)
    verify_portable_python(dest)

    file_count = sum(1 for p in dest.rglob("*") if p.is_file())
    if output_zip is not None:
        print(f"正在压缩便携发布包：{output_zip}…", flush=True)
        file_count = zip_directory(dest, output_zip, overwrite=overwrite)
    return dest, output_zip, file_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-dir", type=Path, help="便携目录输出路径（默认 release/MuvLuvGGX-v<ver>-windows-x64）")
    parser.add_argument("--output", type=Path, help="发布 ZIP 输出路径（默认 release/MuvLuvGGX-v<ver>-windows-x64.zip）")
    parser.add_argument("--no-zip", action="store_true", help="只构建便携目录，不生成 ZIP")
    parser.add_argument("--frontend", type=Path, help="定制前端 dotnet publish 输出目录")
    parser.add_argument("--gui-archive", type=Path, help="本地官方 MFAAvalonia ZIP 路径")
    parser.add_argument("--python-archive", type=Path, help="本地官方嵌入式 Python ZIP 路径")
    parser.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出 ZIP")
    args = parser.parse_args(argv)

    iface = json.loads(_strip_jsonc((ROOT / "interface.json").read_text(encoding="utf-8-sig")))
    version = str(iface["version"]).strip()
    output_zip = None if args.no_zip else (args.output or ROOT / "release" / f"MuvLuvGGX-v{version}-windows-x64.zip")
    try:
        dest, zipped, count = build_portable(
            ROOT,
            stage_dir=args.stage_dir,
            output_zip=output_zip,
            gui_archive=args.gui_archive,
            frontend=args.frontend,
            python_archive=args.python_archive,
            overwrite=args.overwrite,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"构建便携包失败：{exc}\n")

    print(f"便携目录已就绪：{dest}（直接双击 {PORTABLE_EXE_NAME} 即可启动）")
    if zipped is not None:
        print(f"便携发布包已生成：{zipped}（{count} 个文件，{zipped.stat().st_size / 2**20:.1f} MiB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
