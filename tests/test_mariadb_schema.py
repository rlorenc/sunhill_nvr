import contextlib
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from mariadb_schema import source_tables, ddl_for, provision, shape
from mariadb_migration_source import prepare
from mariadb_migration_copy import copy_snapshot, write_batch
from sunhill_nvr import security, database, archive, jobs


def initialize(db):
    security.initialize(db);database.migrate(db);archive.initialize(db);jobs.initialize(db)
    with db:
        db.execute("INSERT INTO cameras VALUES(101,'cam','Podwórko',1)")
        db.execute("INSERT INTO camera_metadata_history VALUES(101,1796890000123,'[]','source')")
        db.execute("INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source) VALUES(101,1796890000,NULL,'person','reolink')")
        db.execute("INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source) VALUES(101,1796890001,1796890002,'motion','reolink')")
        db.execute("INSERT INTO recordings VALUES(9000000000,'cam/a.mp4','cam','2026-12-10',?,NULL,100,1,1796890000000000000,1)",('2026-12-10T07:00:00+00:00',))


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);initialize(self.db)
    def test_schema19_and_all_foreign_dependencies(self):
        names=source_tables(self.db);self.assertEqual(len(names),47)
        seen=set()
        for name,ddl in ddl_for(names):
            self.assertIn('ENGINE=InnoDB',ddl)
            self.assertTrue({fk[2] for fk in shape()[name]['foreign_keys']}<=seen)
            seen.add(name)
        self.assertEqual(seen,names)
        self.assertEqual(len(ddl_for(set(shape()))),49)
    def test_reject_unknown_tables_and_columns(self):
        self.db.execute('CREATE TABLE unexpected(id INTEGER PRIMARY KEY)')
        with self.assertRaisesRegex(RuntimeError,'table set'):source_tables(self.db)
        self.db.execute('DROP TABLE unexpected');self.db.execute('ALTER TABLE cameras ADD COLUMN extra TEXT')
        with self.assertRaisesRegex(RuntimeError,'column layout'):source_tables(self.db)
    def test_reject_unrepresentable_key(self):
        self.db.execute('UPDATE cameras SET slug=?',('x'*65,))
        with self.assertRaisesRegex(RuntimeError,'cameras.slug'):source_tables(self.db)
    def test_preflight_validates_large_table_in_one_query(self):
        statements=[];self.db.set_trace_callback(statements.append)
        try:source_tables(self.db)
        finally:self.db.set_trace_callback(None)
        scans=[q for q in statements if q.startswith('SELECT CASE') and 'FROM "camera_metadata_history"' in q]
        self.assertEqual(len(scans),1)
        self.db.execute("UPDATE camera_metadata_history SET stamp_ms='bad'")
        with self.assertRaisesRegex(RuntimeError,'camera_metadata_history.stamp_ms'):source_tables(self.db)

    def test_null_bulk_parameter_masks(self):
        cur=Mock();write_batch(cur,'table',['id','x'],[(1,None),(2,'ą'),(3,None)])
        calls=cur.executemany.call_args_list
        self.assertEqual(calls[0].args,('INSERT INTO `table` (`id`,`x`) VALUES (?,NULL)',[(1,),(3,)]))
        self.assertEqual(calls[1].args,('INSERT INTO `table` (`id`,`x`) VALUES (?,?)',[(2,'ą')]))
    def test_no_truncation_of_remote_path(self):
        ddl=dict(ddl_for(set(shape())))['backup_segments']
        self.assertIn('`remote_path` LONGTEXT',ddl)
        self.assertIn('UNHEX(SHA2(`remote_path`,256))',ddl)
        self.assertIn('UNIQUE KEY `idx_backup_segment_remote`',ddl)


@unittest.skipUnless(os.environ.get('SUNHILL_TEST_MARIADB_DATABASE'), 'real MariaDB integration requires disposable empty database')
class RealMariaDBTests(unittest.TestCase):
    def test_provision_and_verified_copy(self):
        import mariadb
        name=os.environ['SUNHILL_TEST_MARIADB_DATABASE']
        self.assertTrue(name.startswith('sunhill_test_'),'never test against production database')
        with tempfile.TemporaryDirectory() as tmp, contextlib.closing(mariadb.connect(
            unix_socket=os.environ.get('SUNHILL_TEST_MARIADB_SOCKET','/run/mysqld/mysqld.sock'),
            user=os.environ.get('SUNHILL_TEST_MARIADB_USER','root'),password=os.environ.get('SUNHILL_TEST_MARIADB_PASSWORD',''),database=name,autocommit=False)) as conn:
            root=Path(tmp);source=root/'source.db'
            with contextlib.closing(sqlite3.connect(source)) as db:
                initialize(db);expected=prepare(source,root/'snapshot');self.assertEqual(provision(db,conn),47)
            result=copy_snapshot(root/'snapshot',conn,batch_size=2)
            self.assertEqual(result['rows'],expected['rows'])
            with contextlib.closing(conn.cursor()) as cur:
                cur.execute('SELECT interval_end FROM event_markers ORDER BY id')
                self.assertEqual(cur.fetchall(),[(1796890000,),(1796890002,)])
                cur.execute('SELECT name FROM cameras WHERE id=101');self.assertEqual(cur.fetchone()[0],'Podwórko')
