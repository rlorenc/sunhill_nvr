import sqlite3, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from sunhill_nvr import cli, database
from sunhill_nvr.deferred_index import DeferredIndex

class IsolationTests(unittest.TestCase):
    def test_export_retries_busy_without_service_exit(self):
        cfg=SimpleNamespace(database=Path('/unused/db'))
        calls=[]
        def sleep(interval,stopping):calls.append(interval);stopping[0]=True
        with patch.object(cli.workers,'writes_permitted',return_value=True),patch.object(cli.database,'open_db',side_effect=sqlite3.OperationalError('database is locked')),patch.object(cli.signal,'signal'),patch.object(cli,'sleep_interruptibly',side_effect=sleep):
            cli.export_loop(cfg)
        self.assertEqual(calls,[3.0])
    def test_database_failure_after_valid_configuration_keeps_running(self):
        cfg=SimpleNamespace(database=Path('/unused/db'),archive=Path('/unused/archive'))
        worker=Mock();worker.audio_observations={};events=[];attempts=[]
        worker.tick.side_effect=lambda *a,**k:events.append(('tick',a[0]))
        worker.stop_all.side_effect=lambda:events.append(('stop',))
        def connect(*a):
            attempts.append(1)
            if len(attempts)>1:raise sqlite3.OperationalError('database is locked')
            db=sqlite3.connect(':memory:');db.executescript('CREATE TABLE system_health(name,state); CREATE TABLE system_settings(key,value);');return db
        def sleep(interval,stopping):
            if len(attempts)==2:stopping[0]=True
        with patch.object(cli.workers,'writes_permitted',return_value=True),patch.object(cli.workers,'recorder_supervisor',return_value=worker),patch.object(cli.database,'open_db',side_effect=connect),patch.object(cli.workers,'storage_guard',return_value=lambda:True),patch.object(cli.workers,'selected_recorders',return_value={'cam'}),patch.object(cli.workers,'recording_space_available',return_value=True),patch.object(cli.workers,'recording_minimum_free',return_value=1),patch.object(cli.workers,'space_for',return_value=SimpleNamespace(free_for_service=10)),patch.object(cli.workers,'update_recorder_faults'),patch.object(cli.workers,'update_recorder_audio'),patch.object(cli.signal,'signal'),patch.object(cli,'sleep_interruptibly',side_effect=sleep):
            cli.recorder_loop(cfg)
        self.assertEqual(events,[('tick',{'cam'}),('tick',{'cam'}),('stop',)])
    def test_real_sqlite_write_lock_does_not_block_submission(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);cfg=SimpleNamespace(database=p/'db.sqlite',archive=p,timezone='UTC',archive_lock=p/'lock')
            with database.open_db(cfg.database,create=True) as db:
                db.execute('CREATE TABLE test(id INTEGER)');db.commit()
                db.execute('BEGIN IMMEDIATE')
                attempted=threading.Event()
                def index(conn,*a,**k):
                    attempted.set();conn.execute('BEGIN IMMEDIATE')
                with patch('sunhill_nvr.deferred_index.workers.writes_permitted',return_value=True),patch('sunhill_nvr.deferred_index.workers.storage_guard',return_value=lambda:True),patch('sunhill_nvr.deferred_index.archive.index_published',side_effect=index):
                    worker=DeferredIndex(cfg)
                    try:
                        worker.submit(p/'x.mp4',(1,2,3,4),{})
                        self.assertTrue(attempted.wait(2))
                        start=time.monotonic()
                        for _ in range(10):worker.submit(p/'y.mp4',(1,2,3,4),{})
                        self.assertLess(time.monotonic()-start,.2)
                    finally:
                        db.rollback();worker.close()

    def test_archive_exclusive_lock_does_not_block_supervisor_or_stop_camera(self):
        import datetime as dt, fcntl, os
        from sunhill_nvr.supervisor import Supervisor
        class Proc:
            def __init__(self):self.stopped=False
            def poll(self):return 0 if self.stopped else None
            def terminate(self):self.stopped=True
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);stage=p/'stage';archive=p/'archive';stage.mkdir();archive.mkdir();clock=[0.0]
            supervisor=Supervisor(stage,archive,active=lambda p:False,spawn=lambda c:Proc(),inspect=lambda p:{},archive_lock=p/'lock',monotonic=lambda:clock[0],segment_watchdog_seconds=30)
            now=dt.datetime(2026,12,10,7,tzinfo=dt.timezone.utc).timestamp()
            supervisor.tick({'cam'},now);process=supervisor.running['cam']
            source=stage/'cam'/process.session/'2026/12/10/20261210T080000+0100.mp4';source.write_bytes(b'video')
            fd=os.open(p/'lock',os.O_CREAT|os.O_RDWR,0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);clock[0]=31
                started=time.monotonic();supervisor.tick({'cam'},now+31)
                self.assertLess(time.monotonic()-started,.5)
                self.assertTrue(source.exists());self.assertFalse(process.process.stopped)
                self.assertEqual(supervisor.blocked_cameras,{'cam'})
            finally:os.close(fd)
            clock[0]=32;supervisor.tick({'cam'},now+32)
            self.assertFalse(source.exists());self.assertFalse(process.process.stopped)
