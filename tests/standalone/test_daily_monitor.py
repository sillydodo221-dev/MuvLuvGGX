from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/"src"))
import numpy as np
from standalone.studio.bridge import StudioBridge
from standalone.contracts import QueueItem,TaskStatus
from standalone.adapters.vision.types import Box,TextMatch
from standalone.games.ggx.live_executor import (_daily_enabled,_daily_pending,_run_live_daily,
    _daily_child_item, LIVE_TASK_HANDLERS, LiveFrame)
from standalone.engine.session import ItemOutcome

class DailyMonitorTests(unittest.TestCase):
    def test_capability_and_explicit_child_authorization(self):
        row=dict(task='daily',item_id='p8',params=dict(allow_children=['sim_main','activity','dig_normal','enhance']))
        plan=dict(schema=1,mode='live',device=dict(serial='fake'),queue=[row])
        with tempfile.TemporaryDirectory() as td:
            b=StudioBridge(data_dir=Path(td))
            try:
                val=b.validate_plan(plan,draft=True)
                self.assertTrue(val['ok'],val)
                auth=val['plan']['authorization']
                self.assertEqual(set(auth['allowed_tasks']),{'daily','sim','dig','activity','enhance'})
                plan['authorization']=auth
                self.assertTrue(b.validate_plan(plan)['ok'])
                auth['allowed_tasks'].remove('dig')
                self.assertFalse(b.validate_plan(plan)['ok'])
                auth['allowed_tasks'].append('dig')
                auth['allowed_capabilities']=[]
                self.assertFalse(b.validate_plan(plan)['ok'])
                b._status='running'
                b._active_interval_ms=1000
                self.assertEqual(b.poll_monitor()['effective_preview_fps'],30)
                b._status='idle'
            finally:b.shutdown()

    def test_distinguish_disabled_and_enabled(self):
        btn=TextMatch('批量领取',Box(1094,649,109,30),.99)
        img=np.zeros((720,1280,3),np.uint8)
        frame=SimpleNamespace(image_bgr=img)
        for color,expected in [((95,37,156),False),((130,45,255),True),((225,225,225),False)]:
            img[640:690,1040:1250]=color
            self.assertEqual(_daily_enabled(frame,btn),expected)

    def test_all_four_verified_deficits_and_propagation(self):
        img=np.zeros((720,1280,3),np.uint8)
        img[240:310,15:150]=(255,155,12)
        def label(text,x,y):
            return TextMatch(text,Box(x-25,y-12,50,24),.99)
        for key,text,task in [('sim_main','模拟战','sim'),('dig_normal','普通采掘','dig'),('activity','课外活动','activity'),('enhance','角色强化','enhance')]:
            with self.subTest(key=key):
                item=QueueItem('p8','daily',{'allow_children':[key]})
                frame=LiveFrame(1,img,'fake','game',(),None,False,None,None)
                frame.texts=(label('每日',80,275),label(text,320,263),label('1/1',500,326))
                self.assertFalse(_daily_pending(frame,key))
                frame.texts=frame.texts[:-1]+(label('0/1',500,326),)
                self.assertTrue(_daily_pending(frame,key))
                child=_daily_child_item(item,key)
                self.assertEqual(child.task,task)
                self.assertFalse(child.params.get('rapid',False))
                self.assertEqual(child.params.get('max_diamonds',0),0)
                if task=='sim':
                    self.assertEqual(child.params['branches'],('main',))
                    self.assertEqual(child.params['main_limit'],1)
                seq=[0]
                def _next_frame(**_kw):
                    seq[0]+=1
                    return LiveFrame(seq[0],img,'fake','game',frame.texts,None,False,None,None)
                live=Mock(total_writes=0,allowed_tasks={'daily',task},allowed_capabilities={'daily.allow_children'},daily_attempted=set())
                live.cancel_token.is_cancelled=False
                live.ensure_home.return_value=(True,frame,2)
                live.tap.return_value=(True,'ok')
                live.capture_and_read.side_effect=_next_frame
                fake=Mock(return_value=ItemOutcome(child.item_id,task,TaskStatus.UNKNOWN,'receipt_missing',1,1,pending_operation_id='hold'))
                with patch.dict(LIVE_TASK_HANDLERS,{task:fake}):
                    res=_run_live_daily(live,item)
                fake.assert_called_once_with(live,child)
                self.assertEqual(res.pending_operation_id,'hold')
                self.assertEqual(res.status,TaskStatus.UNKNOWN)
