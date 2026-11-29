"""Cross-transport tests. Cameras deliver all objects; no decoder permitted."""
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sunhill_nvr import archive,camera_events as events,camera_statistics as stats,database,native_capabilities as caps,object_analytics as a,onvif_events as oe,security
from test_onvif_events import event,pull

URL='rtsp://192.168.1.2/main'
def box(oid='1',kind='person',coords=(.1,.1,.2,.2),**kw):return dict(id=oid,kind=kind,box=list(coords),**kw)

class FusionTests(unittest.TestCase):
    def test_matching_is_one_to_one_and_preserves_original_class_and_plate(self):
        on=[box(plate_number='KR12345'),box('2','vehicle',(.7,.7,.2,.2))]
        bc=[box('1'),box('2'),box('3','animal'),box('4','person',(.5,.5,.2,.2))]
        out=a.merge_objects(on,bc)
        self.assertEqual(len(out),5)
        self.assertEqual(out[0]['plate_number'],'KR12345')
        self.assertEqual(out[0]['box'],on[0]['box']);self.assertEqual(out[0]['id'],'onvif:1')
        self.assertEqual(len({o['id'] for o in out}),len(out))
        self.assertTrue(all(o['tracked'] is False for o in out[2:]))
        self.assertEqual([o['kind'] for o in out].count('animal'),1)
        self.assertEqual(on[0]['id'],'1')
    def test_independent_empty_late_and_disconnected_sources(self):
        f=a.NativeFusion()
        first=f.update('onvif','onvif:one',1000,[box(kind='face')],1000)
        self.assertEqual(first[2],'onvif:one')
        fused=f.update('baichuan','baichuan:sub:two',1100,[box(kind='animal')],1100)
        self.assertEqual({o['kind'] for o in fused[1]},{'face','animal'});self.assertEqual(fused[3],{'face','animal','boxes','baichuan_boxes','baichuan_sub_boxes'})
        cleared=f.update('onvif','onvif:one',1200,[],1200)
        self.assertEqual([o['kind'] for o in cleared[1]],['animal'])
        self.assertIsNone(f.update('baichuan','baichuan:sub:two',1050,[box()],1300))
        f.forget('baichuan')
        self.assertEqual(f.update('onvif','onvif:one',1400,[box(kind='face')],1400)[2],'onvif:one')
        self.assertIsNone(f.update('baichuan','baichuan:main:three',100,[box()],1500))
        self.assertIsNone(f.update('baichuan','baichuan:main:three',100000,[box()],1500))
        self.assertEqual(f.update('onvif','onvif:one',1800,[box()],1800)[2],'onvif:one')
    def test_same_millisecond_native_transitions_and_rate(self):
        rate=a.ObservationRate();f=a.NativeFusion();sid='baichuan:sub:one'
        person=[box()];vehicle=[box(kind='vehicle')]
        self.assertTrue(rate.due(10,person))
        self.assertFalse(rate.due(10.01,[box(coords=(.2,.1,.2,.2))]))
        self.assertTrue(rate.due(10.02,vehicle))
        self.assertTrue(rate.due(10.03,[]))
        self.assertFalse(rate.due(10.04,[]))
        self.assertEqual(f.update('baichuan',sid,1000,person,1000)[1],person)
        self.assertIsNone(f.update('baichuan',sid,1000,person,1000))
        self.assertEqual(f.update('baichuan',sid,1000,vehicle,1000)[1],vehicle)
        self.assertEqual(f.update('baichuan',sid,1000,[],1000)[1],[])
        self.assertIsNone(f.update('baichuan',sid,999,person,1001))

    def test_native_only_same_stamp_merged_history_and_diagnostics(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);security.initialize(db);database.migrate(db);archive.initialize(db)
        with db:
            db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)")
            db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,?,'rtsp')",(URL,))
        f=a.NativeFusion()
        with patch('sunhill_nvr.workers.writes_permitted',return_value=True):
            for source,sid,items in [('onvif','onvif:one',[box(kind='face')]),('baichuan','baichuan:sub:two',[box(kind='vehicle')])]:
                t,objects,session,evidence=f.update(source,sid,1000,items,1000)
                self.assertTrue(a.snapshot(db,1,URL,t,objects,session,received=1000,evidence=evidence))
        self.assertEqual({o['kind'] for o in a.history(db,1,1000)[0]['objects']},{'face','vehicle'})
        self.assertEqual(stats.native_diagnostics(db,1,True,1)['metadata_transport'],'onvif + baichuan/sub')
        self.assertIn('baichuan_sub_boxes',caps.supported(db,1))
        self.assertEqual(db.execute('SELECT event_type FROM event_markers ORDER BY event_type').fetchall(),[('face',),('vehicle',)])
    def test_actual_worker_two_concurrent_transports(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'db';db=database.open_db(path,create=True);security.initialize(db);database.migrate(db);archive.initialize(db)
            with db:
                db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)")
                db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,?,'rtsp')",(URL,))
                caps.record(db,1,{'reolink_alarms'})
            fingerprint=caps.key(db,1);stop=threading.Event();onvif_sent=threading.Event();bc_sent=threading.Event();stamp=int(time.time()*1000)
            class Client:
                def __enter__(self):return self
                def __exit__(self,*_):pass
                def run(self,stop,emit,ready):
                    ready();emit(stamp,[box(kind='face')]);onvif_sent.set()
                    if not bc_sent.wait(5):raise AssertionError('Baichuan blocked by ONVIF')
                    stop.set()
            def preview(url,stop,emit,ready,profile):
                if not onvif_sent.wait(5):raise AssertionError('ONVIF blocked by Baichuan')
                ready();emit(stamp+100,[box(kind='vehicle')]);bc_sent.set();stop.wait(5)
            with patch('sunhill_nvr.workers.writes_permitted',return_value=True),patch.object(a.onvif_metadata,'Client',return_value=Client()),patch.object(a.baichuan_metadata,'run',side_effect=preview),patch('subprocess.Popen',side_effect=AssertionError('local decode')):
                a.run_camera(SimpleNamespace(database=path),1,URL,stop,fingerprint)
            rows=a.history(db,1,stamp);self.assertTrue(any({o['kind'] for o in r['objects']}=={'face','vehicle'} for r in rows));db.close()
    def test_disconnect_only_closes_its_own_alarm_and_dedup(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);security.initialize(db);database.migrate(db);archive.initialize(db)
        with db:
            db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)");db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,?,'rtsp')",(URL,))
        with patch('sunhill_nvr.workers.writes_permitted',return_value=True):
            events.snapshot(db,1,URL,{'person':True},'baichuan',100,active_transports={'baichuan'})
            events.snapshot(db,1,URL,{'person':True,'animal':True},'onvif-events',100,active_transports={'baichuan','onvif-events'})
            rows=db.execute('SELECT e.event_type,e.source FROM event_markers e WHERE '+events.VISIBLE_EVENT_SQL+' ORDER BY e.event_type').fetchall()
            self.assertEqual(rows,[('animal','onvif-events'),('person','reolink')])
            events.offline(db,1,URL,transport='baichuan',active_transports={'onvif-events'})
            self.assertEqual(db.execute('SELECT event_type,source,ended_at FROM event_markers ORDER BY id').fetchall(),[('person','reolink',100),('person','onvif-events',None),('animal','onvif-events',None)])
            self.assertEqual(events.options(db,1)['status']['transport'],'onvif-events')
            self.assertEqual(db.execute('SELECT e.source FROM event_markers e WHERE e.event_type=\'person\' AND '+events.VISIBLE_EVENT_SQL).fetchall(),[('onvif-events',)])
    def test_native_onvif_classes_and_clear_are_explicit(self):
        root=pull(event(topic='RuleEngine/MyRuleDetector/PeopleDetect'),event(topic='RuleEngine/MyRuleDetector/VehicleDetect'),event(topic='RuleEngine/MyRuleDetector/DogCatDetect'),event(topic='RuleEngine/MyRuleDetector/FaceDetect'),event(topic='RuleEngine/MyRuleDetector/PackageDetect'))
        self.assertEqual({kind for _,kind,active in oe.notifications(root,{'source1'}) if active},{'person','vehicle','animal','face'})
        cache={}
        def classes(s):return pull(event(topic=oe.OBJECT_TOPIC,state=s).replace('Name="State"','Name="ClassTypes"'))
        self.assertEqual(oe.notifications(classes(''),{'source1'},cache),[])
        self.assertEqual({(kind,active) for _,kind,active in oe.notifications(classes('Person Vehicle LicensePlate'),{'source1'},cache)},{('person',True),('vehicle',True)})
        self.assertEqual({(kind,active) for _,kind,active in oe.notifications(classes('Vehicle'),{'source1'},cache)},{('person',False),('vehicle',True)})
        self.assertEqual({(kind,active) for _,kind,active in oe.notifications(classes(''),{'source1'},cache)},{('vehicle',False)})
    def test_partial_coverage_and_external_events_not_hidden(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);security.initialize(db);database.migrate(db);archive.initialize(db)
        with db:
            db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)")
            db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,?,'rtsp')",(URL,))
            for source,start,end in [('reolink',100,120),('onvif-events',110,130),('camera-object',112,118),('home_assistant',112,118),('camera-plate',112,118)]:
                db.execute('INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source) VALUES(1,?,?,?,?)',(start,end,'plate' if source=='camera-plate' else 'person',source))
        self.assertEqual({r[0] for r in db.execute('SELECT e.source FROM event_markers e WHERE '+events.VISIBLE_EVENT_SQL)}, {'reolink','onvif-events','home_assistant','camera-plate'})
    def test_alarm_worker_parallel_subscriptions_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'db';db=database.open_db(path,create=True);security.initialize(db);database.migrate(db);archive.initialize(db)
            with db:
                db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)")
                db.execute("INSERT INTO camera_details(camera_id,main_url,onvif_url,record_mode) VALUES(1,?,?,'rtsp')",(URL,'http://192.168.1.2/onvif/device_service'))
            fingerprint=caps.key(db,1);stop=threading.Event();native_ready=threading.Event();onvif_ready=threading.Event()
            def push(url,stop,emit):
                emit({'person':True},'baichuan');native_ready.set()
                if not onvif_ready.wait(5):raise AssertionError('ONVIF blocked')
                raise OSError('test disconnect')
            def cgi(url,stop,emit):
                emit({'motion':True},'cgi');stop.set()
            def pull(config,stop,emit):
                if not native_ready.wait(5):raise AssertionError('Baichuan blocked')
                emit({'animal':True},'onvif-events');onvif_ready.set();stop.wait(5)
            with patch('sunhill_nvr.workers.writes_permitted',return_value=True),patch.object(events,'push_session',side_effect=push),patch.object(events,'cgi_session',side_effect=cgi),patch.object(oe,'run',side_effect=pull),patch('subprocess.Popen',side_effect=AssertionError('local decode')):
                events.run_camera(SimpleNamespace(database=path),1,URL,stop,fingerprint)
            self.assertEqual(set(db.execute('SELECT event_type,source FROM event_markers')),{('person','reolink'),('motion','reolink'),('animal','onvif-events')})
            self.assertEqual(db.execute('SELECT COUNT(*) FROM event_markers WHERE ended_at IS NULL').fetchone()[0],0);db.close()
