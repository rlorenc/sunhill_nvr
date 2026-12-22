"""Regression cases for archive, recorder and HA. No installed paths or services."""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import errno
import os
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_notification_policy_321 import PolicyDB
from test_supervisor import FakeProcess
from sunhill_nvr import (baichuan_metadata as bc, health_service, index_control,
                         maintenance_notifications, metadata_retention, monitor,
                         notification_policy, recording_settings, storage, supervisor,
                         system_audit, workers)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.cfg=SimpleNamespace(archive=root/'archive',archive_lock=root/'lock',
            staging=root/'stage',exports=root/'exports',timezone='Europe/Warsaw',
            minimum_free=10**10,free_buffer=5*10**9)
        self.video=self.cfg.archive/'cam-1/2020/12/13/20201213T120000+0100.mp4'
        self.video.parent.mkdir(parents=True)
        self.start=int(datetime.fromisoformat('2020-12-13T12:00:00+01:00').timestamp())
        self.db=db=PolicyDB()
        self.addCleanup(db.close)
        db.conn.executescript('''DELETE FROM cameras WHERE id=2;
          CREATE TABLE recordings(id INTEGER PRIMARY KEY,relative_path TEXT,camera TEXT,utc_first TEXT,
                                  utc_second TEXT,duration REAL,mtime_ns INT,file_size INT);
          CREATE TABLE recording_identity(relative_path TEXT,device TEXT,inode TEXT,ctime_ns TEXT);
          CREATE TABLE recording_stream_info(relative_path TEXT,has_audio INT);
          CREATE TABLE camera_metadata_history(camera_id INT,stamp_ms INT);
          CREATE TABLE camera_motion_history(camera_id INT,stamp_ms INT);
          CREATE TABLE event_markers(id INTEGER PRIMARY KEY,camera_id INT,started_at INT,ended_at INT,source TEXT);''')
        for table in ('camera_metadata_history','camera_motion_history'):
            db.execute(f'INSERT INTO {table} VALUES(1,?)',((self.start+2)*1000,))
        for i,source in enumerate(('camera-object','home_assistant'),1):
            db.execute('INSERT INTO event_markers VALUES(?,1,?,?,?)',(i,self.start,self.start+3,source))
        for name,val in [('storage_guard',lambda:True),('detector',lambda path:False),('writes_permitted',True)]:
            p=patch.object(workers,name,return_value=val)
            p.start()
            self.addCleanup(p.stop)

    def verify_counts(self,expected):
        counts=[self.db.execute('SELECT COUNT(*) FROM '+t).fetchone()[0]
                for t in ('camera_metadata_history','camera_motion_history','event_markers')]
        self.assertEqual(counts,expected)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM event_markers WHERE source='home_assistant'").fetchone()[0],1)

    def test_restored_unindexed_file_keeps_day_pending(self):
        self.video.write_bytes(b'waiting for stable mtime')
        result=index_control.run(self.cfg,self.db,automatic=True,should_stop=lambda:False)
        self.assertTrue(result.interrupted)
        self.assertEqual(index_control.read(self.db)['pending_units'],[['cam-1','2020-12-13']])
        self.assertFalse(workers.index_coverage_ready(self.db,self.cfg,workers.identify(self.cfg.archive)))
        self.verify_counts([1,1,2])

    def test_matching_history_survives_while_actual_gap_is_cleaned(self):
        self.video.write_bytes(b'indexed')
        info=self.video.stat()
        path=str(self.video.relative_to(self.cfg.archive))
        iso=datetime.fromtimestamp(self.start,timezone.utc).isoformat()
        self.db.execute("INSERT INTO recordings VALUES(1,?,'cam-1',?,NULL,5,?,?)",
                        (path,iso,info.st_mtime_ns,info.st_size))
        self.db.execute('INSERT INTO recording_identity VALUES(?,?,?,?)',
                        (path,str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns)))
        self.db.execute('INSERT INTO camera_metadata_history VALUES(1,?)',((self.start+90)*1000,))
        self.db.execute("INSERT INTO event_markers VALUES(3,1,?,?,'camera-object')",
                        (self.start+80,self.start+90))
        removed=metadata_retention.reconcile(self.db,guard=lambda:True,complete=True,config=self.cfg)
        self.assertEqual(removed,2)
        self.verify_counts([1,1,2])
        self.assertEqual(self.db.execute('SELECT stamp_ms FROM camera_metadata_history').fetchone()[0],
                         (self.start+2)*1000)

    def test_late_arrival_in_completed_day_invalidates_gap(self):
        self.video.write_bytes(b'arrived after scan')
        os.utime(self.video,(1,1))
        workers.finalize_full_index(self.cfg,self.db,should_stop=lambda:False)
        self.verify_counts([1,1,2])
        self.assertFalse(workers.index_coverage_ready(self.db,self.cfg,workers.identify(self.cfg.archive)))

    def test_actual_gap_with_unrelated_new_segment_is_pruned(self):
        now=datetime.now(timezone.utc)
        path=self.cfg.archive/'cam-1'/now.strftime('%Y/%m/%d/%Y%m%dT%H%M%S+0000.mp4')
        path.parent.mkdir(parents=True)
        path.write_bytes(b'new')
        result=index_control.run(self.cfg,self.db,automatic=True,should_stop=lambda:False)
        self.assertFalse(result.interrupted)
        self.verify_counts([0,0,1])
        self.assertTrue(path.exists())

    def test_publication_during_delete_rolls_back_batch(self):
        execute=self.db.execute
        def interleave(query,params=()):
            if query.startswith('DELETE FROM camera_metadata_history'):
                self.video.write_bytes(b'arrived during delete')
            return execute(query,params)
        with patch.object(self.db,'execute',side_effect=interleave):
            with self.assertRaises(metadata_retention.CoverageChanged):
                metadata_retention.reconcile(self.db,guard=lambda:True,complete=True,config=self.cfg)
        self.verify_counts([1,1,2])

    def test_storage_capacity_and_emergency_are_distinct(self):
        for gb,want in [(9,'FAIL'),(10,'WARN'),(15,'WARN'),(1500,'OK')]:
            def space(path):
                return storage.Space(11*10**12,gb*10**9,gb*10**9)
            with patch.object(storage,'space_for',side_effect=space),patch.object(system_audit,'scalar',return_value='/var/lib/mysql'):
                rows={r['name']:r['status'] for r in system_audit.storage_checks(None,self.cfg,self.db)}
            for name in ('Archiwum','Staging'):
                self.assertEqual(rows[name+' wolne miejsce'],want)
            self.assertEqual(workers.recording_space_available(self.db,self.cfg,inspect=space),want!='FAIL')
            if gb==15:self.assertEqual(rows['System wolne miejsce'],'FAIL')


class WatchdogTests(unittest.TestCase):
    def run_stall(self,old,error,should_stop):
        with tempfile.TemporaryDirectory() as tmp:
            stage=Path(tmp)/'stage'
            archive=Path(tmp)/'archive'
            stage.mkdir()
            archive.mkdir()
            tick=[0]
            worker=supervisor.Supervisor(stage,archive,active=lambda p:False,spawn=lambda cmd:FakeProcess(),
                inspect=lambda path:{},monotonic=lambda:tick[0])
            now=datetime(2026,12,16,12,tzinfo=timezone.utc).timestamp()
            worker.tick({'cam'},now)
            rec=worker.running['cam']
            p=stage/'cam'/('0'*32 if old else rec.session)/'2026/12/13/20261213T120000+0100.mp4'
            p.parent.mkdir(parents=True,exist_ok=True)
            p.write_bytes(b'file')
            with patch.object(supervisor,'publish_closed_segment',side_effect=error),self.assertLogs(level='ERROR'):
                for t in (1199,1201):
                    tick[0]=t
                    worker.tick({'cam'},now+t)
            self.assertEqual(rec.process.stopped,should_stop)
            self.assertEqual(worker.blocked_cameras,{'cam'})
            self.assertEqual(worker.notification_blocked_cameras,set() if old else {'cam'})
            self.assertTrue(p.exists())

    def test_stale_session_does_not_mask_stall_during_backoff(self):
        self.run_stall(True,NotADirectoryError(errno.ENOTDIR,'old day'),True)

    def test_current_failure_or_shared_storage_still_inhibits_restart(self):
        self.run_stall(False,ValueError('bad destination'),False)
        self.run_stall(True,OSError(errno.ENOSPC,'no space'),False)


class DeliveryTests(unittest.TestCase):
    def test_withdrawn_alarm_during_previous_http_call(self):
        for group in (False,True):
            db=PolicyDB()
            self.addCleanup(db.close)
            if group:
                db.execute("INSERT INTO cameras VALUES(3,'cam-3',1)")
                db.execute("INSERT INTO camera_details VALUES(3,'rtsp',NULL)")
            sent=[]
            def send(*args,**data):
                sent.append(data)
                if data['state']=='offline':
                    with db:
                        notification_policy.observe(db,'corrupt','cam-2',2,'recording_corrupt_cleared',
                            101,sample=(101*10**9,'next'),muted=False)
            with patch.object(maintenance_notifications,'read',return_value=None),patch.object(notification_policy,'quiet',return_value=False):
                with db:
                    notification_policy.observe(db,'stream','cam-1',1,'offline',100,muted=False)
                    for cid in ([2,3] if group else [2]):
                        for t in (40,70,100):
                            notification_policy.observe(db,'corrupt',f'cam-{cid}',cid,'recording_corrupt',
                                t,sample=(t*10**9,str(t)),muted=False)
                health_service.deliver(db,send=send,now=101)
            expected=[{'camera_id':'cam-1','state':'offline'}]
            if group:expected.append({'camera_id':'cam-3','state':'recording_corrupt'})
            self.assertEqual(sent,expected)
            self.assertEqual(db.execute('SELECT id FROM pending_notifications').fetchall(),[])

    def test_all_rtsp_threshold_boundaries(self):
        for segment in recording_settings.SEGMENT_SECONDS:
            for configured in (60,900):
                threshold=health_service.recording_threshold(configured,segment)
                self.assertEqual(threshold,max(configured,segment+120))
                for previous in (None,1000):
                    def state(elapsed):
                        return monitor.camera_status(enabled=True,reachable=None,last_recording=previous,
                            now=1000+elapsed,started=1000,stale_after=threshold).state.value
                    self.assertEqual(state(threshold),'waiting' if previous is None else 'recording')
                    self.assertEqual(state(threshold+1),'stale')

# Native capture from nodelink-js test/lib/detection-decoder.test.ts (MIT,
# see docs/baichuan-motion-boxes.md): SDK-confirmed person [189,267,332,296,34].
CAPTURE=bytes.fromhex('ffb400010b00010800057c864ff000000002a3000104006c7a342002990004224d186440a786000000f009016d00032a00010800a5b8854ff0000000050800d17d9d000100ff070304008003e001040a00bd000b014c0128012200011d2d000b1f0220000d4f7100032e43000b27040e70004f6265000274002d4f0360000397000c0f63002d50040b00fc08340101020011056e0031057c865201f0030208000cf03a010000000003040000000000000000004995ebbafb040001010000f9040001010000000000')
EMPTY=bytes.fromhex('ff7800010b0001080ec0da4462a9b5919580927835ef19b249eb018173a8345d40e424968d5c8e74f3baad11c7275a75db5e2cb53fcd3adb48e83fcf660c89bc1b7a7ee335a6e93efc3d692e8b79f233e062e31a79d670fdbd19e67b2597ba313ec7423fc966f4b593e74c721c60c025717556119de7fc44b1f02f3613ade947')


def frame(extra,tick=1000,iframe=False):
    payload=b'\x00\x00\x00\x01'+b'x'*19
    return struct.pack('<I4sIIII',0x63643030 if iframe else 0x63643130,b'H264',len(payload),len(extra),tick,0)+extra+payload+b'\0'*(-len(payload)%8)


class PreviewTests(unittest.TestCase):
    def preview(self,first,stream):
        stop=threading.Event()
        tick=[0]
        self.samples=[]
        def read(*args):
            tick[0]+=1
            if tick[0]>=100:stop.set()
            return first if tick[0]==1 else stream(tick[0])
        def emit(stamp,objects):
            self.samples.append((tick[0],len(objects)))
        with patch.object(bc.camera_control,'Reolink'),patch.object(bc.bc,'Baichuan'), \
             patch.object(bc,'preview_request',return_value=1),patch.object(bc,'read_preview',side_effect=read), \
             patch.object(bc.time,'monotonic',side_effect=lambda:tick[0]):
            bc.run('rtsp://fake/main',stop,emit,lambda:None,'main',known_profile=True)

    def test_idle_video_still_delivers_late_box_and_clear(self):
        self.preview(frame(b''),lambda t:frame({91:CAPTURE,92:EMPTY}.get(t,b'')))
        self.assertEqual(self.samples,[(91,1),(92,0)])

    def test_audio_after_video_expires_even_after_confirmation(self):
        audio=struct.pack('<IHH',0x62773530,8,8)+bytes(8)
        for extra in (b'',CAPTURE):
            with self.assertRaisesRegex(bc.bc.ProtocolError,'preview video stalled'):
                self.preview(frame(extra),lambda t:audio)
            self.assertEqual(self.samples,[(1,1)] if extra else [])
