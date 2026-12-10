import contextlib
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import mariadb_prepare_lab as lab
from sunhill_nvr import archive,database,jobs,security

class LabTests(unittest.TestCase):
    def test_refuse_nonlab_target_before_reading_source(self):
        with patch.object(lab,'prepare') as prepare:
            with self.assertRaises(ValueError):lab.prepare_lab(Path('/unused'),Path('/unused2'),Mock(),expected_database='sunhill_nvr')
            prepare.assert_not_called()
    def test_refuse_nonempty_target_before_reading_source(self):
        conn=Mock(autocommit=False);cur=conn.cursor.return_value
        cur.fetchone.side_effect=[('sunhill_test_x',),(1,)]
        with patch.object(lab,'prepare') as prepare:
            with self.assertRaisesRegex(RuntimeError,'empty'):lab.prepare_lab(Path('/unused'),Path('/unused2'),conn,expected_database='sunhill_test_x')
            prepare.assert_not_called()
    def test_reject_stale_archive_identity(self):
        conn=Mock();cur=conn.cursor.return_value
        cur.fetchall.side_effect=[[(n,) for n in range(1,20)],[(1,100)]];cur.fetchone.return_value=(101,)
        with self.assertRaisesRegex(RuntimeError,'sequence is stale'):lab.verify_runtime(conn)
    def test_verify_runtime_highwater_after_deleted_recordings(self):
        conn=Mock();cur=conn.cursor.return_value
        cur.fetchall.side_effect=[[(n,) for n in range(1,20)],[(1,200)],[(1,)],[(n,) for n in ('archive','authorization','backup','export')]]
        cur.fetchone.return_value=(101,)
        self.assertEqual(lab.verify_runtime(conn),200)

@unittest.skipUnless(os.environ.get('SUNHILL_TEST_MARIADB_LAB_DATABASE'),'real MariaDB laboratory requires disposable empty database')
class RealLabTests(unittest.TestCase):
    def test_full_preparation_preserves_archive_highwater(self):
        import mariadb
        name=os.environ['SUNHILL_TEST_MARIADB_LAB_DATABASE']
        self.assertTrue(name.startswith('sunhill_test_'))
        with tempfile.TemporaryDirectory() as temp,contextlib.closing(mariadb.connect(unix_socket=os.environ.get('SUNHILL_TEST_MARIADB_SOCKET','/run/mysqld/mysqld.sock'),user=os.environ.get('SUNHILL_TEST_MARIADB_USER','root'),password=os.environ.get('SUNHILL_TEST_MARIADB_PASSWORD',''),database=name,autocommit=False)) as conn:
            p=Path(temp);source=p/'source.sqlite'
            with contextlib.closing(sqlite3.connect(source)) as db:
                security.initialize(db);database.migrate(db);archive.initialize(db);jobs.initialize(db)
                with db:db.execute('UPDATE archive_recording_sequence SET highwater=123456 WHERE id=1')
            report=lab.prepare_lab(source,p/'snapshot',conn,expected_database=name)
            self.assertEqual(report['archive_recording_highwater'],123456);self.assertFalse(report['cutover'])
            # The CI runner additionally provides a restricted application
            # account. Exercise the same factory that the services use.
            if os.environ.get('SUNHILL_TEST_MARIADB_LAB_APP_USER'):
                from sunhill_nvr.config import MariaDBTarget
                secret=p/'secret';secret.write_text(os.environ['SUNHILL_TEST_MARIADB_LAB_APP_PASSWORD']);secret.chmod(0o600)
                target=MariaDBTarget(os.environ.get('SUNHILL_TEST_MARIADB_SOCKET','/run/mysqld/mysqld.sock'),name,os.environ['SUNHILL_TEST_MARIADB_LAB_APP_USER'],str(secret))
                with contextlib.closing(database.open_db(target)) as runtime:
                    self.assertEqual(runtime.dialect,'mariadb')
                    self.assertEqual(runtime.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1').fetchone(),(123456,))
                    from sunhill_nvr import sql_dialect
                    with runtime:sql_dialect.settings_set(runtime,'lab_factory_probe','verified')
                with contextlib.closing(database.open_readonly(target)) as readonly:
                    self.assertEqual(readonly.execute("SELECT value FROM system_settings WHERE `key`='lab_factory_probe'").fetchone(),('verified',))
                    with self.assertRaises(mariadb.Error):
                        with readonly:readonly.execute("DELETE FROM system_settings WHERE `key`='lab_factory_probe'")
                # Same restricted application account and real InnoDB. Test
                # the logical backup, mutation, exact restore and no fallback.
                from types import SimpleNamespace
                from sunhill_nvr import mariadb_snapshot
                cfg=SimpleNamespace(mariadb=target,database=p/'retained.sqlite')
                backup=p/'logical-backup.gz';mariadb_snapshot.backup(cfg,backup)
                with contextlib.closing(database.open_db(target)) as runtime:
                    with runtime:sql_dialect.settings_set(runtime,'lab_factory_probe','changed')
                mariadb_snapshot.restore(cfg,backup)
                with contextlib.closing(database.open_readonly(target)) as readonly:
                    self.assertEqual(readonly.execute("SELECT value FROM system_settings WHERE `key`='lab_factory_probe'").fetchone(),('verified',))
                self.assertFalse(cfg.database.exists())

if __name__=='__main__':unittest.main()
