"""Mandatory real InnoDB scenarios; only the isolated runner enables them."""
import contextlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from mariadb_fixture import NativeCase
from sunhill_nvr import archive, backup_queue, database, jobs, pending_index, sql_dialect, workers

INSPECTION={'format':{'duration':60},'streams':[{'codec_type':'video'}]}

class NativeBackend315Tests(NativeCase):
    def test_native_parallel_camera_publication_and_sequence_reservation(self):
        root=self.lab_root/'archive'
        def make(camera,name):
            path=root/camera/'2026/01/01'/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'video');os.utime(path,(1,1));return path
        a=make('cam-a','000000.mp4');b=make('cam-b','000000.mp4')
        def publish(db,path):
            info=path.stat();archive.index_published(db,root,path,'UTC',(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns),INSPECTION,mount_check=lambda:True)
            return db.execute('SELECT id FROM recordings WHERE relative_path=?',(str(path.relative_to(root)),)).fetchone()[0]
        burned=list(archive.reserve_publication_ids(self.db,2))
        # Hold a shared archive transaction and one camera lock. An unrelated
        # camera must commit while this transaction remains open.
        with self.db:
            self.db.begin();self.db.lock_shared('archive');archive.publication_camera_lock(self.db,['cam-a'])
            def independent():
                with contextlib.closing(database.open_db(self.target,busy_ms=1000)) as other:return publish(other,b)
            with ThreadPoolExecutor(1) as pool:bid=pool.submit(independent).result(10)
        # Same-camera publication lock must serialize, unlike the independent one.
        with self.db:
            self.db.begin();self.db.lock_shared('archive');archive.publication_camera_lock(self.db,['cam-a'])
            def same_camera():
                with contextlib.closing(database.open_db(self.target,busy_ms=1000)) as other,other:
                    other.begin();other.lock_shared('archive')
                    archive.publication_camera_lock(other,['cam-a'])
            with ThreadPoolExecutor(1) as pool:
                with self.assertRaises(Exception) as caught:pool.submit(same_camera).result(8)
                self.assertEqual(getattr(caught.exception,'errno',None),1205)
        aid=publish(self.db,a)
        self.assertGreater(min(aid,bid),max(burned));self.assertNotEqual(aid,bid)
        before=self.db.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1').fetchone()[0]
        self.assertEqual(publish(self.db,a),aid)
        self.assertEqual(self.db.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1').fetchone()[0],before)
        # A competing exclusive archive operation must still wait.
        with self.db:
            self.db.begin();self.db.lock_shared('archive')
            def exclusive():
                with contextlib.closing(database.open_db(self.target,busy_ms=1000)) as other:
                    try:sql_dialect.begin_write(other,'archive')
                    except Exception as e:return getattr(e,'errno',None)
            with ThreadPoolExecutor(1) as pool:self.assertEqual(pool.submit(exclusive).result(8),1205)

    def test_native_publication_feeds_backup_queue_after_index_commit(self):
        root=self.lab_root/'archive';path=root/'cam/2026/01/01/000000.mp4';path.parent.mkdir(parents=True);path.write_bytes(b'video');os.utime(path,(1,1))
        cfg=SimpleNamespace(archive=root,archive_lock=self.lab_root/'lock',timezone='UTC',database=self.lab_root/'state')
        first='2026-01-01T00:00:00+00:00';end='2026-01-01T00:01:00+00:00';jid='a'*32
        now=int(time.time())
        with self.db:
            self.db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)")
            self.db.execute("INSERT INTO backup_jobs(id,event_id,request_hash,`start`,`end`,created,updated,expires,next_attempt,status,protocol) VALUES(?,?,?,?,?,?,?,?,?,'running','ftp')",(jid,'test','hash',first,end,now,now,now+600,now))
            self.db.execute("INSERT INTO backup_cameras(job_id,camera_id,slug) VALUES(?,1,'cam')",(jid,))
        st=path.stat();marker=pending_index.remember(cfg,path,(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns),INSPECTION)
        with patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'writes_permitted',return_value=True):
            self.assertEqual(pending_index.replay_batch(cfg,self.db,[marker]),1)
        self.assertFalse(marker.exists())
        with contextlib.closing(database.open_db(self.target)) as other:
            relative=str(path.relative_to(root));self.assertEqual(list(backup_queue.ready_paths(other,jid,now)),[[relative]])
            self.assertEqual(backup_queue.publish_indexed(other,[relative],now=now),1)
            self.assertEqual(list(backup_queue.ready_paths(other,jid,now)),[[relative]])

    def test_native_heartbeat_independent_of_global_export_lock(self):
        jid=jobs.enqueue(self.db,1,1,{},now=100);job=jobs.claim(self.db,now=101)
        self.assertEqual(job.id,jid)
        with self.db:
            sql_dialect.begin_write(self.db,'export')
            def beat():
                with contextlib.closing(database.open_db(self.target,busy_ms=1000)) as other:return jobs.heartbeat(other,job,.4,now=102)
            with ThreadPoolExecutor(1) as pool:self.assertTrue(pool.submit(beat).result(8))
        self.assertEqual(self.db.execute('SELECT progress FROM export_jobs WHERE id=?',(jid,)).fetchone()[0],.4)
