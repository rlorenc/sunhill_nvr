"""Native installation contract and real InnoDB initialization/restore."""
import contextlib
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from sunhill_nvr import cli, database, security, mariadb_snapshot, native_schema, workers
from sunhill_nvr.config import MariaDBTarget
from sunhill_nvr.mariadb_runtime import LOCK_DOMAINS


class NativeSchemaTests(unittest.TestCase):
    def test_schema_inventory_and_foreign_key_order(self):
        names=set()
        for name,ddl in native_schema.statements():
            self.assertNotIn(name,names)
            self.assertTrue(set(re.findall(r'REFERENCES `([a-z_]+)`',ddl)) <= names)
            names.add(name)
        self.assertEqual(len(names),48)
        self.assertTrue({'schema_revision','sunhill_runtime_locks','recordings','camera_metadata_history','backup_jobs'}<=names)
        self.assertFalse({'schema_migrations','ftp_accounts','camera_ftp_accounts'} & names)

    def test_existing_database_is_never_modified(self):
        conn=Mock();cur=conn.cursor.return_value
        cur.fetchone.side_effect=[('sunhill_test_native',16384,'11.8.6-MariaDB'),(1,)]
        with self.assertRaisesRegex(RuntimeError,'empty'):native_schema.create_empty(conn,'sunhill_test_native')
        self.assertFalse(any(c.args[0].startswith(('CREATE','DELETE','INSERT','DROP')) for c in cur.execute.call_args_list))
        conn.commit.assert_not_called()

    def test_wrong_schema_target_is_never_modified(self):
        conn=Mock();conn.cursor.return_value.fetchone.return_value=('wrong',16384,'11.8.6-MariaDB')
        with self.assertRaisesRegex(RuntimeError,'unexpected'):native_schema.create_empty(conn,'sunhill_test_native')
        conn.commit.assert_not_called()

    def test_native_snapshot_value_codec(self):
        for value in (None,0,2**63-1,-3,1.25,-0.0,'ą\0',b'\0\xff'):
            self.assertEqual(mariadb_snapshot.decode(mariadb_snapshot.encode(value)),value)


@unittest.skipUnless(os.environ.get('SUNHILL_TEST_MARIADB_DATABASE'),'requires isolated real InnoDB schema')
class RealNativeSchemaTests(unittest.TestCase):
    def test_fresh_schema_setup_and_snapshot_roundtrip(self):
        import mariadb
        name=os.environ['SUNHILL_TEST_MARIADB_DATABASE'];self.assertTrue(name.startswith('sunhill_test_'))
        socket=os.environ.get('SUNHILL_TEST_MARIADB_SOCKET','/run/mysqld/mysqld.sock')
        with contextlib.closing(mariadb.connect(unix_socket=socket,user='root',database=name,autocommit=False)) as raw:
            self.assertEqual(native_schema.create_empty(raw,name),48)
            with self.assertRaisesRegex(RuntimeError,'empty'):native_schema.create_empty(raw,name)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);credential=root/'password';credential.write_text(os.environ['SUNHILL_TEST_MARIADB_SCHEMA_APP_PASSWORD']);credential.chmod(0o600)
            cfg=SimpleNamespace(mariadb=MariaDBTarget(socket,name,os.environ['SUNHILL_TEST_MARIADB_SCHEMA_APP_USER'],str(credential)),database=root/'state',minimum_free=100,free_buffer=50)
            token=cli.initialize_setup(cfg)
            with contextlib.closing(database.open_db(cfg.mariadb)) as db:
                security.complete_setup(db,token,'admin','StrongTestPassword123!')
                self.assertEqual(db.execute('SELECT username,role FROM users').fetchall(),[('admin','admin')])
                self.assertEqual(db.execute('SELECT name FROM sunhill_runtime_locks ORDER BY name').fetchall(),[(n,) for n in sorted(LOCK_DOMAINS)])
                self.assertTrue(database.rtsp_only(db))
                with db:
                    db.execute("INSERT INTO cameras VALUES(1,'cam','Brama',1)")
                    db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,'rtsp://host/live','rtsp')")
                    db.execute('UPDATE archive_recording_sequence SET highwater=123')
                self.assertEqual(workers.selected_recorders(db),{'cam'})
            with self.assertRaisesRegex(RuntimeError,'already initialized'):cli.initialize_setup(cfg)
            cli.validate_database(cfg)
            snapshot=root/'backup.innodb.gz';mariadb_snapshot.backup(cfg,snapshot)
            with contextlib.closing(database.open_db(cfg.mariadb)) as db,db:
                db.execute("UPDATE cameras SET name='changed'")
                db.execute('UPDATE archive_recording_sequence SET highwater=999')
            mariadb_snapshot.restore(cfg,snapshot)
            with contextlib.closing(database.open_db(cfg.mariadb)) as db:
                self.assertEqual(db.execute('SELECT name FROM cameras').fetchall(),[('Brama',)])
                self.assertEqual(db.execute('SELECT highwater FROM archive_recording_sequence').fetchone(),(123,))
            self.assertFalse(cfg.database.exists())
            with contextlib.closing(database.open_readonly(cfg.mariadb)) as db:
                with self.assertRaises(mariadb.Error):
                    with db:db.execute("UPDATE cameras SET name='forbidden'")
