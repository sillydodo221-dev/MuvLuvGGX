import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from muv import env, stop
from muv.spending import _records, spend_record
from muv.device import Box, Device
from muv.quest import level_page, detail_page, prep_page, story_page, story_choices, stage_id, stage_advances, stage_node
from muv.actions.quest import QuestRefreshMain, QuestStart, QuestStoryControl, QuestStoryAdvance, QuestSettle, STORY_UNKNOWN, QUEST_TARGET, QUEST_REFRESH_RETRIES, QUEST_SELECTED


def word(text, x=100, y=25):
    return text, Box([x,y,180,26])


DETAIL = [word('主线关卡'),word('4-19',1124,611),word('开始关卡',1090,650)]
PREP = [word('关卡准备'),word('主线关卡【NORMAL】',716,149),word('4-19',986,152),word('出击',1100,660)]
LEVEL = [word('主线关卡',760,290)]


class QuestVisionTests(unittest.TestCase):
    def test_main_title_is_not_enough_to_mean_level_list(self):
        self.assertTrue(detail_page(DETAIL))
        self.assertFalse(level_page(DETAIL))
        self.assertTrue(level_page(LEVEL))
        self.assertFalse(detail_page(LEVEL))
        self.assertTrue(prep_page(PREP))
        self.assertEqual(stage_id(PREP, prep=True),'4-19')
        self.assertEqual(stage_id([word('主线关卡【NORMAL】4-19',716,149)], prep=True),'4-19')
        self.assertEqual(stage_id([word('4-15',50,680),word('4-19',1110,603)]),'4-19')

    def test_partial_detail_number_does_not_fall_back_to_timeline_or_reward(self):
        texts = [
            word('主线关卡'), word('5-1', 168, 680), word('5-4', 492, 678),
            word('通关5-8即可获得！', 657, 547), word('5-', 1124, 611),
            word('开始关卡', 1094, 657),
        ]
        self.assertTrue(detail_page(texts))
        self.assertIsNone(stage_id(texts))

    def test_dialogue_cue_cannot_override_known_page_and_open_game_menu(self):
        image=np.zeros((720,1280,3),dtype=np.uint8);image[:85,1190:]=[255,160,30]
        dialogue=[word('剧情台词内容在这里',200,580)]
        self.assertTrue(story_page(image,dialogue))
        for known in (DETAIL,PREP,LEVEL,[word('总战力')],[word('各项设置'),word('输入兑换码')]):
            self.assertFalse(story_page(image,known+dialogue))
        self.assertFalse(story_page(image,[]))

    def test_only_round_counter_is_limited_not_per_stage_actions(self):
        nodes=env.read_json(env.PIPELINE_DIR/'quest_main.json')
        self.assertEqual(nodes['Quest_Round']['max_hit'],1)
        self.assertNotIn('Quest_ForceStart',nodes)
        for name,node in nodes.items():
            if name!='Quest_Round': self.assertNotIn('max_hit',node,name)
        self.assertIn('Quest_BackToList',nodes['Quest_StoryReward']['next'])
        self.assertNotIn('Quest_Finish',nodes['Quest_StoryWait']['next'])
        # 推关中途节点失败走 Resume_QuestStage（直接回到 Quest_ToLevel），避免重撞 Quest_Round.max_hit 死循环
        self.assertEqual(nodes['Quest_StoryClick']['on_error'], ['Resume_QuestStage'])
        self.assertIn('Quest_Finish', nodes['Quest_Main']['next'])


    def test_real_pink_choices_exclude_caution_and_include_short_names(self):
        fixture = Path(__file__).parent / 'fixtures/quest_choices.png'
        if not fixture.is_file():
            self.skipTest('需要本机游戏截图')
        image=np.zeros((720,1280,3),dtype=np.uint8)
        image[220:500,590:1280]=np.array(Image.open(fixture).convert('RGB'))[:,:,::-1]
        words=[word('CAUTION',885,235),word('该选项将会对后续的剧情产生影响',740,267),
               word('拉米',642,343),word('白奈',642,427)]
        self.assertEqual([text for text,_ in story_choices(image,words)],['拉米','白奈'])
        fallback=story_choices(image,words[:2])
        self.assertEqual(len(fallback),2)
        self.assertTrue(330 <= fallback[0][1].center()[1] < 395)
        self.assertTrue(stage_advances('4-20','4-19'))
        self.assertTrue(stage_advances('5-1','4-30'))
        self.assertFalse(stage_advances('4-18','4-19'))


class QuestActionTests(unittest.TestCase):
    def setUp(self):
        stop.reset_stop()
        QUEST_TARGET.clear()
        _records.clear()
        QUEST_SELECTED.clear()
        QUEST_REFRESH_RETRIES.clear()
        self.next=[]
        self.ctx=SimpleNamespace(tasker=SimpleNamespace(stopping=False),
             set_anchor=lambda name, target: self.next.append((name, target)) or True)
        self.args=SimpleNamespace(task_detail=SimpleNamespace(task_id=7281),custom_action_param={'kind':'go'})
        self.image=np.zeros((720,1280,3),dtype=np.uint8)

    def test_refresh_really_exits_detail_and_verifies_list_before_next_round(self):
        frames=iter([DETAIL,LEVEL,LEVEL]);clicks=[]
        game=SimpleNamespace(shot=lambda:self.image,ocr=lambda *a,**kw:next(frames),
             back=lambda *a:clicks.append('back'),on_main_page=lambda t:False,texts=Device.texts)
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',return_value=False),patch('muv.actions.quest.sleep'):
            self.assertTrue(QuestRefreshMain().run(self.ctx,self.args))
        self.assertEqual(clicks,['back'])

    def test_popup_is_cleared_then_fresh_frame_used_for_return_route(self):
        frames=iter([[],DETAIL,LEVEL,LEVEL]);clicks=[]
        game=SimpleNamespace(shot=lambda:self.image,ocr=lambda *a,**kw:next(frames),
             back=lambda *a:clicks.append('back'),on_main_page=lambda t:False,texts=Device.texts)
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',side_effect=[True,False,False,False]),patch('muv.actions.quest.sleep'):
            self.assertTrue(QuestRefreshMain().run(self.ctx,self.args))
        self.assertEqual(clicks,['back'])

    def test_story_handler_routes_prep_to_team_without_clicking_menu(self):
        game=SimpleNamespace(shot=lambda:self.image,ocr=lambda *a,**kw:PREP)
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',return_value=False):
            self.assertTrue(QuestStoryControl().run(self.ctx,self.args))
        self.assertEqual(self.next[-1][1],'Quest_TeamSetup')

    def test_sortie_cannot_repeat_before_result_is_verified(self):
        clicks = []
        game = SimpleNamespace(ocr=lambda **_: PREP, tap=lambda *args: clicks.append(args), texts=Device.texts)
        with patch("muv.actions.quest.Device", return_value=game):
            self.assertTrue(QuestStart().run(self.ctx, self.args))
            self.assertFalse(QuestStart().run(self.ctx, self.args))
        self.assertEqual(len(clicks), 1)

    def test_confirmed_sortie_is_not_repeated_after_pipeline_resume(self):
        clicks = []
        game = SimpleNamespace(ocr=lambda **_: PREP, tap=lambda *args: clicks.append(args), texts=Device.texts)
        self.ctx.get_node_data = lambda name: {"max_hit": 3} if name == "Quest_Round" else {}
        with patch("muv.actions.quest.Device", return_value=game):
            self.assertTrue(QuestStart().run(self.ctx, self.args))
            spend_record(self.ctx, self.args, "quest").confirm()
            self.assertTrue(QuestStart().run(self.ctx, self.args))
            self.assertEqual(self.next[-2][1], "Quest_Finish")
            game.ocr = lambda **_: DETAIL
            self.assertFalse(QuestStart().run(self.ctx, self.args))
        self.assertEqual(len(clicks), 1)

    def test_partial_detail_number_allows_sortie_on_confirmed_prep_page(self):
        tid = self.args.task_detail.task_id
        QUEST_TARGET[tid] = '5-3'
        detail = [
            word('主线关卡'), word('5-1', 168, 680), word('5-4', 492, 678),
            word('5-', 1124, 611), word('开始关卡', 1094, 657),
        ]
        prep = [
            word('关卡准备'), word('主线关卡【NORMAL】', 716, 149),
            word('5-4', 986, 152), word('出击', 1134, 663),
        ]
        game = SimpleNamespace(ocr=Mock(side_effect=[detail, prep]), tap=Mock(), back=Mock())
        with patch('muv.actions.quest.Device', return_value=game):
            self.args.custom_action_param = {'kind': 'battle'}
            self.assertTrue(QuestStart().run(self.ctx, self.args))
            self.assertIsNone(QUEST_TARGET[tid])
            self.args.custom_action_param = {'kind': 'go'}
            self.assertTrue(QuestStart().run(self.ctx, self.args))
        game.back.assert_not_called()
        self.assertEqual(game.tap.call_count, 2)
        self.assertEqual(game.tap.call_args.args[:2], prep[-1][1].center())
        self.assertEqual(QUEST_TARGET[tid], '5-4')
        self.assertEqual(self.next, [('Quest_BattleEnd', 'Quest_BattleEnd'),
                                     ('Quest_BattleSkip', 'Quest_BattleSkip')])


    def test_open_story_controls_are_not_closed_again(self):
        words=[word('跳过',900,20),word('自动',1000,20)]
        clicks=[]
        game=SimpleNamespace(shot=lambda:self.image,ocr=lambda *a,**kw:words,has=Device.has,
                             tap=lambda *args:clicks.append(args))
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',return_value=False):
            self.assertTrue(QuestStoryControl().run(self.ctx,self.args))
        self.assertEqual(len(clicks),1)
        self.assertNotEqual(clicks[0][:2],(1250,38))

    def test_unknown_story_screen_is_bounded_and_never_clicks_menu(self):
        STORY_UNKNOWN[self.args.task_detail.task_id]=29
        game=SimpleNamespace(shot=lambda:self.image,ocr=lambda *a,**kw:[],has=Device.has)
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',return_value=False):
            self.assertFalse(QuestStoryAdvance().run(self.ctx,self.args))

    def test_frozen_story_frame_tries_skip_then_triggers_force_restart(self):
        from muv import state
        from muv.actions.quest import STORY_LAST_THUMB, STORY_STATIC_SINCE, STORY_TRIED_SKIP
        tid = self.args.task_detail.task_id
        STORY_UNKNOWN[tid] = 0
        STORY_LAST_THUMB.pop(tid, None)
        STORY_STATIC_SINCE.pop(tid, None)
        STORY_TRIED_SKIP.pop(tid, None)
        state.put("force_restart_next", False)
        clicks = []
        frame = np.full((720, 1280, 3), 80, dtype=np.uint8)
        game = SimpleNamespace(shot=lambda: frame, ocr=lambda *a, **kw: [], has=Device.has,
                               tap=lambda *args: clicks.append(args))
        clock = [100.0]
        with patch('muv.actions.quest.Device', return_value=game), \
             patch('muv.actions.quest.close_blocker', return_value=False), \
             patch('muv.actions.quest.sleep'), \
             patch('muv.actions.quest.time.monotonic', side_effect=lambda: clock[0]):
            self.assertTrue(QuestStoryAdvance().run(self.ctx, self.args))   # t=100: record thumb
            clock[0] = 106.0
            self.assertTrue(QuestStoryAdvance().run(self.ctx, self.args))   # t=106: >=5s try skip
            self.assertEqual(clicks[0][:2], (836, 42))
            clock[0] = 113.0
            self.assertFalse(QuestStoryAdvance().run(self.ctx, self.args))  # t=113: >=12s force restart
            self.assertTrue(state.get("force_restart_next"))
        state.put("force_restart_next", False)


    def test_next_stage_reuses_main_page_without_back_or_menu_click(self):
        self.args.custom_action_param={'phase':'after'}
        QUEST_TARGET[self.args.task_detail.task_id]='4-19'
        fresh=[word('主线关卡'),word('4-20',1110,603),word('开始关卡',1100,650)]
        game=SimpleNamespace(shot=lambda:self.image,ocr=lambda *a,**kw:fresh)
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',return_value=False):
            self.assertTrue(QuestRefreshMain().run(self.ctx,self.args))
        self.args.custom_action_param={'phase':'round'}
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',return_value=False):
            self.assertTrue(QuestRefreshMain().run(self.ctx,self.args))
        self.assertEqual(self.next[-1][1],'Quest_CheckType')

    def test_wrong_prep_stage_refreshes_within_round_without_starting_old_stage(self):
        QUEST_TARGET[self.args.task_detail.task_id]='4-20'
        backs=[]
        game=SimpleNamespace(ocr=lambda **_:PREP,back=lambda delay:backs.append(delay),texts=Device.texts)
        with patch('muv.actions.quest.Device',return_value=game):
            self.assertTrue(QuestStart().run(self.ctx,self.args))
        self.assertEqual(len(backs),2)
        self.assertEqual(self.next[-2:], [('Quest_BattleEnd', 'Quest_ToLevel'),
                                          ('Quest_BattleSkip', 'Quest_BattlePrep_NoSkip')])


    def test_only_stale_detail_page_uses_exit_refresh(self):
        self.args.custom_action_param={'phase':'after'}
        QUEST_TARGET[self.args.task_detail.task_id]='4-19'
        frames=iter([DETAIL]*4+[LEVEL,LEVEL]);backs=[]
        game=SimpleNamespace(shot=lambda:self.image,ocr=lambda *a,**kw:next(frames),
             back=lambda delay:backs.append(delay),on_main_page=lambda t:False,texts=Device.texts)
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',return_value=False),patch('muv.actions.quest.sleep'):
            self.assertTrue(QuestRefreshMain().run(self.ctx,self.args))
        self.assertEqual(len(backs),1)

    def test_defeat_returns_home_instead_of_clicking_rechallenge(self):
        clicks=[]
        game=SimpleNamespace(ocr=lambda **_:[word('再战',1100,650),word('返回主页',25,650)],
             shot=lambda:self.image,clear_popups=lambda image:image,tap=lambda *args:clicks.append(args))
        with patch('muv.actions.quest.Device', return_value=game), patch('muv.actions.quest.save_frame') as save:
            self.assertTrue(QuestSettle().run(self.ctx, self.args))
            save.assert_not_called()
        self.assertEqual(self.next[-1][1],'Quest_Finish')
        self.assertLess(clicks[0][0],300)


    def test_settlement_template_and_optional_screenshot_use_the_popup_free_frame(self):
        blocked, fresh = object(), object()
        game = SimpleNamespace(
            shot=Mock(return_value=blocked),
            clear_popups=Mock(return_value=fresh),
            ocr=Mock(return_value=[word('下一步', 1100, 650)]),
            tap=Mock(),
            settings=SimpleNamespace(step_shots=True),
        )
        self.ctx.run_recognition = Mock(return_value=SimpleNamespace(hit=True))
        with patch('muv.actions.quest.Device', return_value=game), patch('muv.actions.quest.save_frame') as save:
            self.assertTrue(QuestSettle().run(self.ctx, self.args))
        game.clear_popups.assert_called_once_with(blocked)
        game.ocr.assert_called_once_with(fresh, dismiss_popups=False)
        self.ctx.run_recognition.assert_called_once_with('Quest_ResultVictory', fresh)
        self.assertEqual(save.call_args.args[:2], (fresh, 'quest_result.png'))
        self.assertEqual(self.next[-1], ('Quest_BackToList', 'Quest_BackToList'))

    def test_next_node_is_reselected_in_page_without_exiting(self):
        self.args.custom_action_param={'phase':'after'}
        QUEST_TARGET[self.args.task_detail.task_id]='4-19'
        fresh=[word('主线关卡'),word('4-20',600,680),word('4-20',1110,603),word('开始关卡',1100,650)]
        clicks=[]
        game=SimpleNamespace(shot=lambda:self.image,ocr=lambda *a,**kw:fresh,tap=lambda *a:clicks.append(a))
        with patch('muv.actions.quest.Device',return_value=game),patch('muv.actions.quest.close_blocker',return_value=False):
            self.assertTrue(QuestRefreshMain().run(self.ctx,self.args))
        self.assertEqual(len(clicks),1)
        self.assertEqual(clicks[0][:2],(690,655))

    def test_unlimited_ignores_round_limit_but_requires_verified_stage(self):
        self.args.custom_action_param = {"kind": "go", "unlimited": True}
        record = spend_record(self.ctx, self.args, "quest")
        record.count = 100000
        game = SimpleNamespace(ocr=lambda **_: PREP, tap=Mock(), texts=Device.texts)
        with patch("muv.actions.quest.Device", return_value=game):
            self.assertTrue(QuestStart().run(self.ctx, self.args))
            self.assertFalse(QuestStart().run(self.ctx, self.args))
        game.tap.assert_called_once()


if __name__=='__main__':unittest.main()
