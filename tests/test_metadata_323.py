"""Offline regression tests for metadata transport and archive sampling."""
import contextlib
import sqlite3
import struct
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from sunhill_nvr import object_analytics as analytics, baichuan_metadata as bc, mariadb_runtime


class MetadataTests(unittest.TestCase):
    def test_dense_history_center_and_empty_observation(self):
        with contextlib.closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE camera_metadata_history(camera_id INTEGER,stamp_ms INTEGER,objects_json TEXT,session TEXT,PRIMARY KEY(camera_id,stamp_ms))')
            db.executemany('INSERT INTO camera_metadata_history VALUES(?,?,?,?)',[(1,i,'[]' if i==10000 else '[{"id":"1","kind":"person","box":[0,0,1,1]}]','native:cam') for i in range(5000,15001,20)])
            db.execute("INSERT INTO camera_metadata_history VALUES(2,10001,'[]','native:other')")
            db.execute("INSERT INTO camera_metadata_history VALUES(1,10001,'[]','unverified')")
            rows=analytics.history(db,1,10000)
        self.assertEqual(len(rows),128)
        self.assertEqual(rows[63],{'stamp_ms':10000,'objects':[],'session':'native:cam'})
        self.assertEqual(rows[64]['stamp_ms'],10020)
        self.assertEqual(rows[0]['stamp_ms'],8740)
        self.assertEqual(rows[-1]['stamp_ms'],11280)

    def test_writer_reuse_error_no_replay_and_reconnect(self):
        first,second=MagicMock(),MagicMock()
        writer=analytics.MetadataWriter(SimpleNamespace(),5,'baichuan')
        operation=MagicMock(side_effect=[True,True,mariadb_runtime.ConnectionUnusable('secret rtsp://user:password@camera'),True])
        with patch.object(analytics.database,'target',return_value='target'),patch.object(analytics.database,'open_db',side_effect=[first,second]) as connect,patch.object(analytics.time,'monotonic',return_value=10) as clock:
            self.assertTrue(writer.call(operation));self.assertTrue(writer.call(operation));self.assertEqual(connect.call_count,1)
            with self.assertLogs(level='WARNING') as logs:self.assertIsNone(writer.call(operation))
            self.assertNotIn('secret',str(logs.output));self.assertNotIn('password',str(logs.output))
            first.close.assert_called_once();self.assertEqual(operation.call_count,3)
            self.assertIsNone(writer.call(operation));self.assertEqual(operation.call_count,3)
            clock.return_value=11.1;self.assertTrue(writer.call(operation));self.assertEqual(connect.call_count,2)
            self.assertIs(operation.call_args.args[0],second)
            writer.close();second.close.assert_called_once()

    def test_database_failure_does_not_disconnect_camera(self):
        stop=threading.Event();attempts=[];obj={'id':'1','kind':'person','box':[0,0,1,1]}
        def native(url,stop,emit,ready,profile):
            attempts.append(profile);ready();emit(int(time.time()*1000),[obj]);time.sleep(1.05);emit(int(time.time()*1000),[obj]);stop.set()
        class IdleONVIF:
            def __init__(self,url):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def run(self,stop,emit,ready):stop.wait(3)
        def db(*args,**kwargs):
            m=MagicMock();m.execute.return_value.fetchone.return_value=None;return m
        with patch.object(analytics.database,'target',return_value='target'),patch.object(analytics.database,'open_db',side_effect=db),patch.object(analytics.native_capabilities,'supported',return_value={'baichuan_boxes'}),patch.object(analytics.workers,'writes_permitted',return_value=True),patch.object(analytics.onvif_metadata,'Client',IdleONVIF),patch.object(analytics.baichuan_metadata,'run',side_effect=native),patch.object(analytics,'status',return_value=True),patch.object(analytics,'snapshot',side_effect=[mariadb_runtime.ConnectionUnusable('private'),True]) as snap:
            with self.assertLogs(level='WARNING') as logs:analytics.run_camera(SimpleNamespace(),5,'rtsp://camera/main',stop)
        self.assertEqual(attempts,['sub']);self.assertEqual(snap.call_count,2);self.assertIn('database=ConnectionUnusable',str(logs.output))

    def test_confirmed_baichuan_idle_not_transport_failure(self):
        stop=threading.Event();clock=[0];count=[0];parser=MagicMock();parser.last_video_at=None;parser.buffer=b''
        parser.feed.side_effect=[[(1000,'empty',[])],[],[]]
        def read(*args):
            count[0]+=1;clock[0]+=(1 if count[0]==1 else 40)
            if count[0]==3:stop.set()
            parser.last_video_at=clock[0]  # Complete video continues between marks.
            return struct.pack('<I',0x31303031)
        with patch.object(bc.camera_control,'Reolink'),patch.object(bc.bc,'Baichuan'),patch.object(bc,'preview_request',return_value=1),patch.object(bc,'read_preview',side_effect=read),patch.object(bc,'Media',return_value=parser),patch.object(bc.time,'monotonic',side_effect=lambda:clock[0]):
            ready=MagicMock();emit=MagicMock();bc.run('rtsp://camera/main',stop,emit,ready)
        self.assertEqual(count[0],3);ready.assert_called_once();emit.assert_called_once_with(1000,[])

    def test_unconfirmed_profile_still_bounded(self):
        stop=threading.Event();clock=[0];parser=MagicMock();parser.last_video_at=None;parser.buffer=b'';parser.feed.return_value=[]
        def read(*args):clock[0]+=31;return struct.pack('<I',0x31303031)
        with patch.object(bc.camera_control,'Reolink'),patch.object(bc.bc,'Baichuan'),patch.object(bc,'preview_request',return_value=1),patch.object(bc,'read_preview',side_effect=read),patch.object(bc,'Media',return_value=parser),patch.object(bc.time,'monotonic',side_effect=lambda:clock[0]):
            with self.assertRaisesRegex(bc.bc.ProtocolError,'no native AI Mark data'):bc.run('rtsp://camera/main',stop,MagicMock(),MagicMock())
