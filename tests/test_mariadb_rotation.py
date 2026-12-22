"""Real InnoDB acceptance; only enabled by the isolated MariaDB runner."""
import contextlib
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from mariadb_fixture import NativeCase
from sunhill_nvr import rotation_candidates, rotation_metadata, metadata_retention, retention, pending_index
from sunhill_nvr.storage import identify_directory


class RotationNativeTests(NativeCase):
    def setUp(self):
        super().setUp()
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/'archive';self.root.mkdir()
        self.marker=identify_directory(self.root)
        with self.db:
            self.db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)")
            self.db.execute("INSERT INTO cameras VALUES(2,'other','Other',1)")
        self.addCleanup(self.db.close)
        self.guard=patch('sunhill_nvr.workers.writes_permitted',return_value=True);self.guard.start();self.addCleanup(self.guard.stop)

    def add_recording(self,rid,relative,first,second=None,duration=900):
        file=self.root/relative;file.parent.mkdir(parents=True,exist_ok=True);file.write_bytes(b'old');os.utime(file,(1,1))
        with self.db:
            self.db.execute('INSERT INTO recordings(id,relative_path,camera,local_time,utc_first,utc_second,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?,?,?)',(rid,relative,relative.split('/')[0],first[:19],first,second,duration,3,file.stat().st_mtime_ns,0))
            info=file.stat()
            self.db.execute('INSERT INTO recording_identity(relative_path,device,inode,ctime_ns) VALUES(?,?,?,?)',(relative,str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns)))
        return file

    def test_native_indexed_rotation_and_durable_metadata_retry(self):
        first='cam/2026/10/25/023000.mp4';second='other/2026/10/25/20261025T024500+0200.mp4'
        self.add_recording(1,first,'2026-10-25T00:30:00+00:00','2026-10-25T01:30:00+00:00')
        older=self.add_recording(2,second,'2026-10-25T00:45:00+00:00')
        with patch.object(rotation_candidates,'PAGE',1),patch.object(rotation_candidates,'list_recordings',side_effect=AssertionError('unexpected full scan')):
            result=retention.run(self.root,self.marker,minimum=5,target=10,lock_file=self.root.parent/'archive.lock',protected=lambda _:False,active=lambda _:False,free=lambda _:0 if older.exists() else 10,preview=False,candidates=lambda:rotation_candidates.candidates(self.db,self.root,'Europe/Warsaw'),before_remove=lambda path:rotation_metadata.remember(self.db,self.root,self.marker,path),verified_index=lambda path,info:pending_index.indexed(self.db,path,info))
        self.assertEqual(result.selected,(second,));self.assertFalse(older.exists());self.assertTrue((self.root/first).exists())
        # No on_remove callback simulates a crash after the physical unlink.
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM recordings').fetchone(),(2,))
        now=datetime(2026,10,26,tzinfo=timezone.utc).timestamp()
        self.assertEqual(rotation_metadata.drain(self.db,self.root,self.marker,guard=lambda:True,lock=contextlib.nullcontext,now=now),1)
        self.assertEqual(self.db.execute('SELECT relative_path FROM recordings').fetchall(),[(first,)])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM system_settings WHERE `key` LIKE 'rotation-metadata:%'").fetchone(),(0,))

    def test_native_range_cleanup_preserves_overlapping_recording_and_ha(self):
        self.add_recording(1,'cam/2026/10/25/023000.mp4','2026-10-25T00:30:00+00:00','2026-10-25T01:30:00+00:00',900)
        start=int(datetime.fromisoformat('2026-10-25T01:30:00+00:00').timestamp())
        with self.db:
            for source,stamp in [('reolink',start+60),('reolink',start+960),('home_assistant',start+960)]:
                self.db.execute("INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source) VALUES(1,?,?,'person',?)",(stamp,stamp+10,source))
        removed=[('cam','2026-10-25T01:30:00+00:00',None,1800)]
        count=metadata_retention.reconcile(self.db,guard=lambda:True,removed=removed,now=start+20000,camera='cam')
        self.assertEqual(count,1)
        self.assertEqual(self.db.execute('SELECT source,started_at FROM event_markers ORDER BY id').fetchall(),[('reolink',start+60),('home_assistant',start+960)])

    def test_native_index_checkpoint_survives_reconnect_and_busy_camera(self):
        from types import SimpleNamespace
        from sunhill_nvr import archive, database, index_control, workers
        cfg=SimpleNamespace(archive=self.root,archive_lock=self.root.parent/'archive.lock',timezone='Europe/Warsaw')
        for slug in ('cam','other'):
            path=self.root/slug/'2026'/'11'/'23'/'120000.mp4'
            path.parent.mkdir(parents=True);path.write_bytes(b'old');os.utime(path,(1,1))
        busy={'cam'};calls=[]
        def scan(config,db,**kw):
            slug=kw['camera'];calls.append(slug)
            if slug in busy:raise retention.RetentionBusy()
            return archive.refresh(db,self.root,'Europe/Warsaw',camera=slug,dates=kw['dates'],
                inspect_duration=lambda _:60,is_open=lambda _:False,mount_check=lambda:True,
                min_age_seconds=0,should_stop=kw['should_stop'],progress=kw['progress'],
                commit_guard=lambda:retention.wait_index_write_guard(cfg.archive_lock))
        with patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'index_once',side_effect=scan):
            first=index_control.run(cfg,self.db,automatic=True,should_stop=lambda:False)
            self.assertTrue(first.interrupted)
            self.assertEqual(self.db.execute('SELECT camera FROM recordings').fetchall(),[('other',)])
            self.assertEqual(index_control.read(self.db)['pending_units'],[['cam','2026-11-23']])
            busy.clear()
            with contextlib.closing(database.open_db(self.target)) as reopened:
                final=index_control.run(cfg,reopened,automatic=True,should_stop=lambda:False)
                self.assertFalse(final.interrupted)
                self.assertEqual(index_control.read(reopened)['state'],'done')
                self.assertEqual(index_control.read(reopened)['units_done'],2)
                self.assertEqual(reopened.execute('SELECT camera FROM recordings ORDER BY camera').fetchall(),[('cam',),('other',)])
                self.assertTrue(workers.index_coverage_ready(reopened,cfg,self.marker))
        self.assertEqual(calls,['cam','other','cam'])

    def test_native_priority_rotation_empty_index_preserves_pending_backup(self):
        """Real InnoDB + real synthetic MP4, with no prior recording rows."""
        import shutil,subprocess,time
        from datetime import timedelta
        from types import SimpleNamespace
        from sunhill_nvr import backup,priority_index,rotation,security,workers
        source=self.root.parent/'synthetic.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=64x64:r=5','-t','1','-c:v','libx264','-threads','1',str(source)],check=True,timeout=20)
        start=datetime.fromtimestamp(int(time.time())-7200,timezone.utc)
        paths=[]
        for camera,offset in [('cam',0),('other',60),('cam',120)]:
            stamp=start+timedelta(seconds=offset)
            path=self.root/camera/stamp.strftime('%Y/%m/%d')/stamp.strftime('%H%M%S.mp4')
            path.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,path);os.utime(path,(1,1));paths.append(path)
        cfg=SimpleNamespace(archive=self.root,archive_lock=self.root.parent/'lock',timezone='UTC',database=self.root.parent/'state')
        token='A'*43
        with self.db:
            self.db.execute('INSERT INTO system_settings(`key`,value) VALUES(?,?)',(backup.TOKEN_KEY,security.token_hash(token)))
        data={'event_id':'priority-test','cameras':[1],'start':start.isoformat(),'end':(start+timedelta(seconds=2)).isoformat(),
              'destination':{'protocol':'ftp','host':'backup.example','username':'alarm','password':'test-only','directory':'/archive'}}
        backup.enqueue(self.db,cfg.database,'Bearer '+token,data)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM recordings').fetchone(),(0,))
        self.assertFalse(backup.protected(self.db,str(paths[0].relative_to(self.root))))
        activity=lambda _:False
        result=retention.run(self.root,self.marker,minimum=5,target=10,lock_file=cfg.archive_lock,
            protected=lambda path:backup.protected(self.db,path),active=activity,free=lambda _:0 if paths[1].exists() else 10,
            preview=False,candidates=lambda:rotation.physical_candidates(self.root,timezone_name='UTC'),
            prepare_page=lambda page:priority_index.prefetch(cfg,self.db,page,guard=lambda:True,activity=activity),
            index_missing=lambda path,fd,info:priority_index.verify(cfg,self.db,path,fd,info,guard=lambda:True),
            verified_index=lambda path,info:pending_index.indexed(self.db,path,info),
            before_remove=lambda path:rotation_metadata.remember(self.db,self.root,self.marker,path))
        self.assertTrue(result.reached_target);self.assertEqual(result.selected,(str(paths[1].relative_to(self.root)),))
        self.assertTrue(paths[0].exists());self.assertTrue(backup.protected(self.db,str(paths[0].relative_to(self.root))))
        self.assertTrue(paths[2].exists());self.assertFalse(paths[1].exists())
        self.assertEqual(result.indexed_count,3)

    def test_native_rotation_reconnect_after_killed_session(self):
        """Kill only our disposable test session, not the database server."""
        from types import SimpleNamespace
        import mariadb
        from sunhill_nvr import database,rotation_service,workers
        cfg=SimpleNamespace(archive=self.root,archive_lock=self.root.parent/'lock',timezone='UTC',mariadb=self.target,
                            minimum_free=100,free_buffer=100)
        connection_id=self.db.execute('SELECT CONNECTION_ID()').fetchone()[0]
        def interrupt(*args,**kwargs):
            with contextlib.closing(mariadb.connect(unix_socket=self.target.unix_socket,user='root',autocommit=True)) as raw,contextlib.closing(raw.cursor()) as cursor:
                cursor.execute('KILL CONNECTION '+str(int(connection_id)))
            self.db.execute('SELECT 1').fetchone()
            self.fail('killed connection unexpectedly survived')
        with patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'detector',return_value=lambda _:False),patch.object(retention,'run',side_effect=interrupt):
            with self.assertRaises(database.DB_ERRORS):workers.retention_once(cfg,self.db,preview=False)
        with contextlib.closing(database.open_db(self.target)) as reopened:
            self.assertEqual(rotation_service.last_cycle(reopened)['status'],'deferred')
            self.assertEqual(reopened.execute('SELECT COUNT(*) FROM rotation_history').fetchone(),(0,))
            self.assertEqual(reopened.execute('SELECT 1').fetchone(),(1,))

    def test_native_restored_video_deferred_then_indexed_without_metadata_loss(self):
        import subprocess
        from types import SimpleNamespace
        from sunhill_nvr import index_control,workers
        cfg=SimpleNamespace(archive=self.root,archive_lock=self.root.parent/'lock',timezone='Europe/Warsaw')
        video=self.root/'cam/2020/12/13/20201213T120000+0100.mp4'
        video.parent.mkdir(parents=True)
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=160x90:r=10',
                        '-t','5','-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True)
        start=int(datetime.fromisoformat('2020-12-13T12:00:00+01:00').timestamp())
        with self.db:
            self.db.executemany("INSERT INTO camera_metadata_history VALUES(1,?,'[]','native:onvif:test')",
                                [((start+2)*1000,),((start+90)*1000,)])
            self.db.execute("INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source) VALUES(1,?,?,'person','camera-object')",
                            (start,start+3))
        with patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'detector',return_value=lambda path:False):
            first=index_control.run(cfg,self.db,automatic=True,should_stop=lambda:False)
            self.assertTrue(first.interrupted)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM camera_metadata_history').fetchone()[0],2)
            self.assertFalse(workers.index_coverage_ready(self.db,cfg,self.marker))
            os.utime(video,(start+5,start+5))
            final=index_control.run(cfg,self.db,automatic=True,should_stop=lambda:False)
            self.assertFalse(final.interrupted)
            self.assertEqual(index_control.read(self.db)['state'],'done')
            self.assertTrue(workers.index_coverage_ready(self.db,cfg,self.marker))
            self.assertEqual(self.db.execute('SELECT stamp_ms FROM camera_metadata_history').fetchall(),[((start+2)*1000,)])
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM event_markers').fetchone()[0],1)
            self.assertTrue(video.is_file())
