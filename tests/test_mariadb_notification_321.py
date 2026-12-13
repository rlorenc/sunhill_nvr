"""Mandatory real InnoDB tests for alarm qualification and grouped delivery."""
from unittest.mock import patch
from sunhill_nvr import notification_policy as policy,health_service,workers,home_assistant,sql_dialect as sql,database
from mariadb_fixture import NativeCase
import contextlib


class NotificationPolicyNative(NativeCase):
    def setUp(self):
        super().setUp()
        for target in ('sunhill_nvr.notification_policy.quiet','sunhill_nvr.maintenance_notifications.read'):
            p=patch(target,return_value=False if target.endswith('quiet') else None);p.start();self.addCleanup(p.stop)
        with self.db:
            for cid in (1,2):
                self.db.execute('INSERT INTO cameras VALUES(?,?,?,1)',(cid,f'cam-{cid}',f'Camera {cid}'))
                self.db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode,recording_since) VALUES(?,'rtsp://x','rtsp',1)",(cid,))
            for key,value in [('ha_enabled','1'),('ha_url','http://127.0.0.1:8123'),('ha_token','test')]:sql.settings_set(self.db,key,value)
    def test_native_ha_distinct_segment_group_retry_and_recovery(self):
        bad='recording_corrupt';good='recording_corrupt_cleared'
        def observation(at,state,identity=None):
            with self.db:
                sql.begin_write(self.db,'authorization')
                for cid in (1,2):policy.observe(self.db,'corrupt',f'cam-{cid}',cid,state,at,sample=(at*10**9,identity or str(at)),freshness=300)
        observation(100,bad,'same');observation(101,bad,'same');observation(160,good)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM pending_notifications').fetchone()[0],0)
        for at in (220,280,340):observation(at,bad)
        def fail(*a,**k):raise home_assistant.NotificationError('test failure')
        self.assertEqual(health_service.deliver(self.db,now=341,send=fail),0)
        self.assertEqual(self.db.execute('SELECT attempts FROM pending_notifications ORDER BY id').fetchall(),[(1,),(1,)])
        sent=[]
        with contextlib.closing(database.open_db(self.target)) as reopened:
            self.assertEqual(health_service.deliver(reopened,now=342,send=lambda *a,**k:sent.append(k)),2)
        self.assertEqual(len(sent),1);self.assertEqual(sent[0]['details'],{'cameras':['cam-1','cam-2']})
        observation(400,bad);self.assertEqual(health_service.deliver(self.db,now=401,send=lambda *a,**k:sent.append(k)),0)
        observation(460,good);self.assertEqual(health_service.deliver(self.db,now=461,send=lambda *a,**k:sent.append(k)),2)
        self.assertEqual([x['state'] for x in sent],[bad,good])
    def test_native_ha_maintenance_legacy_and_persistent_fault(self):
        with self.db:
            self.db.execute("INSERT INTO pending_notifications(camera_id,source,state,created_at) VALUES(NULL,'tablet-old','recording_corrupt',1),(NULL,'storage','disk_low',1)")
        # Raw diagnostic state retained, removed source never alarms.
        workers.update_recorder_faults(self.db,{'tablet-old','cam-1'},process={'cam-1'},now=100)
        self.assertEqual(self.db.execute("SELECT state FROM system_health WHERE name='recorder_corrupt:tablet-old'").fetchone()[0],'recording_corrupt')
        self.assertEqual(self.db.execute('SELECT source,state FROM pending_notifications').fetchall(),[('storage','disk_low')])
        with patch.object(policy,'quiet',return_value=True):
            for at in (130,160,190,220,250,280,310,340,370,400):workers.update_recorder_faults(self.db,{'tablet-old','cam-1'},process={'cam-1'},now=at)
        for at in range(430,730,30):workers.update_recorder_faults(self.db,{'tablet-old','cam-1'},process={'cam-1'},now=at)
        self.assertEqual(self.db.execute('SELECT source,state FROM pending_notifications').fetchall(),[('storage','disk_low')])
        workers.update_recorder_faults(self.db,{'tablet-old','cam-1'},process={'cam-1'},now=730)
        self.assertEqual(set(self.db.execute('SELECT source,state FROM pending_notifications')), {('storage','disk_low'),('cam-1','recording_process_error')})
        workers.update_recorder_faults(self.db,{'tablet-old','cam-1'},process=set(),now=735)
        self.assertEqual(self.db.execute('SELECT source,state FROM pending_notifications').fetchall(),[('storage','disk_low')])
