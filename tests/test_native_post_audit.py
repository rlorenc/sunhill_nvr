import contextlib,json,sqlite3,struct,tempfile,threading,unittest
from datetime import datetime,timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sunhill_nvr import archive,database,security,camera_events,object_analytics,metadata_retention,camera_discovery,baichuan_metadata,onvif_events
from test_rtsp_integration import Camera
from test_baichuan_metadata import CAPTURE

class AuditTests(unittest.TestCase):
    def test_both_supervisors_admit_more_than_32_cameras_in_batches(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'db.sqlite';db=database.open_db(path,create=True)
            security.initialize(db);database.migrate(db);archive.initialize(db)
            with db:
                for cid in range(1,42):
                    db.execute('INSERT INTO cameras VALUES(?,?,?,1)',(cid,f'cam{cid}',f'Cam {cid}'))
                    db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(?,?,'rtsp')",(cid,'rtsp://192.168.1.2/main'))
            db.close()
            for module in (camera_events,object_analytics):
                with self.subTest(module=module.__name__):
                    started=[];batches=[];stop=threading.Event()
                    class FakeThread:
                        def __init__(self,target,args,daemon):self.cid=args[1]
                        def start(self):started.append(self.cid)
                        def is_alive(self):return True
                    def tick(*_):
                        batches.append(len(started))
                        if len(batches)==7:stop.set()
                    with patch.object(module.threading,'Thread',FakeThread),patch.object(stop,'wait',side_effect=tick),patch('sunhill_nvr.workers.writes_permitted',return_value=True):
                        module.supervise(SimpleNamespace(database=path),stop)
                    self.assertEqual(started,list(range(1,42)))
                    self.assertEqual(batches,[8,16,24,32,40,41,41])
    def test_discovery_url_not_in_argv_and_real_rtsp(self):
        url='rtsp://admin:secret%40password@192.168.1.2/main'
        with patch.object(camera_discovery.subprocess,'run',return_value=SimpleNamespace(stdout=b'{"streams":[{"codec_name":"h264","width":64,"height":48}]}')) as run:
            self.assertTrue(camera_discovery.probe(url));args,kw=run.call_args
            self.assertNotIn('secret',' '.join(args[0]));self.assertEqual(kw['input'],url.encode());self.assertEqual(args[0][-2:],['-/i','/dev/stdin'])
        camera=Camera(continuous=True)
        try:
            self.assertTrue(camera_discovery.probe(f'rtsp://127.0.0.1:{camera.port}/cam'))
            self.assertTrue(camera.played.is_set())
        finally:camera.close()
    def test_baichuan_unknown_dimensions_not_guessed(self):
        def tlv(t,data):return struct.pack('<BH',t,len(data))+data
        # Marker and one person box, but no declared AI processing frame size.
        payload=tlv(1,b'\x01\x08'+b'\0'*9)+tlv(1,tlv(3,tlv(4,struct.pack('<5H',10,20,30,40,90))))
        raw=tlv(255,payload)
        self.assertEqual(baichuan_metadata.decode_boxes(raw,False),('undecoded',[],None))
        # Use only the size previously observed on this same preview session.
        self.assertEqual(baichuan_metadata.decode_boxes(CAPTURE,False)[2],(896,480))
        state,boxes,size=baichuan_metadata.decode_boxes(raw,False,(640,360))
        # The wire format in this synthetic uncompressed branch may be opaque;
        # it must never introduce the historical 896x480 fallback.
        self.assertEqual(size,(640,360));self.assertNotEqual(size,(896,480))
    def test_metadata_markers_respect_events_option_and_retention(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);security.initialize(db);database.migrate(db);archive.initialize(db)
        url='rtsp://192.168.1.2/main'
        with db:
            db.execute("INSERT INTO cameras VALUES(1,'cam','Cam',1)");db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,?,'rtsp')",(url,))
        obj={'id':'1','kind':'person','box':[.1,.1,.2,.2]}
        with patch('sunhill_nvr.workers.writes_permitted',return_value=True):
            for stamp,objects in ((100000,[obj]),(101000,[obj]),(102000,[]),(104000,[obj])):
                object_analytics.snapshot(db,1,url,stamp,objects,'onvif:session',received=stamp)
            self.assertEqual(db.execute('SELECT started_at,ended_at,event_type,source FROM event_markers ORDER BY started_at').fetchall(),[(100,101,'person','camera-object'),(104,104,'person','camera-object')])
            with db:camera_events.save_options(db,1,{'enabled':False,'types':[]})
            object_analytics.snapshot(db,1,url,105000,[obj],'onvif:session',received=105000)
            self.assertEqual(db.execute('SELECT MAX(ended_at) FROM event_markers').fetchone()[0],104)
            metadata_retention.reconcile(db,guard=lambda:True,complete=True,now=100000)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM event_markers').fetchone()[0],0)
    def test_unrelated_rotation_range_skips_coverage_scan(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);security.initialize(db);database.migrate(db);archive.initialize(db)
        with db:
            db.execute("INSERT INTO cameras VALUES(1,'cam','Cam',1)")
            db.execute("INSERT INTO camera_metadata_history VALUES(1,100000,'[]','native:test')")
        statements=[];db.set_trace_callback(statements.append)
        with patch('sunhill_nvr.workers.writes_permitted',return_value=True):
            metadata_retention.reconcile(db,guard=lambda:True,removed=[('cam',datetime.fromtimestamp(200,timezone.utc).isoformat(),None,10)],now=100000)
        self.assertFalse(any('SELECT utc_first,utc_second,duration FROM recordings' in q for q in statements))
        self.assertEqual(db.execute('SELECT COUNT(*) FROM camera_metadata_history').fetchone()[0],1)
