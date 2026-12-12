import contextlib
from unittest.mock import patch
from mariadb_fixture import NativeCase
from sunhill_nvr import history_retention as h, database, health_service


class NativeHistoryTests(NativeCase):
    def test_native_history_retention_and_checkpoint(self):
        with self.db:
            self.db.executemany("INSERT INTO audit_log(created_at,action,object_type,object_id) VALUES(?,'test','test','x')",[(1,)]*130+[(999999,)] )
            self.db.executemany("INSERT INTO export_jobs(user_id,camera_id,request_json,status,created,updated,result_name,worker,lease_until) VALUES(1,1,'{}',?,1,1,?,?,?)", [('failed',None,None,None),('failed','saved.mp4',None,None),('queued',None,None,None),('running',None,'lease',2000000),('done','done.mp4',None,None)])
        with patch('sunhill_nvr.workers.writes_permitted',return_value=True):
            self.assertEqual(h.prune(self.db,now=1000000)['audit'],0)
            h.set_days(self.db,'audit',1);h.set_days(self.db,'failed-export',1)
            first=h.prune(self.db,now=1000000);self.assertEqual(first['audit'],128);self.assertEqual(first['failed-export'],1)
            with contextlib.closing(database.open_db(self.target)) as reopened:
                self.assertEqual(h.prune(reopened,now=1000060)['audit'],2)
                self.assertEqual(reopened.execute('SELECT created_at FROM audit_log').fetchall(),[(999999,)])
                self.assertEqual(reopened.execute('SELECT status FROM export_jobs ORDER BY id').fetchall(),[('failed',),('queued',),('running',),('done',)])
                self.assertEqual(h.prune(reopened,now=1000120)['audit'],0)
    def test_native_malformed_duration_does_not_hide_stale_recording(self):
        with self.db:
            self.db.execute("INSERT INTO cameras VALUES(1,'cam','Cam',1)")
            self.db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode,recording_since) VALUES(1,'rtsp://x','rtsp',1)")
            self.db.execute("INSERT INTO recordings(relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES ('cam/1970/01/01/19700101T000100+0000.mp4','cam','1970-01-01T00:01:00','1970-01-01T00:01:00+00:00',7096,1,120000000000,1)")
        health_service.update(self.db,now=1000,stale_after=60)
        self.assertEqual(self.db.execute('SELECT state FROM camera_health').fetchone()[0],'stale')
        self.assertEqual(self.db.execute('SELECT last_file_at FROM camera_details').fetchone()[0],120)
    def test_native_index_verification_compares_identity_and_missing_paths(self):
        import os,time
        from pathlib import Path
        from types import SimpleNamespace
        from datetime import date
        from sunhill_nvr import index_verify
        root=self.lab_root/'archive';day=root/'cam/2026/11/23';day.mkdir(parents=True)
        p=day/'000000.mp4';p.write_bytes(b'old');os.utime(p,(1,1));info=p.stat()
        missing=day/'000100.mp4';extra=day/'000200.mp4';extra.write_bytes(b'new');os.utime(extra,(1,1))
        with self.db:
            for i,path in enumerate((p,missing),1):
                self.db.execute('INSERT INTO recordings(id,relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,1,?,?,1)',(i,str(path.relative_to(root)),'cam','2026-11-23T00:00:00','2026-11-23T00:00:00+00:00',info.st_size,info.st_mtime_ns))
            self.db.execute('INSERT INTO recording_identity(relative_path,device,inode,ctime_ns) VALUES(?,?,?,?)',(str(p.relative_to(root)),str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns)))
        with patch('sunhill_nvr.workers.storage_guard',return_value=lambda:True):
            result=index_verify.verify(SimpleNamespace(archive=root,timezone='UTC'),self.db,camera='cam',day=date(2026,11,23),now=time.time())['cameras']['cam']
        self.assertEqual((result['physical'],result['matched'],result['unindexed_or_changed'],result['indexed_rows'],result['index_missing_file']),(2,1,1,2,1))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM recordings').fetchone()[0],2)
