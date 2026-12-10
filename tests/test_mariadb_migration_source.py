import json, os, sqlite3, tempfile, unittest, sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from mariadb_migration_source import inventory, prepare, row_bytes

class MigrationSourceTests(unittest.TestCase):
    def test_typed_values_do_not_collide(self):
        self.assertEqual(len({row_bytes([v]) for v in (None,1,1.0,'1',b'1','',b'')}),7)
    def test_snapshot_preserves_wal_data_and_type_values(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);src=p/'src.sqlite';dest=p/'stage'
            with sqlite3.connect(src) as db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE parent(id INTEGER PRIMARY KEY, label TEXT, payload BLOB)')
                db.execute('CREATE TABLE child(parent_id INTEGER REFERENCES parent(id), stamp INTEGER, val REAL, PRIMARY KEY(parent_id,stamp)) WITHOUT ROWID')
                db.execute('INSERT INTO parent VALUES(?,?,?)',(9,'Podwórko',b'\x00\xff'))
                db.execute('INSERT INTO child VALUES(?,?,?)',(9,1796890000123,1.25));db.commit()
                expected=inventory(db)
                report=prepare(src,dest)
                self.assertEqual(report['rows'],2)
                self.assertEqual(os.stat(dest).st_mode&0o777,0o700)
                self.assertEqual(os.stat(dest/'source.sqlite').st_mode&0o777,0o600)
                stored=json.loads((dest/'inventory.json').read_text())
                self.assertEqual(stored['tables'],expected['tables'])
                with sqlite3.connect(dest/'source.sqlite') as copy:
                    self.assertEqual(inventory(copy),expected)
                with self.assertRaises(FileExistsError):prepare(src,dest)
                self.assertEqual(db.execute('SELECT label FROM parent').fetchone()[0],'Podwórko')
    def test_refuses_foreign_key_violation_without_output(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);src=p/'src.sqlite';dest=p/'stage'
            with sqlite3.connect(src) as db:
                db.executescript('CREATE TABLE p(id INTEGER PRIMARY KEY); CREATE TABLE c(id INTEGER PRIMARY KEY REFERENCES p(id)); INSERT INTO c VALUES(1);')
            with self.assertRaises(RuntimeError):prepare(src,dest)
            self.assertFalse(dest.exists())

    def test_dependency_order_keeps_parents_before_children(self):
        from mariadb_migration_copy import dependency_order
        p={'foreign_keys':[]};c={'foreign_keys':[(0,0,'parent')]}
        self.assertEqual(dependency_order({'child':c,'parent':p}),['parent','child'])
        with self.assertRaises(RuntimeError):dependency_order({'child':c})
        with self.assertRaises(RuntimeError):dependency_order({'parent':{'foreign_keys':[(0,0,'child')]},'child':c})

    def test_complete_current_schema_inventory(self):
        from sunhill_nvr import security,database,archive,jobs
        with tempfile.TemporaryDirectory() as t:
            p=Path(t);src=p/'db.sqlite'
            with database.open_db(src,create=True) as db:
                security.initialize(db);database.migrate(db);archive.initialize(db);jobs.initialize(db)
                db.execute("INSERT INTO cameras VALUES(101,'cam','Podwórko',1)");db.commit()
                expected=inventory(db)
                result=prepare(src,p/'snapshot')
            self.assertEqual(result['tables'],47)
            self.assertEqual(json.loads((p/'snapshot'/'inventory.json').read_text())['tables'],expected['tables'])
