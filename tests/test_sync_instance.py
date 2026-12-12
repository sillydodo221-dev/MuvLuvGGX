"""sync_instance.py 迁移与参数隔离回归测试。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import sync_instance


class SyncInstanceTests(unittest.TestCase):
    def _sample_tasks(self) -> list[dict]:
        return [
            {
                "name": "采掘领取",
                "entry": "Dig_Claim",
                "icon": "resource/ui/icons/dig.png",
                "description": "新采掘说明",
                "option": ["领取钻石采掘"],
            },
            {
                "name": "主线推关",
                "entry": "Quest_Main",
                "icon": "resource/ui/icons/quest.png",
                "description": "新主线说明",
                "option": ["推关次数", "主线一键编队"],
            },
            {
                "name": "压制战",
                "entry": "Group_Task",
                "icon": "resource/ui/icons/group.png",
                "description": "新压制战说明",
                "option": ["压制战分支"],
            },
            {
                "name": "学园约会",
                "entry": "Date_Task",
                "icon": "resource/ui/icons/date.png",
                "description": "新约会说明",
                "option": ["约会次数", "约会角色1", "约会角色2", "约会角色3", "约会角色4", "约会角色5"],
            },
        ]

    def test_sync_file_runs_both_group_and_ui_migrations_without_short_circuit(self):
        with TemporaryDirectory() as tmp:
            inst = Path(tmp) / "inst.json"
            inst.write_text(
                json.dumps(
                    {
                        "TaskItems": [
                            {
                                "name": "压制战",
                                "entry": "Group_Task",
                                "option": [
                                    {
                                        "name": "压制战分支",
                                        "sub_options": [
                                            {"name": "压制战编队·first", "selected_case": "defense"},
                                        ],
                                    }
                                ],
                            },
                            {
                                "name": "采掘领取",
                                "entry": "Dig_Claim",
                                "icon": "old.png",
                                "description": "旧说明",
                                "option": [
                                    {"name": "领取钻石采掘", "selected_cases": ["enabled"]},
                                    {"name": "钻石采掘次数", "selected_case": "2"},
                                ],
                            },
                            {
                                "name": "主线推关",
                                "entry": "Quest_Main",
                                "option": [{"name": "一键配队", "selected_case": "平衡"}],
                            },
                            {
                                "name": "学园约会",
                                "entry": "Date_Task",
                                "option": [
                                    {"name": "约会次数", "selected_case": "5 次"},
                                    {"name": "约会校区", "selected_case": "全部校区"},
                                ],
                            },
                        ],
                        "CurrentTasks": ["压制战<|||>Group_Task"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            sync_instance.sync_file(inst, self._sample_tasks())
            updated = json.loads(inst.read_text(encoding="utf-8"))
            by_name = {item["name"]: item for item in updated["TaskItems"]}

            # 1) 压制战旧配队下拉框已迁移
            group_subs = {o["name"]: o for o in by_name["压制战"]["option"][0]["sub_options"]}
            self.assertEqual(group_subs["压制战编队·first"]["selected_cases"], ["enabled"])
            self.assertEqual(group_subs["压制战编队·first"]["sub_options"][0]["selected_case"], "defense")

            # 2) 未被短路：采掘领取与主线推关统一 UI 迁移也同时完成
            dig_opts = by_name["采掘领取"]["option"]
            self.assertEqual(len(dig_opts), 1)
            self.assertEqual(dig_opts[0]["sub_options"][0]["name"], "钻石采掘次数")
            self.assertEqual(by_name["采掘领取"]["icon"], "resource/ui/icons/dig.png")
            self.assertEqual(by_name["主线推关"]["option"][0]["name"], "主线一键编队")
            self.assertEqual(by_name["主线推关"]["option"][0]["sub_options"][0]["selected_case"], "balance")

            # 3) 学园约会旧「约会校区」迁移为 5 个「约会角色1~5」下拉框
            date_opts = by_name["学园约会"]["option"]
            self.assertEqual(
                [o["name"] for o in date_opts],
                ["约会次数", "约会角色1", "约会角色2", "约会角色3", "约会角色4", "约会角色5"],
            )
            self.assertTrue(all(o["selected_case"] == "自动（不指定）" for o in date_opts[1:]))

    def test_sync_file_preserves_selected_single_character_into_slot1(self):
        with TemporaryDirectory() as tmp:
            inst = Path(tmp) / "inst.json"
            inst.write_text(
                json.dumps(
                    {
                        "TaskItems": [
                            {
                                "name": "学园约会",
                                "entry": "Date_Task",
                                "option": [
                                    {"name": "约会次数", "selected_case": "5 次"},
                                    {"name": "约会角色", "selected_case": "刘翠兰"},
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            sync_instance.sync_file(inst, self._sample_tasks())
            updated = json.loads(inst.read_text(encoding="utf-8"))
            date_task = next(i for i in updated["TaskItems"] if i["name"] == "学园约会")
            self.assertEqual(date_task["option"][1], {"name": "约会角色1", "selected_case": "刘翠兰"})
            self.assertEqual(date_task["option"][2], {"name": "约会角色2", "selected_case": "自动（不指定）"})
            self.assertEqual(len(date_task["option"]), 6)

    def test_sync_file_branches_only_never_touches_ui_options_when_group_already_migrated(self):
        with TemporaryDirectory() as tmp:
            inst = Path(tmp) / "inst.json"
            original_data = {
                "TaskItems": [
                    {
                        "name": "压制战",
                        "entry": "Group_Task",
                        "option": [
                            {
                                "name": "压制战分支",
                                "sub_options": [
                                    {"name": "压制战前半战难度"},
                                    {
                                        "name": "压制战编队·first",
                                        "selected_cases": [],
                                        "sub_options": [{"name": "压制战编队方式·first", "selected_case": "power"}],
                                    },
                                    {
                                        "name": "压制战编队·challenge",
                                        "selected_cases": [],
                                        "sub_options": [{"name": "压制战编队方式·challenge", "selected_case": "power"}],
                                    },
                                    {
                                        "name": "压制战编队·rescue",
                                        "selected_cases": [],
                                        "sub_options": [{"name": "压制战编队方式·rescue", "selected_case": "power"}],
                                    },
                                ],
                            }
                        ],
                    },
                    {
                        "name": "主线推关",
                        "entry": "Quest_Main",
                        "description": "旧说明",
                        "option": [{"name": "一键配队", "selected_case": "平衡"}],
                    },
                ]
            }
            raw_before = json.dumps(original_data, ensure_ascii=False, indent=2)
            inst.write_text(raw_before, encoding="utf-8")

            sync_instance.sync_file(inst, self._sample_tasks(), branches_only=True)
            self.assertFalse((Path(tmp) / "inst.json.bak-sync").exists())
            self.assertEqual(inst.read_text(encoding="utf-8"), raw_before)


if __name__ == "__main__":
    unittest.main()
