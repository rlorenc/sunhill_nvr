"""Local state-machine/outbox tests, NOT an InnoDB acceptance test.

The small SQL adapter is confined to this file; it exercises policy queries
and real delivery code using a disposable in-memory store.
"""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from sunhill_nvr import notification_policy as policy, health_service, home_assistant, maintenance_notifications as maintenance, workers


class PolicyDB:
    def __init__(self):
        self.conn=sqlite3.connect(':memory:',isolation_level=None)
        self.conn.executescript('''CREATE TABLE system_settings(`key` TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE pending_notifications(id INTEGER PRIMARY KEY AUTOINCREMENT,camera_id INTEGER,source TEXT,state TEXT,created_at INTEGER,origin TEXT DEFAULT '',attempts INTEGER DEFAULT 0,details_json TEXT);
        CREATE TABLE cameras(id INTEGER PRIMARY KEY,slug TEXT,enabled INTEGER);
        CREATE TABLE camera_details(camera_id INTEGER PRIMARY KEY,record_mode TEXT,onvif_url TEXT);
        CREATE TABLE system_health(name TEXT PRIMARY KEY,state TEXT,changed_at INTEGER);
        INSERT INTO cameras VALUES(1,'cam-1',1),(2,'cam-2',1);
        INSERT INTO camera_details VALUES(1,'rtsp','http://cam/onvif'),(2,'rtsp','http://cam/onvif');
        INSERT INTO system_settings VALUES('ha_enabled','1'),('ha_url','http://127.0.0.1:8123'),('ha_token','test');''')
    @property
    def in_transaction(self):return self.conn.in_transaction
    def begin(self):self.conn.execute('BEGIN')
    def lock(self,domain):assert domain=='authorization'
    def commit(self):self.conn.commit()
    def rollback(self):self.conn.rollback()
    def __enter__(self):return self
    def __exit__(self,typ,*_):self.rollback() if typ else self.commit()
    def execute(self,query,args=()):
        query=query.replace('camera_id <=> ?','camera_id IS ?').replace('LEFT(`key`,?)','substr(`key`,1,?)').replace('LEFT(`key`,10)','substr(`key`,1,10)').replace('LEFT(name,?)','substr(name,1,?)')
        if ' ON DUPLICATE KEY UPDATE ' in query:
            prefix,_=query.split(' ON DUPLICATE KEY UPDATE ',1)
            if '`system_settings`' in prefix:query=prefix+' ON CONFLICT(`key`) DO UPDATE SET value=excluded.value'
            elif '`system_health`' in prefix:query=prefix+' ON CONFLICT(name) DO UPDATE SET changed_at=CASE WHEN state<>excluded.state THEN excluded.changed_at ELSE changed_at END,state=excluded.state'
            else:raise AssertionError(query)
        return self.conn.execute(query,args)
    def close(self):self.conn.close()


class NotificationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.db=PolicyDB();self.addCleanup(self.db.close);self.sent=[]
        quiet=patch.object(policy,'quiet',return_value=False);quiet.start();self.addCleanup(quiet.stop)
        marker=patch.object(maintenance,'read',return_value=None);marker.start();self.addCleanup(marker.stop)
    def sample(self,state,at,identity=None,cid=1,kind='corrupt',muted=False):
        with self.db:
            policy.observe(self.db,kind,f'cam-{cid}',cid,state,at,sample=(at*10**9,identity or str(at)),muted=muted,freshness=300)
    def observe(self,kind,state,at,cid=1,muted=False):
        with self.db:policy.observe(self.db,kind,f'cam-{cid}',cid,state,at,sample=at,muted=muted)
    def queued(self):return self.db.execute('SELECT source,state FROM pending_notifications ORDER BY id').fetchall()
    def deliver(self,at):return health_service.deliver(self.db,now=at,send=lambda *a,**k:self.sent.append(k))
    def test_distinct_segments_and_recovery_only_after_delivery(self):
        bad='recording_corrupt';good='recording_corrupt_cleared'
        self.sample(bad,100,'one');self.sample(bad,110,'one');self.sample(good,120)
        self.assertEqual(self.queued(),[])
        for at in (180,240,300):self.sample(bad,at)
        self.assertEqual(self.queued(),[('cam-1',bad)])
        self.assertEqual(self.deliver(301),1)
        for at in (360,420,480,540):self.sample(bad,at)
        self.assertEqual(self.deliver(541),0)
        self.sample(good,600);self.sample(good,660)
        self.assertEqual(self.deliver(661),1);self.assertEqual(self.deliver(662),0)
        self.assertEqual([x['state'] for x in self.sent],[bad,good])
    def test_new_fault_after_recovery_even_if_recovery_was_not_delivered(self):
        bad='recording_corrupt';good='recording_corrupt_cleared'
        for at in (100,160,220):self.sample(bad,at)
        self.assertEqual(self.deliver(221),1)
        self.sample(good,280)
        self.assertEqual(self.queued(),[('cam-1',good)])
        for at in (340,400,460):self.sample(bad,at)
        self.assertEqual(self.queued(),[('cam-1',bad)])
        self.assertEqual(self.deliver(461),1)
        self.assertEqual([x['state'] for x in self.sent],[bad,bad])
    def test_healthy_before_delivery_cancels_both_alarm_and_recovery(self):
        for at in (100,160,220):self.sample('recording_corrupt',at)
        self.sample('recording_corrupt_cleared',280)
        self.assertEqual(self.deliver(281),0)
    def test_late_valid_sample_invalidates_pending_streak(self):
        for at in (100,160,280):self.sample('recording_corrupt',at)
        self.sample('recording_corrupt_cleared',220)
        self.assertEqual(self.deliver(281),0)
    def test_continuous_process_fault_five_minutes_and_no_reminders(self):
        bad='recording_process_error';good='recording_process_cleared'
        for at in range(100,400,30):self.observe('process',bad,at)
        self.assertEqual(self.queued(),[])
        self.observe('process',good,399);self.assertEqual(self.deliver(399),0)
        for at in range(400,701,30):self.observe('process',bad,at)
        self.assertEqual(self.deliver(700),1)
        for at in range(730,22000,30):self.observe('process',bad,at)
        self.assertEqual(self.deliver(22000),0)
        self.observe('process',good,22001);self.assertEqual(self.deliver(22001),1)
    def test_maintenance_and_removed_camera_legacy_events(self):
        self.db.execute("INSERT INTO pending_notifications(camera_id,source,state,created_at) VALUES(NULL,'tablet-old','recording_corrupt',10),(NULL,'storage','disk_low',10)")
        for at in (100,160,220):self.sample('recording_corrupt',at,muted=True)
        self.assertEqual(self.queued(),[('storage','disk_low')]);self.assertEqual(self.deliver(221),1)
        self.sample('recording_corrupt',300);self.sample('recording_corrupt',360)
        self.assertEqual(self.deliver(361),0)
        self.sample('recording_corrupt',420)
        self.db.execute('UPDATE cameras SET enabled=0 WHERE id=1')
        self.assertEqual(self.deliver(421),0);self.assertEqual(self.queued(),[])
    def test_grouped_retry_and_legacy_payload(self):
        for cid in (1,2):
            for at in (100,160,220):self.sample('recording_corrupt',at,cid=cid)
        def fail(*a,**k):raise home_assistant.NotificationError('unavailable')
        self.assertEqual(health_service.deliver(self.db,send=fail,now=221),0)
        self.assertEqual(self.db.execute('SELECT attempts FROM pending_notifications ORDER BY id').fetchall(),[(1,),(1,)])
        self.assertEqual(self.deliver(222),2);self.assertEqual(len(self.sent),1)
        self.assertEqual(self.sent[0]['details'],{'cameras':['cam-1','cam-2']})
        body=json.loads(home_assistant.build_request('http://127.0.0.1:8123','test',**self.sent[0]).data)
        self.assertEqual(body,{'camera':'cam-1','state':'recording_corrupt','cameras':['cam-1','cam-2']})
    def test_stale_unsent_corrupt_is_not_replayed_hours_later(self):
        for at in (100,160,220):self.sample('recording_corrupt',at)
        self.assertEqual(self.deliver(10000),0);self.assertEqual(self.queued(),[])
    def test_audio_and_onvif_thresholds(self):
        for at in (100,160):self.sample('recording_audio_missing',at,kind='audio')
        self.assertEqual(self.queued(),[])
        self.sample('recording_audio_missing',220,kind='audio');self.assertEqual(self.deliver(221),1)
        for at in (300,600,900):
            with self.db:policy.observe(self.db,'onvif','cam-2',2,'clock_skew',at,sample=at,origin='onvif')
        self.assertEqual(self.deliver(901),1)
    def test_critical_storage_not_blocked_by_maintenance_hold(self):
        for at in (100,160,220):self.sample('recording_corrupt',at)
        self.db.execute("INSERT INTO pending_notifications(source,state,created_at) VALUES('storage','disk_low',220)")
        with patch.object(policy,'quiet',return_value=True):self.assertEqual(self.deliver(221),1)
        self.assertEqual(self.sent[0]['state'],'disk_low')
    def test_inflight_recovery_is_sent_only_after_success(self):
        for at in (100,160,220):self.sample('recording_corrupt',at)
        def send(*a,**k):
            self.sent.append(k)
            if k['state']=='recording_corrupt':self.sample('recording_corrupt_cleared',221)
        self.assertEqual(health_service.deliver(self.db,send=send,now=221),2)
        self.assertEqual([x['state'] for x in self.sent],['recording_corrupt','recording_corrupt_cleared'])
    @unittest.skipUnless(os.geteuid()==0,'root-owned marker fixture')
    def test_real_maintenance_marker_end_and_grace(self):
        with tempfile.TemporaryDirectory() as tmp:
            flag=Path(tmp)/'maintenance.flag';flag.touch();os.utime(flag,(100,100))
            with patch.object(maintenance,'read',wraps=self.original_read()):
                maintenance.write(flag,now=100);self.assertTrue(maintenance.quiet(101,flag))
                maintenance.write(flag,end=True,now=120);flag.unlink()
                self.assertEqual(maintenance.read(flag),{'start':100,'end':120})
                self.assertTrue(maintenance.quiet(419,flag));self.assertFalse(maintenance.quiet(420,flag))
    def original_read(self):
        # The setUp mock retains the original function in the patch object's
        # target? Import a fresh private module instead of touching global state.
        import importlib.util
        spec=importlib.util.spec_from_file_location('maintenance_test_copy',maintenance.__file__)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        return module.read
