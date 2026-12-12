"""非强制 GitHub 源库更新检测测试。"""

from __future__ import annotations

from email.message import Message
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from muv import env, updater


class UpdaterTests(unittest.TestCase):
    def test_version_comparison_handles_semver_and_prerelease(self):
        self.assertTrue(updater.is_newer("v0.1.6", "0.1.5"))
        self.assertTrue(updater.is_newer("v0.1.10", "v0.1.5"))
        self.assertTrue(updater.is_newer("0.2.0", "0.1.9"))
        self.assertTrue(updater.is_newer("v0.1.5", "0.1.5-beta.1"))
        self.assertFalse(updater.is_newer("v0.1.5", "0.1.5"))
        self.assertFalse(updater.is_newer("v0.1.4", "0.1.5"))
        self.assertFalse(updater.is_newer("v0.1.5-rc.1", "0.1.5"))

    def test_configured_repo_and_portable_gui_defaults(self):
        self.assertEqual(updater.configured_repo(), "sillydodo221-dev/MuvLuvGGX")
        cfg = env.read_json(ROOT / "config" / "config.template.json")
        # 未配置 mirrorchyan_rid，GUI 不应在启动时请求 Mirror。GitHub 提醒独立运行。
        self.assertTrue(cfg["EnableCheckVersion"])
        self.assertTrue(cfg["MuvIncludePrerelease"])
        self.assertTrue(cfg["EnableAutoUpdateResource"])
        self.assertFalse(cfg["EnableAutoUpdateMFA"])

    def test_check_github_release_parses_latest_release_and_windows_asset(self):
        payload = {
            "tag_name": "v0.1.6",
            "name": "MuvLuvGGX v0.1.6",
            "html_url": "https://github.com/sillydodo221-dev/MuvLuvGGX/releases/tag/v0.1.6",
            "body": "## 更新内容\n- 修复跨日签到弹窗",
            "draft": False,
            "assets": [
                {
                    "name": "MuvLuvGGX-v0.1.6-source.zip",
                    "browser_download_url": "https://example.invalid/source.zip",
                },
                {
                    "name": "MuvLuvGGX-v0.1.6-windows-x64.zip",
                    "browser_download_url": "https://example.invalid/MuvLuvGGX-v0.1.6-windows-x64.zip",
                },
            ],
        }
        raw = json.dumps(payload).encode("utf-8")

        info = updater.check_github_release(
            repo="https://github.com/sillydodo221-dev/MuvLuvGGX",
            current_version="0.1.5",
            fetcher=lambda _req, _timeout: raw,
        )
        self.assertIsNotNone(info)
        self.assertTrue(info.has_update)
        self.assertEqual(info.latest, "v0.1.6")
        self.assertEqual(info.asset_url, "https://example.invalid/MuvLuvGGX-v0.1.6-windows-x64.zip")
        notice = updater.format_update_notice(info)
        self.assertIn("不强制", notice)
        self.assertIn("v0.1.6", notice)
        self.assertIn("MuvLuvGGX-v0.1.6-windows-x64.zip", notice)

    def test_network_error_fails_silently_without_blocking(self):
        def _offline(_req, _timeout):
            raise OSError("network unreachable")

        info = updater.check_github_release(
            current_version="0.1.5",
            fetcher=_offline,
        )
        self.assertIsNone(info)

    def test_check_async_respects_opt_out_setting_and_env(self):
        disabled = env.Settings(check_update=False)
        self.assertIsNone(updater.check_async(settings=disabled))
        with patch.dict("os.environ", {"MAA_MUV_NO_UPDATE_CHECK": "1"}):
            self.assertIsNone(updater.check_async(settings=env.Settings(check_update=True)))

    def test_rate_limit_403_falls_back_to_web_redirect_tag_or_no_release(self):
        def _rate_limited(req, _timeout):
            raise HTTPError(req.full_url, 403, "rate limit exceeded", Message(), io.BytesIO(b""))

        info = updater.check_github_release(
            current_version="0.1.5",
            fetcher=_rate_limited,
            redirect_resolver=lambda _url, _timeout: "https://github.com/sillydodo221-dev/MuvLuvGGX/releases/tag/v0.1.6",
        )
        self.assertIsNotNone(info)
        self.assertTrue(info.has_update)
        self.assertEqual(info.latest, "v0.1.6")

        # 远端无 Release 时重定向到 /releases，返回 no_release 并提示明确
        logs: list[tuple[str, str]] = []
        remove = updater.LOG.add_sink(lambda rec: logs.append((rec.level, rec.message)))
        try:
            res = updater.check_and_notify(
                current_version="0.1.5",
                verbose_uptodate=True,
                fetcher=_rate_limited,
                redirect_resolver=lambda _url, _timeout: "https://github.com/sillydodo221-dev/MuvLuvGGX/releases",
            )
            self.assertIsNone(res)
            self.assertTrue(any("暂未发布正式版本" in msg for _lvl, msg in logs))

            # 重定向也失败时明确提示触发速率限制
            logs.clear()

            def _bad_redirect(_url, _timeout):
                raise OSError("redirect unreachable")

            res2 = updater.check_and_notify(
                current_version="0.1.5",
                verbose_uptodate=True,
                fetcher=_rate_limited,
                redirect_resolver=_bad_redirect,
            )
            self.assertIsNone(res2)
            self.assertTrue(any("速率限制" in msg for _lvl, msg in logs))

            # API 返回 404 时提示暂未发布正式版本
            logs.clear()

            def _not_found(req, _timeout):
                raise HTTPError(req.full_url, 404, "Not Found", Message(), io.BytesIO(b""))

            res3 = updater.check_and_notify(
                current_version="0.1.5",
                verbose_uptodate=True,
                fetcher=_not_found,
            )
            self.assertIsNone(res3)
            self.assertTrue(any("暂未发布正式版本" in msg for _lvl, msg in logs))
        finally:
            remove()


if __name__ == "__main__":
    unittest.main()
