import contextlib
import os
from datetime import datetime
from unittest.mock import patch
from mariadb_fixture import NativeCase
from sunhill_nvr import backup_queue,database,jobs,rotation_metadata,scoped_coverage,retention
from sunhill_nvr.storage import identify_directory


class NativeBackend314Tests(NativeCase):
    def test_native_durable_backup_queue_reconnect_and_retry(self):
        jid='a'*32;first='2026-01-01T00:00:00+00:00';p='cam/2026/01/01/000000.mp4';q='cam/2026/01/01/000100.mp4'
        with self.db:
            self.db.execute("INSERT INTO backup_jobs(id,event_id,request_hash,`start`,`end`,created,updated,expires,next_attempt,status,protocol) VALUES(?,?,?,?,?,1,1,99999999,1,'running','ftp')",(jid,'test','hash',first,'2026-01-02T00:00:00+00:00'))
        backup_queue.refresh(self.db,jid,[(1,p,first),(1,q,'2026-01-01T00:01:00+00:00')],100)
        with contextlib.closing(database.open_db(self.target)) as new:
            self.assertFalse(backup_queue.due(new,jid,101))
            self.assertEqual(list(backup_queue.ready_paths(new,jid,101)),[[q,p]])
            with new:
                new.execute('INSERT INTO backup_attempts(job_id,relative_path,next_attempt,attempts) VALUES(?,?,200,1)',(jid,q))
            self.assertEqual(list(backup_queue.ready_paths(new,jid,101)),[[p]])
            backup_queue.acknowledge(new,jid,p,first)
            self.assertEqual(list(backup_queue.ready_paths(new,jid,101)),[[p]])
            with new:
                new.execute('INSERT INTO backup_files(job_id,camera_id,relative_path,`start`,`end`,size,sha256,remote_path) VALUES(?,1,?,?,?,1,?,?)',(jid,p,first,'2026-01-01T00:01:00+00:00','0'*64,'target/a.mp4'))
            backup_queue.acknowledge(new,jid,p,first)
            self.assertEqual(list(backup_queue.ready_paths(new,jid,201)),[[q]])
            with new:new.execute("UPDATE backup_jobs SET status='completed' WHERE id=?",(jid,))
            backup_queue.clean_terminal(new)
            self.assertEqual(new.execute("SELECT COUNT(*) FROM system_settings WHERE `key` LIKE 'backup-queue%' ").fetchone()[0],0)

    def test_native_scoped_metadata_without_full_index(self):
        root=self.lab_root/'archive';day=root/'cam/2026/01/01';day.mkdir(parents=True)
        removed=day/'000000.mp4';neighbor=day/'000100.mp4';removed.write_bytes(b'old');neighbor.write_bytes(b'new')
        other=root/'other/2026/01/01';other.mkdir(parents=True);(other/'000000.mp4').write_bytes(b'unindexed')
        marker=identify_directory(root);first='2026-01-01T00:00:00+00:00';start=int(datetime.fromisoformat(first).timestamp())
        def add(rid,path,stamp,duration):
            os.utime(path,(1,1));info=path.stat();relative=str(path.relative_to(root))
            with self.db:
                self.db.execute('INSERT INTO recordings(id,relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?,1)',(rid,relative,'cam',stamp[:19],stamp,duration,info.st_size,info.st_mtime_ns))
                self.db.execute('INSERT INTO recording_identity(relative_path,device,inode,ctime_ns) VALUES(?,?,?,?)',(relative,str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns)))
        with self.db:
            self.db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)")
            for source,stamp in [('reolink',start+10),('reolink',start+70),('home_assistant',start+10)]:
                self.db.execute("INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source) VALUES(1,?,?,'person',?)",(stamp,stamp+1,source))
        add(1,removed,first,120)
        rotation_metadata.remember(self.db,root,marker,str(removed.relative_to(root)));removed.unlink()
        def drain():
            return rotation_metadata.drain(self.db,root,marker,guard=lambda:True,lock=lambda:retention.rotation_archive_lock(self.lab_root/'archive.lock'),now=start+20000,allow_metadata=False,budget=30,scope_proof=lambda slug,spans,stop:scoped_coverage.prove(self.db,root,slug,spans,guard=lambda:True,timezone_name='UTC',should_stop=stop))
        with patch('sunhill_nvr.workers.writes_permitted',return_value=True):
            self.assertEqual(drain(),0)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM event_markers').fetchone()[0],3)
            add(2,neighbor,'2026-01-01T00:01:00+00:00',60)
            self.assertEqual(drain(),1)
            self.assertEqual(self.db.execute('SELECT source,started_at FROM event_markers ORDER BY id').fetchall(),[('reolink',start+70),('home_assistant',start+10)])

    def test_native_independent_export_row_operations(self):
        from sunhill_nvr import sql_dialect as sql
        jid=jobs.enqueue(self.db,1,1,{},now=1);job=jobs.claim(self.db,now=2)
        with self.db:
            sql.begin_write(self.db,'export')
            with contextlib.closing(database.open_db(self.target,busy_ms=1000)) as new:
                self.assertGreater(jobs.enqueue(new,1,1,{},now=3),jid)
                self.assertTrue(jobs.reserve_result(new,job,f'export-{jid}-'+('a'*16)+'.mp4',now=4))
