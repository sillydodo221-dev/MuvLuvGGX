"""安装、校验与修复发布包所需的 OCR 和官方 Windows x64 图形界面。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
import shutil
import sys
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile

from setup_resources import ROOT, fetch_ocr

if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
from muv.env import _strip_jsonc, configure_stdio_utf8

AGENT_VENV_EXEC = "{PROJECT_DIR}/.venv/Scripts/python.exe"

GUI_VERSION = "v2.16.6"
GUI_NAME = f"MFAAvalonia-{GUI_VERSION}-win-x64.zip"
GUI_RELEASE = f"https://github.com/MaaXYZ/MFAAvalonia/releases/tag/{GUI_VERSION}"
GUI_URL = f"https://github.com/MaaXYZ/MFAAvalonia/releases/download/{GUI_VERSION}/{GUI_NAME}"
GUI_ASSET_URL = "https://api.github.com/repos/MaaXYZ/MFAAvalonia/releases/assets/774692685"
GUI_DIGEST = "01c5bd3747c50e1d302a69e4c5b728b956e4b3ede5eedfdb19afe546de072313"
GUI_SIZE = 106680066
GUI_PROGRAM = "MFAAvalonia.exe"
GUI_MANIFEST = ".mfa-install.json"
GUI_FILES = (
    GUI_PROGRAM,
    "MFAAvalonia.dll",
    "MFAAvalonia.deps.json",
    "MFAAvalonia.runtimeconfig.json",
    "libloader.dll",
)
GUI_REQUIRED_DIRS = ("libs", "runtimes")
GUI_DIRS = ("libs", "runtimes", "plugins")
GUI_FILE_SET = set(GUI_FILES)
GUI_DIR_SET = set(GUI_DIRS)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _has_gui_version_marker(destination: Path, expected_version: str) -> bool:
    """在缺少安装清单时，依次检查 deps.json 与核心程序集中的官方版本标识。"""
    ver_token = expected_version.lstrip("v")
    if not ver_token:
        return True
    deps_path = destination / "MFAAvalonia.deps.json"
    if deps_path.is_file():
        try:
            if ver_token in deps_path.read_text(encoding="utf-8-sig"):
                return True
        except OSError:
            pass
    markers = (ver_token.encode("utf-16le"), ver_token.encode("utf-8"))
    for rel in ("libs/MFAAvalonia.Core.dll", "MFAAvalonia.dll"):
        dll_path = destination.joinpath(*PurePosixPath(rel).parts)
        if not dll_path.is_file():
            continue
        try:
            raw = dll_path.read_bytes()
        except OSError:
            continue
        if any(marker in raw for marker in markers):
            return True
    return False


def inspect_gui(
    destination: Path,
    *,
    expected_version: str = GUI_VERSION,
    expected_digest: str = GUI_DIGEST,
) -> tuple[bool, list[str]]:
    """校验官方 GUI 安装完整性：程序、必要 DLL、运行时配置、依赖目录与版本。"""
    problems: list[str] = []
    for name in GUI_FILES:
        path = destination / name
        if not path.is_file() or path.stat().st_size == 0:
            problems.append(f"缺少或损坏必需文件 {name}")

    for cfg_name in ("MFAAvalonia.deps.json", "MFAAvalonia.runtimeconfig.json"):
        cfg_path = destination / cfg_name
        if cfg_path.is_file() and cfg_path.stat().st_size > 0:
            try:
                parsed = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if not isinstance(parsed, dict):
                    problems.append(f"{cfg_name} 格式无效")
            except Exception:
                problems.append(f"{cfg_name} 无法解析")

    for dir_name in GUI_REQUIRED_DIRS:
        folder = destination / dir_name
        if not folder.is_dir():
            problems.append(f"缺少依赖目录 {dir_name}/")
            continue
        if not any(p.is_file() and p.suffix.lower() == ".dll" for p in folder.rglob("*")):
            problems.append(f"依赖目录 {dir_name}/ 缺少必要运行库 DLL")

    manifest_path = destination / GUI_MANIFEST
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            if manifest.get("version") != expected_version:
                problems.append(f"GUI 版本不匹配（已装 {manifest.get('version')}，期望 {expected_version}）")
            if manifest.get("digest") != expected_digest:
                problems.append("GUI 安装清单校验摘要与官方发布记录不一致")
            if manifest.get("program") != GUI_PROGRAM:
                problems.append(f"GUI 启动程序清单异常：{manifest.get('program')}")
            entries = manifest.get("entries")
            if isinstance(entries, dict) and entries:
                missing_entries: list[str] = []
                for rel, expected_size in entries.items():
                    file_path = destination.joinpath(*PurePosixPath(rel).parts)
                    if not file_path.is_file():
                        missing_entries.append(rel)
                    elif isinstance(expected_size, int) and expected_size > 0 and file_path.stat().st_size != expected_size:
                        missing_entries.append(f"{rel}(大小不符)")
                    if len(missing_entries) >= 5:
                        break
                if missing_entries:
                    problems.append(f"缺失或损坏已登记运行库文件：{'、'.join(missing_entries)}")
        except Exception:
            problems.append(f"安装清单 {GUI_MANIFEST} 已损坏")
    else:
        if not _has_gui_version_marker(destination, expected_version):
            problems.append(f"未检测到官方版本 {expected_version} 标识（需修复安装）")

    return not problems, problems


def select_launcher(
    destination: Path,
    *,
    expected_version: str = GUI_VERSION,
    expected_digest: str = GUI_DIGEST,
) -> Path | None:
    """统一启动程序选择规则：仅在完整校验通过时返回官方 MFAAvalonia.exe。"""
    ok, _problems = inspect_gui(
        destination,
        expected_version=expected_version,
        expected_digest=expected_digest,
    )
    if not ok:
        return None
    return destination / GUI_PROGRAM


def _extract_to_stage(
    archive: Path,
    stage: Path,
    *,
    expected_version: str,
    expected_digest: str,
) -> list[str]:
    extracted_top: set[str] = set()
    extracted_entries: dict[str, int] = {}
    with ZipFile(archive) as zip_file:
        executable = next(p for p in zip_file.namelist() if PurePosixPath(p).name == GUI_PROGRAM)
        base = PurePosixPath(executable).parent
        for entry in zip_file.infolist():
            path = PurePosixPath(entry.filename)
            if entry.is_dir() or not path.is_relative_to(base):
                continue
            path = path.relative_to(base)
            if not path.parts or ".." in path.parts:
                continue
            if path.as_posix() in GUI_FILE_SET or path.parts[0] in GUI_DIR_SET:
                output = stage.joinpath(*path.parts)
                rel_key = path.as_posix()
                extracted_top.add(path.parts[0])
            elif len(path.parts) == 1 and path.name.lower().startswith(("license", "notice", "thirdparty")):
                output = stage / "mfa-notices" / path.name
                rel_key = f"mfa-notices/{path.name}"
                extracted_top.add("mfa-notices")
            else:
                continue
            output.parent.mkdir(parents=True, exist_ok=True)
            with zip_file.open(entry) as source, output.open("wb") as target:
                shutil.copyfileobj(source, target)
            extracted_entries[rel_key] = output.stat().st_size

    manifest = {
        "version": expected_version,
        "program": GUI_PROGRAM,
        "digest": expected_digest,
        "files": list(GUI_FILES),
        "entries": extracted_entries,
    }
    (stage / GUI_MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    extracted_top.add(GUI_MANIFEST)
    return sorted(extracted_top)


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def install_gui(
    archive: Path,
    destination: Path,
    *,
    expected_digest: str = GUI_DIGEST,
    expected_version: str = GUI_VERSION,
    _after_stage_hook=None,
    _swap_hook=None,
) -> Path:
    """校验官方 ZIP 的 SHA-256，在临时目录完整解包核对后原子切换，失败时回滚保留旧版。"""
    if sha256_file(archive) != expected_digest:
        raise ValueError(f"{archive.name} 的 SHA-256 与官方发布记录不一致")

    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".mfa-stage-", dir=destination) as stage_str:
        stage = Path(stage_str)
        managed_items = _extract_to_stage(
            archive,
            stage,
            expected_version=expected_version,
            expected_digest=expected_digest,
        )
        if _after_stage_hook is not None:
            _after_stage_hook(stage)

        ok, problems = inspect_gui(
            stage,
            expected_version=expected_version,
            expected_digest=expected_digest,
        )
        if not ok:
            raise ValueError(f"解包校验失败（原安装未改动）：{'；'.join(problems)}")

        all_managed = sorted(set(managed_items) | GUI_FILE_SET | GUI_DIR_SET | {"mfa-notices", GUI_MANIFEST})
        with TemporaryDirectory(prefix=".mfa-backup-", dir=destination) as backup_str:
            backup = Path(backup_str)
            backed_up: list[str] = []
            installed: list[str] = []
            try:
                for name in all_managed:
                    target = destination / name
                    if target.exists():
                        shutil.move(str(target), str(backup / name))
                        backed_up.append(name)
                for name in managed_items:
                    if _swap_hook is not None:
                        _swap_hook(name)
                    shutil.move(str(stage / name), str(destination / name))
                    installed.append(name)
            except BaseException:
                for name in installed:
                    _remove_path(destination / name)
                for name in backed_up:
                    src = backup / name
                    if src.exists():
                        _remove_path(destination / name)
                        shutil.move(str(src), str(destination / name))
                raise

    return destination / GUI_PROGRAM


def download_gui(output: Path) -> None:
    for url in (GUI_URL, GUI_ASSET_URL):
        try:
            request = Request(url, headers={
                "Accept": "application/octet-stream",
                "User-Agent": "MuvLuvGGX-Windows-Setup",
            })
            with urlopen(request, timeout=30) as source, output.open("wb") as target:
                shutil.copyfileobj(source, target)
            if output.stat().st_size != GUI_SIZE:
                raise ValueError("下载的归档大小与官方发布记录不一致")
            return
        except (OSError, ValueError) as exc:
            print(f"下载图形界面失败：{exc}", flush=True)
    raise OSError(f"请从 {GUI_RELEASE} 下载 {GUI_NAME} 并放到助手根目录后重试")


def configure_agent_python(root: Path = ROOT) -> bool:
    """将本地 interface.json 的 agent.child_exec 绑定到 .venv，确保直接双击 MFAAvalonia.exe 也能连上 Agent。"""
    venv_python = root / ".venv" / "Scripts" / "python.exe"
    iface_path = root / "interface.json"
    if not venv_python.is_file() or not iface_path.is_file():
        return False

    raw = iface_path.read_text(encoding="utf-8-sig")
    try:
        parsed = json.loads(_strip_jsonc(raw))
    except ValueError:
        return False
    agent = parsed.get("agent")
    if not isinstance(agent, dict):
        return False
    if agent.get("child_exec") == AGENT_VENV_EXEC:
        return False

    def _replace_in_agent(match: re.Match[str]) -> str:
        block = match.group(0)
        return re.sub(
            r'("child_exec"\s*:\s*)"[^"]*"',
            rf'\1"{AGENT_VENV_EXEC}"',
            block,
            count=1,
        )

    updated, count = re.subn(
        r'"agent"\s*:\s*\{[^{}]*\}',
        _replace_in_agent,
        raw,
        count=1,
        flags=re.DOTALL,
    )
    if count != 1 or updated == raw:
        return False

    verified = json.loads(_strip_jsonc(updated))
    if verified.get("agent", {}).get("child_exec") != AGENT_VENV_EXEC:
        return False

    iface_path.write_text(updated, encoding="utf-8")
    return True


def prepare_environment(
    root: Path = ROOT,
    *,
    cli_only: bool = False,
    repair: bool = False,
    archive_path: Path | None = None,
) -> Path | None:
    offline_models = root / "ocr"
    fetch_ocr(
        offline_models if offline_models.is_dir() else None,
        destination=root / "resource" / "model" / "ocr",
    )
    if configure_agent_python(root):
        print(f"已将 interface.json 的 Agent Python 绑定为 {AGENT_VENV_EXEC}（支持直接双击 {GUI_PROGRAM} 启动）。", flush=True)
    if cli_only:
        return None

    ok, problems = inspect_gui(root)
    if ok and not repair:
        return root / GUI_PROGRAM

    if problems and not repair:
        print(f"检测到图形界面安装不完整，开始自动修复：{'；'.join(problems)}", flush=True)
    elif repair:
        print("正在执行图形界面完整校验与修复…", flush=True)

    offline_gui = archive_path if archive_path is not None else (root / GUI_NAME)
    if offline_gui.is_file():
        launcher = install_gui(offline_gui, root)
        print(f"已从本地归档安装并校验官方 MFAAvalonia {GUI_VERSION}。", flush=True)
        return launcher

    if archive_path is not None:
        raise FileNotFoundError(f"指定的归档不存在：{archive_path}")

    print(f"正在下载并校验官方 MFAAvalonia {GUI_VERSION}（约 102 MiB）…", flush=True)
    with TemporaryDirectory(prefix=".mfa-dl-", dir=root) as folder:
        archive = Path(folder) / GUI_NAME
        download_gui(archive)
        launcher = install_gui(archive, root)
    print(f"已安装并校验官方 MFAAvalonia {GUI_VERSION}。", flush=True)
    return launcher


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", action="store_true", help="只准备命令行版所需的 OCR")
    parser.add_argument("--check", action="store_true", help="仅检查 GUI 完整性，不下载或改动文件")
    parser.add_argument("--repair", action="store_true", help="强制重新校验并修复官方 GUI 安装")
    parser.add_argument("--archive", type=Path, default=None, help="指定本地官方 MFAAvalonia ZIP 路径")
    parser.add_argument("--print-launcher", action="store_true", help="输出校验通过的唯一启动程序路径")
    args = parser.parse_args(argv)
    try:
        if args.print_launcher:
            launcher = select_launcher(ROOT)
            if launcher is None:
                ok, problems = inspect_gui(ROOT)
                parser.exit(1, f"GUI 安装不完整：{'；'.join(problems)}\n")
            print(str(launcher))
            return 0
        if args.check:
            ok, problems = inspect_gui(ROOT)
            if ok:
                print(f"GUI 完整性检查通过：{select_launcher(ROOT)}（{GUI_VERSION}）")
                return 0
            print(f"GUI 完整性检查失败：{'；'.join(problems)}")
            return 1
        prepare_environment(ROOT, cli_only=args.cli, repair=args.repair, archive_path=args.archive)
    except (OSError, ValueError, BadZipFile, StopIteration) as exc:
        parser.exit(1, f"准备失败：{exc}\n")
    return 0


if __name__ == "__main__":
    configure_stdio_utf8()
    raise SystemExit(main())
