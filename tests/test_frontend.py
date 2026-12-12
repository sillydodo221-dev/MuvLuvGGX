"""Portable interface assets and per-instance capture pacing."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import build_portable
from muv import device, env


class FrontendTests(unittest.TestCase):
    def test_notices_languages_and_icons(self):
        interface = json.loads(env._strip_jsonc((ROOT / "interface.json").read_text("utf8")))
        self.assertEqual(interface["icon"], "resource/ui/pink.png")
        self.assertEqual({t["icon"] for t in interface["task"]},
                         {f"resource/ui/icons/{i}.png" for i in build_portable.ICONS})
        labels = {interface[key] for key in ("welcome", "description", "title", "label")}
        for group in ("task", "controller", "resource", "option", "preset"):
            items = interface[group]
            for entry in items.values() if isinstance(items, dict) else items:
                for row in [entry, *entry.get("cases", [])]:
                    for key in ("label", "description"):
                        if row.get(key):
                            labels.add(row[key])
        date = next(t for t in interface["task"] if t["name"] == "学园约会")
        self.assertIn("测试版", date["description"])
        self.assertEqual(date["label"], "学园约会（测试版）")
        for code, folder, heading, beta in (
            ("zh_cn", "", "免责声明", "测试版"),
            ("zh_tw", "zh-Hant", "免責", "測試版"),
            ("en_us", "en-US", "Disclaimer", "Beta"),
            ("ja_jp", "ja-JP", "免責事項", "テスト版"),
            ("ko_kr", "ko-KR", "면책 조항", "테스트 버전"),
        ):
            with self.subTest(code=code):
                locale = json.loads((ROOT / interface["languages"][code]).read_text("utf8"))
                self.assertFalse(labels - locale.keys())
                self.assertIn(beta, locale[date["description"]])
                rel = f"resource/announcement/{folder}/notice.md" if folder else "resource/announcement/使用须知.md"
                self.assertIn(rel, build_portable.PORTABLE_STATIC_FILES)
                notice = (ROOT / rel).read_text("utf8")
                self.assertIn(heading, notice.splitlines()[0])
                self.assertIn(heading, notice.split("\n", 1)[1])
                self.assertIn("Muv-Luv.exe", notice)

    def test_capture_pacing_reads_updated_instance_and_preserves_cli(self):
        with TemporaryDirectory() as tmp, patch.object(env, "INSTANCES_DIR", Path(tmp)), \
                patch.dict(os.environ, MUV_CAPTURE_FPS="30", MFA_INSTANCE_ID="a1"), \
                patch.object(device, "sleep") as sleep, patch.object(device.time, "monotonic") as clock:
            pacer = device.CapturePacer()
            path = Path(tmp, "a1.json")
            path.write_text('{"UI.LiveView.RefreshRate": 1}', "utf8")
            clock.return_value = 0
            pacer.wait()
            clock.return_value = 0.1
            pacer.wait()
            self.assertAlmostEqual(sleep.call_args.args[0], 0.9)
            sleep.reset_mock()
            path.write_text('{"UI.LiveView.RefreshRate": 10}', "utf8")
            clock.return_value = 2
            pacer.wait()
            clock.return_value = 2.01
            pacer.wait()
            self.assertAlmostEqual(sleep.call_args.args[0], 0.09)
            del os.environ["MUV_CAPTURE_FPS"]
            pacer.wait()
            sleep.assert_called_once()
