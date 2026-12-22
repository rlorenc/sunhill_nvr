"""Mandatory isolated InnoDB tests for 3.0.16; not executed by local mocks."""
import contextlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch
from mariadb_fixture import NativeCase
from sunhill_nvr import archive,auxiliary_budget,backup,database,export_reservations,index_control,jobs,retention,workers


class NativeBackend316Tests(NativeCase):
    def make(self, camera, name='000000.mp4'):
        root=self.lab_root/'archive';path=root/camera/'2026/01/01'/name
        path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'video');os.utime(path,(1,1));return root

    def scan(self,db,root,camera,**kwargs):
        return archive.refresh(db,root,'UTC',camera=camera,dates={date(2026,1,1)},inspect_duration=lambda _:60,
            is_open=lambda _:False,mount_check=lambda:True,min_age_seconds=0,
            commit_guard=lambda:retention.wait_index_write_guard(self.lab_root/'lock'),**kwargs)

    def test_native_scoped_historical_commit_while_other_camera_locked(self):
        root=self.make('cam-a');self.make('cam-b')
        with self.db:
            self.db.begin();self.db.lock_shared('archive');archive.publication_camera_lock(self.db,['cam-a'])
            def other():
                with contextlib.closing(database.open_db(self.target,busy_ms=1000)) as conn:return self.scan(conn,root,'cam-b')
            with ThreadPoolExecutor(1) as pool:self.assertEqual(pool.submit(other).result(10).accepted,1)
        self.assertEqual(self.scan(self.db,root,'cam-a').accepted,1)
        self.assertEqual(self.db.execute('SELECT camera FROM recordings ORDER BY camera').fetchall(),[('cam-a',),('cam-b',)])
        self.assertEqual(self.db.execute('SELECT COUNT(DISTINCT id) FROM recordings').fetchone()[0],2)

    def test_native_parallel_index_checkpoint_busy_camera(self):
        root=self.make('cam-a');self.make('cam-b');cfg=SimpleNamespace(archive=root,timezone='UTC',archive_lock=self.lab_root/'lock',mariadb=self.target,minimum_free=0,free_buffer=0)
        # The HTTP producer commits before the independent coordinator runs.
        with self.db:index_control.request(self.db,start='2026-01-01',end='2026-01-01')
        barrier=threading.Barrier(2);busy={'cam-a'};owners=[]
        def scan(config,conn,**kw):
            owners.append(threading.get_ident())
            if busy:barrier.wait(5)
            if kw['camera'] in busy:raise retention.RetentionBusy()
            return self.scan(conn,root,kw['camera'],should_stop=kw['should_stop'],progress=kw['progress'])
        with patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'writes_permitted',return_value=True),patch.object(workers,'index_once',side_effect=scan),patch.object(auxiliary_budget,'sample',return_value=auxiliary_budget.Pressure(8,.1,.5,1)):
            first=index_control.run(cfg,self.db,automatic=False,should_stop=lambda:False)
            self.assertTrue(first.interrupted);state=index_control.read(self.db)
            self.assertEqual(state['pending_units'],[['cam-a','2026-01-01']]);self.assertEqual(state['units_done'],1)
            self.assertEqual(len(set(owners)),2)
            busy.clear()
            with contextlib.closing(database.open_db(self.target)) as conn:
                result=index_control.run(cfg,conn,automatic=False,should_stop=lambda:False)
                self.assertFalse(result.interrupted);self.assertEqual(index_control.read(conn)['units_done'],2)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM recordings').fetchone()[0],2)

    def test_native_distinct_backup_incidents_and_total_budget(self):
        with self.db:
            for i,incident in enumerate(('first','first','second')):
                self.db.execute("INSERT INTO backup_jobs(id,event_id,request_hash,`start`,`end`,created,updated,expires,next_attempt,status,protocol,incident_id) VALUES(?,?,?,?,?,?,?,?,?,'queued','ftp',?)",(str(i)*32,'event'+str(i),'hash','2026-01-01T00:00:00+00:00','2026-01-01T01:00:00+00:00',i,i,1000,i,incident))
        selected=backup.ready_incidents(self.db,10)
        self.assertEqual(selected,['0'*32,'2'*32]);barrier=threading.Barrier(2)
        def run(cfg,conn,jid,**kw):
            self.assertEqual(kw['transfer_limit'],2);barrier.wait(5)
            with conn:conn.execute("UPDATE backup_jobs SET status='waiting',next_attempt=200 WHERE id=?",(jid,))
        with patch.object(workers,'writes_permitted',return_value=True),patch.object(backup,'_STOP',threading.Event()):
            backup.process_incidents(SimpleNamespace(mariadb=self.target),selected,4,None,run=run)
        self.assertEqual(backup.ready_incidents(self.db,10),['1'*32])

    def test_native_reservation_cleanup_keeps_queued_and_running(self):
        jid=jobs.enqueue(self.db,1,1,{},now=100);job=jobs.claim(self.db,now=101)
        path='cam/2026/01/01/000000.mp4'
        self.assertTrue(export_reservations.reserve(self.db,job,[path],now=102))
        self.assertTrue(jobs.defer(self.db,job,now=103))
        with self.db:
            for i in range(5):
                key=export_reservations.path_prefix(f'cam/2026/01/01/00000{i+1}.mp4')+'99999'
                self.db.execute('INSERT INTO system_settings(`key`,value) VALUES(?,?)',(key,'99999'))
        self.assertEqual(export_reservations.cleanup_pending(self.db,pages=2,limit=2),4)
        self.assertEqual(export_reservations.cleanup_pending(self.db,pages=2,limit=2),1)
        self.assertTrue(export_reservations.protected(self.db,path))
