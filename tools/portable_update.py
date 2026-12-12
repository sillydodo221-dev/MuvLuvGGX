"""GitHub releases for the Windows portable desktop. No credentials required."""
from __future__ import annotations

import ctypes
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile

REPO = "sillydodo221-dev/MuvLuvGGX"
API = f"https://api.github.com/repos/{REPO}/releases"
ROOT = Path(__file__).resolve().parents[1]
LIMIT = 512 * 1024 * 1024
REQUIRED = {"Muv-Luv.exe", "interface.json", "tools/portable_update.py",
            "python/python.exe", "src/muv/__init__.py", "agent/main.py",
            "runtimes/win-x64/native/MaaFramework.dll"}


def request(url, headers=None):
    merged = {"User-Agent": "MuvLuvGGX-Desktop/1"}
    if headers:
        merged.update(headers)
    return urlopen(Request(url, headers=merged), timeout=30)


VERSION = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?"


def version_key(text):
    core, _, suffix = text.partition("-")
    parts = tuple((0, int(p)) if p.isdigit() else (1, p) for p in suffix.split("."))
    return tuple(map(int, core.split("."))), not suffix, parts


def choose_release(rows, beta):
    candidates = []
    for row in rows:
        tag = row.get("tag_name", "")
        if row.get("draft") or not re.fullmatch("v" + VERSION, tag):
            continue
        if not beta and (row.get("prerelease") or "-" in tag):
            continue
        candidates.append(row)
    return max(candidates, key=lambda r: version_key(r["tag_name"][1:]), default=None)


def latest(beta):
    if beta:
        with request(API + "?per_page=100") as r:
            return choose_release(json.load(r), True)
    try:
        with request(API + "/latest") as r:
            return choose_release([json.load(r)], False)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        with request(API + "?per_page=100") as r:
            return choose_release(json.load(r), False)


def version(path):
    # interface.json also permits comments in nested options.
    from_text = path.read_text("utf-8-sig")
    match = re.search(r'(?m)^\s*"version"\s*:\s*"(' + VERSION + ')"', from_text)
    if not match:
        raise ValueError("missing interface version")
    return match[1]


def select(release, current):
    if not release or release.get("draft"):
        return None
    tag = release["tag_name"]
    if not re.fullmatch("v" + VERSION, tag):
        raise ValueError("unsupported tag")
    if version_key(tag[1:]) <= version_key(current):
        return None
    name = f"MuvLuvGGX-{tag}-windows-x64.zip"
    asset, = [a for a in release["assets"] if a["name"] == name]
    url = f"https://github.com/{REPO}/releases/download/{tag}/{name}"
    if asset["browser_download_url"] != url or not 0 < asset["size"] <= LIMIT:
        raise ValueError("unexpected Windows asset")
    digest = asset.get("digest") or ""
    if not re.fullmatch("sha256:[0-9a-f]{64}", digest):
        raise ValueError("missing GitHub SHA-256 digest")
    return tag[1:], url, asset["size"], digest[7:]


def download(url, size, digest, dest):
    total = 0
    sha = hashlib.sha256()
    max_attempts = 10
    with dest.open("wb") as out:
        for attempt in range(max_attempts):
            headers = {"Range": f"bytes={total}-"} if total > 0 else None
            try:
                ctx = request(url, headers=headers) if headers else request(url)
                with ctx as response:
                    if not response.geturl().startswith("https://"):
                        raise ValueError("insecure redirection")
                    if total > 0:
                        status = getattr(response, "status", None)
                        if status is None:
                            status = response.getcode()
                        if status == 206:
                            content_range = response.headers.get("Content-Range", "")
                            if not content_range.startswith(f"bytes {total}-"):
                                raise ValueError("unexpected Content-Range")
                        elif status == 200:
                            out.seek(0)
                            out.truncate()
                            total = 0
                            sha = hashlib.sha256()
                        else:
                            raise ValueError(f"unexpected HTTP status {status}")
                    while block := response.read(1024 * 1024):
                        total += len(block)
                        if total > size:
                            raise ValueError("oversized package")
                        sha.update(block)
                        out.write(block)
                if total == size:
                    break
                if attempt + 1 >= max_attempts:
                    raise ValueError("GitHub asset download truncated before completion")
            except HTTPError as exc:
                if exc.code in (400, 401, 403, 404, 416) or attempt + 1 >= max_attempts:
                    raise
            except (OSError, URLError, HTTPException):
                if attempt + 1 >= max_attempts:
                    raise
            time.sleep(min(2 * (attempt + 1), 8))
    if total != size or sha.hexdigest() != digest:
        raise ValueError("GitHub asset size or SHA-256 mismatch")


def unpack(archive, stage, expected):
    with ZipFile(archive) as z:
        if len(z.infolist()) > 25000 or sum(x.file_size for x in z.infolist()) > LIMIT * 4:
            raise ValueError("oversized archive")
        seen = set()
        for item in z.infolist():
            name = item.filename.rstrip("/")
            parts = name.split("/")
            if ("\\" in name or ":" in name or name.casefold() in seen or
                    any(not p or p in (".", "..") or p.endswith((" ", ".")) or
                        re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", p) for p in parts)):
                raise ValueError("invalid archive path")
            seen.add(name.casefold())
            if item.is_dir():
                continue
            if parts[0] not in ("agent", "libs", "plugins", "python", "runtimes", "src", "tools", "resource"):
                if len(parts) != 1 or name not in ("Muv-Luv.exe", "interface.json", "logo.ico", "main.py",
                        "README.md", "THIRD_PARTY.md", "requirements.txt", "LICENSE") and not name.startswith("LICENSE-"):
                    continue
            if len(parts) > 1 and parts[0] == "resource" and parts[1] not in (
                    "announcement", "locales", "pipeline", "ui", "model", "date_avatars",
                    "default_pipeline.json", "mfa_layout.json"):
                continue
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(item) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
    if not all((stage / n).is_file() for n in REQUIRED) or version(stage / "interface.json") != expected:
        raise ValueError("wrong Windows package or version")


def install(root, stage, backup):
    """Replace only distributed files. Keep unknown files, instance data and credentials."""
    files = [f.relative_to(stage) for f in stage.rglob("*") if f.is_file()]
    files.sort(key=lambda p: (0 if str(p) == "Muv-Luv.exe" else 2 if str(p) == "interface.json" else 1, str(p)))
    changed = []
    try:
        for rel in files:
            target = root / rel
            if target.resolve() != target or target.is_symlink():
                raise ValueError("redirected target")
            target.parent.mkdir(parents=True, exist_ok=True)
            old = backup / rel
            if target.exists():
                if not target.is_file():
                    raise ValueError("unexpected directory")
                if target.stat().st_size == (stage / rel).stat().st_size:
                    with target.open("rb") as before, (stage / rel).open("rb") as after:
                        if hashlib.file_digest(before, "sha256").digest() == hashlib.file_digest(after, "sha256").digest():
                            continue
                old.parent.mkdir(parents=True, exist_ok=True)
                target.replace(old)
            changed.append(rel)
            (stage / rel).replace(target)
    except BaseException:
        for rel in reversed(changed):
            old = backup / rel
            if old.exists():
                old.replace(root / rel)
            else:
                (root / rel).unlink(missing_ok=True)
        raise


def wait_for_gui(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:  # already exited
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(ctypes.c_void_p(handle), -1) != 0:
            raise OSError("wait failed")
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def run_worker(root, pid, current, expected, digest):
    cache = root / ".muv-update"
    if cache.resolve() != cache:
        raise ValueError("redirected cache")
    try:
        wait_for_gui(pid)
        if version(root / "interface.json") != current:
            return
        archive = cache / "release.zip"
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("cached ZIP changed")
        stage = cache / "stage"
        if stage.exists():
            shutil.rmtree(stage)
        unpack(archive, stage, expected)
        if (cache / "backup").exists():
            shutil.rmtree(cache / "backup")
        for attempt in range(8):
            try:
                install(root, stage, cache / "backup")
                break
            except PermissionError:
                # A still-exiting Agent can keep native DLLs locked.
                if attempt == 7:
                    raise
                shutil.rmtree(stage)
                unpack(archive, stage, expected)
                time.sleep(1)
        (cache / "result").write_text("installed " + expected, encoding="utf8")
        archive.unlink(missing_ok=True)
        shutil.rmtree(stage, ignore_errors=True)
    except Exception as exc:
        (cache / "result").write_text("failed " + repr(exc), encoding="utf8")
        raise


def schedule(root, pid, current, asset):
    expected, url, size, digest = asset
    cache = root / ".muv-update"
    if cache.resolve() != cache:
        raise ValueError("redirected update directory")
    cache.mkdir(exist_ok=True)
    worker = cache / "worker"
    if worker.exists():
        shutil.rmtree(worker)
    worker.mkdir()
    for item in (root / "python").iterdir():
        if item.is_file() and item.name != "sitecustomize.py":
            shutil.copy2(item, worker / item.name)
    for pth in worker.glob("*._pth"):
        pth.write_text(next(worker.glob("python3*.zip")).name + "\n.\n", encoding="ascii")
    shutil.copy2(root / "tools/portable_update.py", worker / "install.py")
    if shutil.disk_usage(root).free < size * 4 + 64 * 1024 * 1024:
        raise OSError("insufficient disk space")
    archive = cache / "release.zip"
    if archive.is_symlink():
        raise ValueError("redirected ZIP")
    archive.unlink(missing_ok=True)
    try:
        download(url, size, digest, archive)
    except Exception:
        archive.unlink(missing_ok=True)
        raise
    subprocess.Popen([str(worker / "python.exe"), "-B", str(worker / "install.py"), "apply",
                      str(root), str(pid), current, expected, digest], cwd=worker,
                     creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main(mode, pid, beta):
    current = version(ROOT / "interface.json")
    cache = ROOT / ".muv-update"
    result = cache / "result"
    if cache.resolve() != cache:
        raise ValueError("redirected cache")
    if result.is_file():
        print(result.read_text("utf8"), flush=True)
        result.unlink()
    release = latest(beta)
    if release:
        print("channel", "beta" if beta else "stable", release["tag_name"], flush=True)
    if not release:
        print("empty")
        return
    asset = select(release, current)
    if not asset:
        print("current", current)
        return
    print("available", asset[0], flush=True)
    if mode == "install":
        # Exclusive Windows file handle spans the downloader and its detached worker.
        # Prevent two instances from sharing a staging tree or rolling back each other.
        import msvcrt
        cache.mkdir(exist_ok=True)
        with (cache / "update.lock").open("a+b") as handle:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            schedule(ROOT, pid, current, asset)
        print("ready", asset[0])


if __name__ == "__main__":
    if sys.argv[1] == "apply":
        import msvcrt
        target = Path(sys.argv[2])
        with (target / ".muv-update/update.lock").open("a+b") as handle:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            run_worker(target, int(sys.argv[3]), *sys.argv[4:])
    else:
        main(sys.argv[1], int(sys.argv[2]), sys.argv[3] == "beta")
