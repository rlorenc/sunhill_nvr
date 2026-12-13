import unittest
from unittest.mock import patch
from sunhill_nvr import object_analytics as a,database,security,archive,native_capabilities as caps

from mariadb_fixture import NativeCase

class AnalyticsTests(NativeCase):
    def setUp(self):
        super().setUp()
        self.url='rtsp://192.168.1.2/main'
        self.db.execute("INSERT INTO cameras VALUES(1,'cam','Cam',1)")
        self.db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,?,'rtsp')",(self.url,))
        self.admin=security.create_user(self.db,'admin','password-long','admin');self.db.commit()
        guard=patch('sunhill_nvr.workers.writes_permitted',return_value=True);guard.start();self.addCleanup(guard.stop)
    def test_native_only(self):
        self.assertEqual(caps.supported(self.db,1),set())
        obj={'id':'1','kind':'person','box':[.1,.2,.3,.4]}
        self.assertFalse(a.snapshot(self.db,1,self.url,1000,[obj],'local',received=1000,source='local'))
        self.assertEqual(a.history(self.db,1,1000),[])
        self.assertTrue(a.snapshot(self.db,1,self.url,1000,[obj],'cam',received=1000))
        self.assertEqual(caps.supported(self.db,1),{'boxes','person'})
        self.assertEqual(a.history(self.db,1,1000)[0]['objects'],[obj]);self.assertIn('1',a.live(self.db,(self.admin,'admin','admin'),now=1000))
        self.assertEqual(a.live(self.db,(self.admin,'admin','admin'),now=6000),{})
        self.assertEqual(a.live(self.db,(999,'viewer','viewer'),now=1000),{})
        self.db.execute("INSERT INTO camera_metadata_history VALUES(1,1500,'[]','unverified-old')");self.db.commit()
        self.assertEqual(len(a.history(self.db,1,1000)),1)
        plate={'id':'2','kind':'plate','box':[.1,.2,.3,.4]}
        self.assertTrue(a.snapshot(self.db,1,self.url,2000,[plate],'cam',received=2000));self.assertNotIn('plate',caps.supported(self.db,1))
        plate['plate_number']='KR12345';self.assertTrue(a.snapshot(self.db,1,self.url,3000,[plate],'cam',received=3000));self.assertIn('plate',caps.supported(self.db,1))
        # A single observation is retained as a box, not as a class event.
        self.assertEqual(self.db.execute('SELECT event_type,source FROM event_markers ORDER BY id').fetchall(),[('plate','camera-plate')])
        self.db.execute("UPDATE camera_details SET main_url='rtsp://192.168.1.3/main' WHERE camera_id=1");self.db.commit();self.assertEqual(caps.supported(self.db,1),set())
    def test_reject_local_mode_and_spatial_rules(self):
        for invalid in ({'enabled':True,'rules':[],'source_mode':'local'},{'enabled':True,'rules':[{'type':'line_cross'}]}):
            with self.assertRaises(ValueError):a.save_options(self.db,1,invalid)
    def test_no_local_fallback_after_unavailable_stream(self):
        import tempfile,threading
        from pathlib import Path
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            stop=threading.Event();cfg=SimpleNamespace(database=Path(tmp)/'state',mariadb=self.target)
            with patch('sunhill_nvr.onvif_metadata.Client',side_effect=OSError('no metadata')),patch.object(stop,'wait',side_effect=lambda *_:stop.set()),patch('subprocess.Popen',side_effect=AssertionError('decoder invoked')):
                a.run_camera(cfg,1,self.url,stop)


    def test_capability_writes_only_new_evidence(self):
        with self.db:caps.record(self.db,1,{'boxes','person'})
        with patch.object(self.db,'execute',wraps=self.db.execute) as execute:
            with self.db:caps.record(self.db,1,{'person','boxes'})
        self.assertFalse(any(call.args[0].upper().startswith(('INSERT','DELETE','UPDATE')) for call in execute.call_args_list))
        with self.db:caps.record(self.db,1,{'animal'})
        self.assertEqual(caps.supported(self.db,1),{'boxes','person','animal'})
        with self.db:self.db.execute("UPDATE camera_details SET main_url='rtsp://192.168.1.3/main' WHERE camera_id=1")
        with self.db:caps.record(self.db,1,{'motion'})
        self.assertEqual(caps.supported(self.db,1),{'motion'})
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM camera_native_capabilities').fetchone()[0],1)

    def test_native_metadata_dense_playhead(self):
        obj={'id':'1','kind':'person','box':[.1,.2,.3,.4]}
        import json
        rows=[(1,stamp,'[]' if stamp==10000 else json.dumps([obj]),'native:cam') for stamp in range(5000,15001,20)]
        with self.db:self.db.executemany('INSERT INTO camera_metadata_history VALUES(?,?,?,?)',rows)
        frames=a.history(self.db,1,10000)
        self.assertEqual(len(frames),128)
        self.assertEqual(frames[63],{'stamp_ms':10000,'objects':[],'session':'native:cam'})
        self.assertEqual(frames[64]['stamp_ms'],10020)
        self.assertEqual(frames[0]['stamp_ms'],8740)
        self.assertEqual(frames[-1]['stamp_ms'],11280)

    def test_live_permissions_single_query(self):
        obj={'id':'1','kind':'person','box':[.1,.2,.3,.4]}
        self.assertTrue(a.snapshot(self.db,1,self.url,1000,[obj],'cam',received=1000))
        viewer=security.create_user(self.db,'viewer','password-long','viewer')
        self.db.execute('INSERT INTO camera_permissions(user_id,camera_id,may_download) VALUES(?,?,0)',(viewer,1));self.db.commit()
        with patch.object(self.db,'execute',wraps=self.db.execute) as execute:
            observation=a.live(self.db,(viewer,'viewer','viewer'),now=1100)['1']
        self.assertEqual((observation['stamp_ms'],observation['received_ms'],observation['sampled_at_ms']),(1000,1000,1100))
        self.assertEqual(execute.call_count,1)
        self.assertEqual(a.live(self.db,None,now=1000),{})
        with self.db:self.db.execute('UPDATE cameras SET enabled=0 WHERE id=1')
        self.assertEqual(a.live(self.db,(self.admin,'admin','admin'),now=1000),{})


class AnalyticsTestsPure(unittest.TestCase):
    def test_idle_heartbeat_and_immediate_transitions(self):
        rate=a.ObservationRate();obj=[{'id':'1'}]
        self.assertTrue(rate.due(0,[]))
        self.assertFalse(rate.due(.2,[]))
        self.assertFalse(rate.due(.9,[]))
        self.assertTrue(rate.due(1,[]))
        self.assertTrue(rate.due(1.01,obj))
        self.assertFalse(rate.due(1.1,obj))
        self.assertTrue(rate.due(1.22,obj))
        self.assertTrue(rate.due(1.23,[]))
        self.assertFalse(rate.due(2,[]))
        self.assertTrue(rate.due(2.24,[]))

