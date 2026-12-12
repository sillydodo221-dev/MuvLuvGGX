"""Build the Muv-Luv desktop frontend with .NET 10 from MFAAvalonia v2.16.6."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SHA256 = "1d3741c14bbfe8bc37aac7fb653763c88f81141fb7a878efe12543872e574c4f"
TAG = "MFAAvalonia-2.16.6"


def prepare(archive: Path, target: Path) -> Path:
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        raise ValueError("Expected the pinned MFAAvalonia v2.16.6 source archive")
    with ZipFile(archive) as z:
        z.extractall(target)
    source = target / TAG
    patch = ROOT / "tools/mfa-2.16.6.patch"
    for line in patch.read_text("utf8").splitlines():
        if line.startswith("--- a/"):
            path = source / line[6:]
            content = path.read_text("utf-8-sig").strip("\r\n")
            path.write_text(content + "\n", encoding="utf8", newline="\n")
    subprocess.run(["git", "apply", "--no-index", "--whitespace=nowarn", str(patch)],
                   cwd=source, check=True)
    shutil.copy2(ROOT / "resource/ui/logo.ico", source / "MFAAvalonia/Assets/logo.ico")
    if "KeepSharedMaaRuntime" not in (source / "MFAAvalonia.Desktop/MFAAvalonia.Desktop.csproj").read_text("utf8"):
        raise RuntimeError("Frontend patch did not apply")
    return source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="MFAAvalonia v2.16.6 source ZIP")
    parser.add_argument("--nuget-config", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "_tmp/frontend/publish")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="muv-frontend-", ignore_cleanup_errors=True) as tmp:
        source = prepare(args.archive, Path(tmp))
        cmd = ["dotnet", "publish", str(source / "MFAAvalonia.Desktop/MFAAvalonia.Desktop.csproj"),
               "--disable-build-servers", "-c", "Release", "-r", "win-x64", "--self-contained", "false",
               "-p:EnableSingleFileAnalyzer=false", "-p:Version=2.16.6",
               "-o", str(args.output.resolve()), "-v:q"]
        if args.nuget_config:
            cmd.append("-p:RestoreConfigFile=" + str(args.nuget_config.resolve()))
        subprocess.run(cmd, check=True)


if __name__ == "__main__":
    main()
