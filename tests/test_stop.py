"""停止后能再次运行任务；不需要连接模拟器。"""

import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from maa.event_sink import NotificationType
from muv import state, stop
from muv.actions.guard import GuardSink
from muv.device import Device
from muv.recover import is_story_dialogue


class StopTests(unittest.TestCase):
    def setUp(self):
        self.saved_guard = dict(state.GUARD)
        self.saved_stop = dict(stop._STATE)
        stop.reset_stop()
        stop.bind_context(None)

    def tearDown(self):
        stop.bind_context(None)
        stop._STATE.update(self.saved_stop)
        state.GUARD.update(self.saved_guard)

    def test_framework_stop_interrupts_long_wait(self):
        stop.bind_context(SimpleNamespace(tasker=SimpleNamespace(stopping=True)))
        with self.assertRaises(stop.StopRequested):
            stop.sleep(30)
        self.assertTrue(stop.stop_requested())

    def test_next_action_cannot_clear_same_task_stop(self):
        stop.begin_task(12)
        stop.request_stop()
        stop.begin_task(12)
        with self.assertRaises(stop.StopRequested):
            stop.check_stop()
        stop.begin_task(13)
        stop.check_stop()

    def test_background_thread_does_not_use_action_context(self):
        stop.bind_context(SimpleNamespace(tasker=SimpleNamespace(stopping=True)))
        observed = []

        def background():
            stop.check_stop()
            observed.append(stop.context())

        worker = threading.Thread(target=background)
        worker.start()
        worker.join(timeout=2)
        self.assertEqual(observed, [None])

    def test_stop_event_pauses_guard_until_real_task_starts(self):
        sink = GuardSink()
        for notification in (NotificationType.Starting, NotificationType.Succeeded):
            sink.on_tasker_task(None, notification,
                                SimpleNamespace(entry="MaaTaskerPostStop", task_id=22))
            self.assertTrue(stop.stop_requested())
            self.assertTrue(state.is_paused())
        sink.on_tasker_task(None, NotificationType.Starting,
                            SimpleNamespace(entry="Sim_Run", task_id=23))
        self.assertFalse(stop.stop_requested())
        self.assertFalse(state.is_paused())

    def test_home_menu_is_not_a_ready_home_page(self):
        game = Device.__new__(Device)
        home = [(word, None) for word in ("首页", "社团", "剧情", "关卡", "学员", "总战力", "礼物")]
        self.assertTrue(game.on_main_page(home))
        overlay = home + [(word, None) for word in ("各项设置", "个人资料设置", "返回标题界面")]
        self.assertFalse(game.on_main_page(overlay))

    def test_stage_unlock_time_is_not_story_dialogue(self):
        line = SimpleNamespace(y=542, w=468)
        text = [("将在周四、周六、周日下午8点解锁", line)]
        navigation = [(word, None) for word in ("社团", "剧情", "关卡", "商店")]
        self.assertFalse(is_story_dialogue(text + navigation))
        self.assertTrue(is_story_dialogue([("一段剧情对白，应该按剧情处理", line)]))

    def test_cancelled_capture_does_not_return_stale_frame(self):
        class CancelledCapture:
            succeeded = False

            def wait(self):
                return self

            def get(self):
                raise AssertionError("不能读取取消截图留下的缓存帧")

        game = Device.__new__(Device)
        game.controller = SimpleNamespace(post_screencap=CancelledCapture)
        with self.assertRaises(RuntimeError):
            game.shot()

    def test_scheduler_stop_during_recovery_does_not_resubmit_or_start_next(self):
        from unittest.mock import Mock, patch
        from app.runner import Assistant, TaskSpec
        from muv.log import Logger

        a = Assistant(Logger(echo=False))
        submitted = []

        def post_task(entry, override):
            submitted.append(entry)
            return SimpleNamespace(wait=lambda: None, succeeded=False, get=lambda: SimpleNamespace(nodes=[]))

        a.tasker = SimpleNamespace(post_task=post_task, post_stop=Mock())

        def fake_recover(**_kw):
            a.stop()
            return True

        with patch.object(a, "recover", side_effect=fake_recover) as rec:
            results = a.run_tasks([TaskSpec("Dig_Claim", "dig"), TaskSpec("Sim_Run", "sim")])
        rec.assert_called_once()
        self.assertEqual(submitted, ["Dig_Claim"])
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].ok)
        self.assertTrue(a.stopping)


if __name__ == "__main__":
    unittest.main()
