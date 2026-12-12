import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools import audit


class AuditTests(unittest.TestCase):
    def test_runner_post_task_entries_and_ocr_still_report_unrelated_mistakes(self):
        direct = audit.runner_entries(audit.ROOT / "src/app/runner.py")
        self.assertTrue({"_OCRScan", "Task_Operation", "Game_Recover"} <= direct)
        nodes = audit.load_nodes([])
        self.assertTrue(direct <= nodes.keys())
        self.assertRegex("总战力 12345", nodes["_OCRScan"]["expected"])
        sample = {name: nodes[name] for name in direct}
        sample["Unused"] = {"recognition": "OCR"}
        notes = []
        audit.check_nodes(sample, set(), set(), set(), [], notes)
        audit.find_unused(sample, direct, set(), notes)
        self.assertTrue(any("[节点] Unused" in note for note in notes))
        self.assertTrue(any("[OCR] Unused" in note for note in notes))
        self.assertFalse(any(name in note for name in direct for note in notes))

    def test_templates_match_paths_exactly_including_option_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            images = root / "image"
            (images / "battle").mkdir(parents=True)
            for name in ("victory.png", "battle/victory.png", "option.png"):
                (images / name).touch()
            pipeline = root / "pipeline"
            pipeline.mkdir()
            (pipeline / "test.json").write_text(json.dumps({
                "Start": {
                    "recognition": "And",
                    "all_of": [{"recognition": "TemplateMatch", "template": "battle/victory.png"}],
                }
            }), encoding="utf-8")
            interface = root / "interface.json"
            interface.write_text(json.dumps({
                "task": [{"entry": "Start"}],
                "option": {"Test": {"cases": [{
                    "pipeline_override": {
                        "Start": {"recognition": "FeatureMatch", "template": ["./option.png"]}
                    }
                }]}},
            }), encoding="utf-8")

            output = io.StringIO()
            with patch.multiple(audit, PIPELINE_DIR=pipeline, IMAGE_DIR=images, INTERFACE=interface), \
                 patch.object(audit, "load_jsonc", wraps=audit.load_jsonc) as load, redirect_stdout(output):
                self.assertEqual(audit.main(["-v"]), 0)
            self.assertIn("[资源] 图片 victory.png", output.getvalue())
            self.assertNotIn("[资源] 图片 battle/victory.png", output.getvalue())
            self.assertNotIn("[资源] 图片 option.png", output.getvalue())
            self.assertEqual(sum(call.args == (interface,) for call in load.call_args_list), 1)
