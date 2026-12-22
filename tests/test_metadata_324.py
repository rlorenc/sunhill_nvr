"""Known native profiles survive idle periods without inventing observations."""
import struct
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sunhill_nvr import baichuan_metadata as bc, object_analytics as analytics


class KnownProfileTests(unittest.TestCase):
    def test_known_profile_first_observation_after_long_idle(self):
        stop=threading.Event(); clock=[0]; calls=[0]
        parser=MagicMock();parser.last_video_at=None; parser.buffer=b''; parser.video_seen=True
        obj={'id':'0','kind':'person','box':[0,0,1,1]}
        parser.feed.side_effect=[[],[],[],[(123000,'boxes',[obj])],[(124000,'empty',[])]]
        def read(*args):
            calls[0]+=1; clock[0]+=31
            if calls[0]==5:stop.set()
            parser.last_video_at=clock[0]  # Complete video continues between marks.
            return struct.pack('<I',0x31303031)
        ready=MagicMock(); emit=MagicMock()
        with patch.object(bc.camera_control,'Reolink'),patch.object(bc.bc,'Baichuan'),patch.object(bc,'preview_request',return_value=1),patch.object(bc,'read_preview',side_effect=read),patch.object(bc,'Media',return_value=parser),patch.object(bc.time,'monotonic',side_effect=lambda:clock[0]):
            bc.run('rtsp://camera/main',stop,emit,ready,'main',known_profile=True)
        self.assertEqual(calls[0],5); ready.assert_called_once()
        self.assertEqual([x.args for x in emit.call_args_list],[(123000,[obj]),(124000,[])])

    def test_proven_capability_without_video_still_falls_back(self):
        stop=threading.Event(); clock=[0]
        # An acknowledgement or audio-only stream is not evidence that the
        # selected preview is delivering video frames.
        def read(*args):
            clock[0]+=31
            return b'<body/>'
        with patch.object(bc.camera_control,'Reolink'),patch.object(bc.bc,'Baichuan'),patch.object(bc,'preview_request',return_value=1),patch.object(bc,'read_preview',side_effect=read),patch.object(bc.time,'monotonic',side_effect=lambda:clock[0]):
            with self.assertRaisesRegex(bc.bc.ProtocolError,'no native AI Mark data'):
                bc.run('rtsp://camera/main',stop,MagicMock(),MagicMock(),'main',known_profile=True)

    def test_video_evidence_requires_a_complete_media_frame(self):
        parser=bc.Media(); payload=b'1234'
        frame=struct.pack('<I4sIIII',0x63643130,b'H264',len(payload),0,1000,0)+payload+b'\0'*4
        self.assertEqual(list(parser.feed(frame[:24],1000)),[])
        self.assertFalse(parser.video_seen)
        self.assertEqual(list(parser.feed(frame[24:],1000)),[])
        self.assertTrue(parser.video_seen)

    def test_known_profile_does_not_swallow_real_io_error(self):
        stop=threading.Event(); parser=MagicMock();parser.last_video_at=None; parser.buffer=b''; parser.feed.return_value=[]
        ready=MagicMock(); emit=MagicMock()
        with patch.object(bc.camera_control,'Reolink'),patch.object(bc.bc,'Baichuan'),patch.object(bc,'preview_request',return_value=1),patch.object(bc,'read_preview',side_effect=TimeoutError('socket deadline')),patch.object(bc,'Media',return_value=parser):
            with self.assertRaises(TimeoutError):bc.run('rtsp://camera/main',stop,emit,ready,'main',known_profile=True)
        ready.assert_not_called(); emit.assert_not_called()

    def test_worker_proven_main_and_real_failure_fallback(self):
        stop=threading.Event(); profiles=[]
        obj={'id':'0','kind':'person','box':[0,0,1,1]}
        def native(url,stop,emit,ready,profile,*,known_profile=False):
            profiles.append((profile,known_profile))
            if profile=='main':raise TimeoutError('socket deadline')
            ready();emit(int(time.time()*1000),[obj]);stop.set()
        class IdleONVIF:
            def __init__(self,url):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def run(self,stop,emit,ready):stop.wait(3)
        def db(*args,**kwargs):
            m=MagicMock();m.execute.return_value.fetchone.return_value=None;return m
        with patch.object(analytics.database,'target',return_value='target'),patch.object(analytics.database,'open_db',side_effect=db),patch.object(analytics.native_capabilities,'supported',return_value={'baichuan_boxes','baichuan_main_boxes'}),patch.object(analytics.workers,'writes_permitted',return_value=True),patch.object(analytics.onvif_metadata,'Client',IdleONVIF),patch.object(analytics.baichuan_metadata,'run',side_effect=native),patch.object(analytics,'status',return_value=True),patch.object(analytics,'snapshot',return_value=True) as snap:
            with self.assertLogs(level='WARNING'):analytics.run_camera(SimpleNamespace(),4,'rtsp://camera/main',stop)
        self.assertEqual(profiles,[('main',True),('sub',False)])
        self.assertEqual(snap.call_count,1)
