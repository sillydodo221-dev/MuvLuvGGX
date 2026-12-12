"""非强制 GitHub 源库更新检测：启动时后台检查 Releases，有新版本仅推送提示，不强制下载或覆盖。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
import threading
from typing import Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import unquote
from urllib.request import Request, urlopen

from . import __version__, env
from .log import LOG

TAG = "Update"
DEFAULT_REPO = "sillydodo221-dev/MuvLuvGGX"
API_TEMPLATE = "https://api.github.com/repos/{repo}/releases/latest"
WEB_LATEST_TEMPLATE = "https://github.com/{repo}/releases/latest"


@dataclass(frozen=True)
class UpdateInfo:
    current: str
    latest: str
    html_url: str
    title: str = ""
    asset_url: str = ""
    summary: str = ""

    @property
    def has_update(self) -> bool:
        return is_newer(self.latest, self.current)


def parse_version(raw: str) -> tuple[tuple[int, ...], int]:
    """解析语义化版本号为 ((major, minor, patch, ...), is_stable) 便于比较。"""
    text = (raw or "").strip().lstrip("vV")
    if not text:
        return ((0,), 1)
    core, sep, _pre = text.partition("-")
    nums = tuple(int(part) for part in re.findall(r"\d+", core)) or (0,)
    is_stable = 0 if sep else 1
    return (nums, is_stable)


def is_newer(latest: str, current: str) -> bool:
    """仅当 latest 严格高于 current 时返回 True。"""
    l_nums, l_stable = parse_version(latest)
    c_nums, c_stable = parse_version(current)
    width = max(len(l_nums), len(c_nums))
    l_pad = l_nums + (0,) * (width - len(l_nums))
    c_pad = c_nums + (0,) * (width - len(c_nums))
    if l_pad != c_pad:
        return l_pad > c_pad
    return l_stable > c_stable


def extract_repo(raw: str) -> str:
    """从 GitHub URL 或 owner/repo 字符串中提取规范化的 owner/repo。"""
    text = (raw or "").strip().rstrip("/")
    if not text:
        return DEFAULT_REPO
    match = re.search(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", text)
    if match:
        repo = match.group(1)
        return repo[:-4] if repo.endswith(".git") else repo
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text):
        return text
    return DEFAULT_REPO


def configured_repo() -> str:
    """优先从 interface.json 的 github / url 字段读取源库，缺省使用默认仓库。"""
    data = env.read_json(env.ROOT / "interface.json") or {}
    raw = str(data.get("github") or data.get("url") or "").strip()
    return extract_repo(raw) if raw else DEFAULT_REPO


def _first_summary_line(body: str) -> str:
    for line in (body or "").splitlines():
        cleaned = re.sub(r"^[#*\-\s>]+", "", line).strip()
        if cleaned:
            return cleaned[:100]
    return ""


def _pick_windows_asset(assets: list) -> str:
    for item in assets or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").lower()
        url = str(item.get("browser_download_url") or "").strip()
        if url and name.endswith(".zip") and "windows" in name:
            return url
    return ""


def _resolve_latest_redirect(url: str, timeout: float) -> str:
    """通过网页端 /releases/latest 重定向获取最新 tag 地址（不消耗 REST API 配额）。"""
    headers = {"User-Agent": f"MuvLuvGGX/{__version__}"}
    req = Request(url, headers=headers, method="HEAD")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.geturl()
    except HTTPError as exc:
        if exc.code != 405:
            raise
    req_get = Request(url, headers=headers, method="GET")
    with urlopen(req_get, timeout=timeout) as resp:
        return resp.geturl()


def _fallback_via_redirect(
    target_repo: str,
    current_version: str,
    timeout: float,
    redirect_resolver: Optional[Callable[[str, float], str]],
    *,
    api_status: str,
) -> tuple[Optional[UpdateInfo], str]:
    resolver = redirect_resolver or _resolve_latest_redirect
    latest_url = WEB_LATEST_TEMPLATE.format(repo=target_repo)
    try:
        final_url = resolver(latest_url, timeout)
    except (OSError, URLError, ValueError, TimeoutError) as exc:
        LOG.dbg(TAG, f"网页重定向回退失败：{exc!r}")
        return None, api_status

    match = re.search(r"/releases/tag/([^/?#]+)", final_url or "")
    if match:
        tag = unquote(match.group(1)).strip()
        if tag:
            return (
                UpdateInfo(
                    current=current_version,
                    latest=tag,
                    html_url=final_url,
                    title=tag,
                ),
                "ok",
            )
    if (final_url or "").rstrip("/").endswith("/releases"):
        return None, "no_release"
    return None, api_status


def _check_github_release_detail(
    *,
    repo: Optional[str] = None,
    current_version: str = __version__,
    timeout: float = 6.0,
    fetcher: Optional[Callable[[Request, float], bytes]] = None,
    redirect_resolver: Optional[Callable[[str, float], str]] = None,
) -> tuple[Optional[UpdateInfo], str]:
    """查询 GitHub 最新 Release 并返回 (UpdateInfo | None, status)。"""
    target_repo = extract_repo(repo) if repo else configured_repo()
    url = API_TEMPLATE.format(repo=target_repo)
    req = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MuvLuvGGX/{current_version}",
        },
    )
    try:
        if fetcher is not None:
            raw = fetcher(req, timeout)
        else:
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except HTTPError as exc:
        LOG.dbg(TAG, f"GitHub API 返回 HTTP {exc.code}：{exc.reason}")
        if exc.code == 404:
            return None, "no_release"
        api_status = "rate_limited" if exc.code in (403, 429) else "network_error"
        if (exc.code in (403, 429) and (fetcher is None or redirect_resolver is not None)) or redirect_resolver is not None:
            return _fallback_via_redirect(
                target_repo,
                current_version,
                timeout,
                redirect_resolver,
                api_status=api_status,
            )
        return None, api_status
    except (OSError, URLError, ValueError, TimeoutError) as exc:
        LOG.dbg(TAG, f"跳过更新检测（网络不可用或超时）：{exc!r}")
        if redirect_resolver is not None:
            return _fallback_via_redirect(
                target_repo,
                current_version,
                timeout,
                redirect_resolver,
                api_status="network_error",
            )
        return None, "network_error"

    if not isinstance(payload, dict) or payload.get("draft"):
        return None, "no_release"
    latest = str(payload.get("tag_name") or "").strip()
    if not latest:
        return None, "no_release"
    html_url = str(payload.get("html_url") or f"https://github.com/{target_repo}/releases").strip()
    return (
        UpdateInfo(
            current=current_version,
            latest=latest,
            html_url=html_url,
            title=str(payload.get("name") or latest).strip(),
            asset_url=_pick_windows_asset(payload.get("assets") or []),
            summary=_first_summary_line(str(payload.get("body") or "")),
        ),
        "ok",
    )


def check_github_release(
    *,
    repo: Optional[str] = None,
    current_version: str = __version__,
    timeout: float = 6.0,
    fetcher: Optional[Callable[[Request, float], bytes]] = None,
    redirect_resolver: Optional[Callable[[str, float], str]] = None,
) -> Optional[UpdateInfo]:
    """查询 GitHub 最新 Release；离线、超时或限流时静默返回 None，不影响主程序启动。"""
    info, _status = _check_github_release_detail(
        repo=repo,
        current_version=current_version,
        timeout=timeout,
        fetcher=fetcher,
        redirect_resolver=redirect_resolver,
    )
    return info


def format_update_notice(info: UpdateInfo) -> str:
    cur = info.current if info.current.lower().startswith("v") else f"v{info.current}"
    lat = info.latest if info.latest.lower().startswith("v") else f"v{info.latest}"
    lines = [f"发现新版本 {lat}（当前 {cur}），可按需更新（不强制）"]
    if info.summary:
        lines.append(f"更新摘要：{info.summary}")
    lines.append(f"发布页面：{info.html_url}")
    if info.asset_url:
        lines.append(f"便携包下载：{info.asset_url}")
    return "\n".join(lines)


def check_and_notify(
    *,
    repo: Optional[str] = None,
    current_version: str = __version__,
    timeout: float = 6.0,
    verbose_uptodate: bool = False,
    fetcher: Optional[Callable[[Request, float], bytes]] = None,
    redirect_resolver: Optional[Callable[[str, float], str]] = None,
) -> Optional[UpdateInfo]:
    """执行一次非强制更新检测并输出日志提示。"""
    target_repo = extract_repo(repo) if repo else configured_repo()
    info, status = _check_github_release_detail(
        repo=target_repo,
        current_version=current_version,
        timeout=timeout,
        fetcher=fetcher,
        redirect_resolver=redirect_resolver,
    )
    if info is None:
        if verbose_uptodate:
            cur = current_version.lstrip("vV")
            if status == "no_release":
                LOG.inf(TAG, f"远端仓库暂未发布正式版本（当前 v{cur}）")
            elif status == "rate_limited":
                LOG.wrn(
                    TAG,
                    f"GitHub API 触发速率限制，请稍后重试或直接查看：https://github.com/{target_repo}/releases",
                )
            else:
                LOG.wrn(TAG, "未能连接 GitHub 检查更新（请检查网络后重试）")
        return None
    if info.has_update:
        for line in format_update_notice(info).splitlines():
            LOG.inf(TAG, line)
    elif verbose_uptodate:
        LOG.inf(TAG, f"当前已是最新版本 v{current_version.lstrip('vV')}（远端最新：{info.latest}）")
    else:
        LOG.dbg(TAG, f"当前已是最新版本 v{current_version.lstrip('vV')}（远端最新：{info.latest}）")
    return info


def check_async(
    *,
    settings: Optional[env.Settings] = None,
    repo: Optional[str] = None,
    current_version: str = __version__,
    timeout: float = 6.0,
) -> Optional[threading.Thread]:
    """启动后台守护线程检测源库更新（不阻塞启动、不强制更新）。"""
    if env.env_flag("MAA_MUV_NO_UPDATE_CHECK"):
        return None
    cfg = settings or env.Settings.load()
    if not getattr(cfg, "check_update", True):
        return None
    thread = threading.Thread(
        target=check_and_notify,
        kwargs={
            "repo": repo,
            "current_version": current_version,
            "timeout": timeout,
            "verbose_uptodate": False,
        },
        name="muv-update-check",
        daemon=True,
    )
    thread.start()
    return thread
