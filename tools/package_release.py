"""打包公开源码或 Windows 联网安装版。"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from muv.env import _strip_jsonc
from muv.local_assets import OCR_FILES

FILES = (
    ".gitattributes", "CHANGELOG.md",
    "tools/mfa-2.16.6.patch", ".gitignore", "README.md", "LICENSE", "THIRD_PARTY.md",
    "LICENSE-MaaFramework.md", "LICENSE-GPL-3.0.txt", "LICENSE-PaddleOCR.txt", "LICENSE-MaaCommonAssets.txt",
    "main.py", "requirements.txt", "interface.json", "启动助手.bat",
    "appsettings.example.json", "config/settings.example.json", "config/config.template.json",
    "resource/default_pipeline.json", "resource/mfa_layout.json", "resource/ui/pink.png", "resource/ui/logo.ico",
    "resource/announcement/使用须知.md",
    *(f"resource/announcement/{code}/notice.md" for code in ("zh-Hant", "en-US", "ja-JP", "ko-KR")),
)
ICONS = ("activity", "daily", "date", "dig", "enhance", "exercise", "group", "launch", "maze", "quest", "rank", "sim")


def release_files(root: Path) -> list[str]:
    paths = list(FILES) + [
        f"resource/locales/interface/{code}.json" for code in ("zh_cn", "zh_tw", "en_us", "ja_jp", "ko_kr")
    ] + [f"resource/ui/icons/{name}.png" for name in ICONS]
    for folder in ("agent", "src", "tools", "tests"):
        paths.extend(p.relative_to(root).as_posix() for p in (root / folder).rglob("*.py")
                     if p.is_file() and "fixtures" not in p.relative_to(root).parts)
    paths.extend(p.relative_to(root).as_posix() for p in (root / "resource/pipeline").glob("*.json") if p.is_file())
    if (avatars_dir := root / "resource" / "date_avatars").is_dir():
        paths.extend(
            p.relative_to(root).as_posix()
            for p in sorted(avatars_dir.iterdir())
            if p.is_file() and p.suffix.lower() in {".json", ".png"}
        )
    for name in paths:
        if not (root / name).is_file():
            raise FileNotFoundError(name)
    return sorted(paths)


def package(root: Path, output: Path, overwrite: bool = False, *, windows: bool = False) -> int:
    files = release_files(root)
    if windows:
        for filename, expected in OCR_FILES.items():
            name = f"resource/model/ocr/{filename}"
            if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
                raise ValueError(f"{name} 的 SHA-256 与固定上游版本不一致")
            files.append(name)
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete=False) as temp:
        temp_path = Path(temp.name)
    try:
        with ZipFile(temp_path, "w", compression=ZIP_DEFLATED) as archive:
            for name in files:
                archive.write(root / name, name)
        if overwrite:
            temp_path.replace(output)
        else:
            output.hardlink_to(temp_path)
    finally:
        temp_path.unlink(missing_ok=True)
    return len(files)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=("source", "windows", "portable"), nargs="?", default="source")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    output = args.output
    interface = (ROOT / "interface.json").read_text(encoding="utf-8-sig")
    version = json.loads(_strip_jsonc(interface))["version"]

    if args.profile == "portable":
        import build_portable

        out_zip = output or (ROOT / "release" / f"MuvLuvGGX-v{version}-windows-x64.zip")
        try:
            dest, zipped, count = build_portable.build_portable(
                ROOT,
                output_zip=out_zip,
                overwrite=args.overwrite,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            parser.exit(1, f"构建便携包失败：{exc}\n")
        assert zipped is not None
        print(f"{zipped}（{count} 个文件，{zipped.stat().st_size / 2**20:.1f} MiB，便携目录：{dest}）")
        return 0

    windows = args.profile == "windows"
    if output is None:
        kind = "windows-setup-x64" if windows else "source"
        output = ROOT / "release" / f"MuvLuvGGX-v{version}-{kind}.zip"
    try:
        count = package(ROOT, output, args.overwrite, windows=windows)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"打包失败：{exc}\n")
    print(f"{output}（{count} 个文件，{output.stat().st_size / 2**20:.1f} MiB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
