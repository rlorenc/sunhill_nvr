import contextlib, sqlite3, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sunhill_nvr import archive, database, pending_index, retention, workers, security, jobs
from sunhill_nvr.config import MariaDBTarget
from sunhill_nvr.deferred_index import DeferredIndex

class PendingIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        p=Path(self.temp.name);root=p/'archive';root.mkdir()
        self.cfg=SimpleNamespace(database=p/'db.sqlite',archive=root,timezone='UTC',archive_lock=p/'lock',
            mariadb=MariaDBTarget('/run/mysqld/mysqld.sock','sunhill_test_x','sunhill','/unused/password'))
        self.path=root/'cam'/'2026'/'12'/'10'/'20261210T080000+0000.mp4'
        self.path.parent.mkdir(parents=True);self.path.write_bytes(b'video')
        st=self.path.stat();self.signature=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)
        self.probe={'format':{'duration':'5','start_time':'0'},'streams':[{'codec_type':'video','duration':'5','start_time':'0'}]}
        with contextlib.closing(database.open_db(self.cfg.database,create=True)) as db:
            security.initialize(db);database.migrate(db);archive.initialize(db);jobs.initialize(db)
    def test_persist_restart_and_ack_after_commit(self):
        path=pending_index.remember(self.cfg,self.path,self.signature,self.probe)
        self.assertEqual(pending_index.entries(self.cfg),[path])
        with contextlib.closing(database.open_db(self.cfg.database)) as db,patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'writes_permitted',return_value=True):
            self.assertTrue(pending_index.replay(self.cfg,db,path))
            self.assertEqual(db.execute('SELECT relative_path FROM recordings').fetchone(),(str(self.path.relative_to(self.cfg.archive)),))
            self.assertTrue(pending_index.indexed(db,str(self.path.relative_to(self.cfg.archive)),self.path.stat()))
            self.assertFalse(path.exists())
    def test_locked_database_keeps_marker(self):
        path=pending_index.remember(self.cfg,self.path,self.signature,self.probe)
        with contextlib.closing(database.open_db(self.cfg.database)) as db,patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'writes_permitted',return_value=True),patch.object(archive,'index_published',side_effect=sqlite3.OperationalError('database is locked')):
            with self.assertRaises(sqlite3.OperationalError):pending_index.replay(self.cfg,db,path)
            self.assertTrue(path.exists())
        with contextlib.closing(database.open_db(self.cfg.database)) as db,patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'writes_permitted',return_value=True):
            self.assertTrue(pending_index.replay(self.cfg,db,path))
    def test_changed_file_requires_scan(self):
        path=pending_index.remember(self.cfg,self.path,self.signature,self.probe)
        self.path.write_bytes(b'different footage')
        with contextlib.closing(database.open_db(self.cfg.database)) as db,patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'writes_permitted',return_value=True),patch.object(archive,'index_published') as publish:
            self.assertFalse(pending_index.replay(self.cfg,db,path));publish.assert_not_called();self.assertTrue(path.exists())
    def test_marker_ack_does_not_remove_new_marker(self):
        path=pending_index.remember(self.cfg,self.path,self.signature,self.probe)
        old=pending_index.read(path)[-1]
        # Atomic replacement allocates another inode while the old exists.
        pending_index.remember(self.cfg,self.path,self.signature,self.probe)
        pending_index.ack(path,old)
        self.assertTrue(path.exists())
    def test_reject_unsafe_relative(self):
        for path in ('../bad.mp4','/tmp/bad.mp4','cam/2026/12/10/bad.mp4'):
            with self.assertRaises(ValueError):pending_index.relative_path(path)
    def test_database_outage_does_not_prevent_spooling(self):
        with patch.object(workers,'writes_permitted',return_value=True),patch.object(database,'open_db',side_effect=sqlite3.OperationalError('database is locked')):
            worker=DeferredIndex(self.cfg)
            try:
                worker.submit(self.path,self.signature,self.probe)
                self.assertEqual(len(pending_index.entries(self.cfg)),1)
            finally:worker.close()
        self.assertEqual(len(pending_index.entries(self.cfg)),1)
    def test_rotation_does_not_remove_unindexed_recording(self):
        from sunhill_nvr.storage import identify_directory
        with contextlib.closing(database.open_db(self.cfg.database)) as db:
            result=retention.run(self.cfg.archive,identify_directory(self.cfg.archive),minimum=10,target=20,lock_file=self.cfg.archive_lock,
                protected=lambda _:False,active=lambda _:False,free=lambda _:0,preview=False,timezone_name='UTC',
                verified_index=lambda relative,info:pending_index.indexed(db,relative,info))
            self.assertEqual(result.selected,());self.assertTrue(self.path.exists())

if __name__=='__main__':unittest.main()
