import contextlib
import io
import sqlite3
import unittest
from unittest.mock import patch
from sunhill_nvr import mariadb_snapshot as snap


def col(name):return [name,'text','YES','NEVER','',None,None,None]
SCHEMA={'parent':{'columns':[col('id'),col('value')],'keys':['id'],'parents':[],'foreign':[]},
        'child':{'columns':[col('id'),col('parent_id'),col('data')],'keys':['id'],'parents':['parent'],'foreign':[['fk','parent_id','parent','id']]}}


class LocalConn:
    """Use actual transaction rollback in SQLite to test the format algorithm.
    SQL schema discovery and MariaDB snapshot start are deliberately mocked.
    This is not a test of InnoDB semantics or MariaDB's connector.
    """
    def __init__(self):
        self.db=sqlite3.connect(':memory:');self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript('CREATE TABLE parent(id INTEGER PRIMARY KEY,value TEXT);CREATE TABLE child(id INTEGER PRIMARY KEY,parent_id INTEGER REFERENCES parent(id),data BLOB)')
    def cursor(self,**kwargs):return self.db.cursor()
    def commit(self):self.db.commit()
    def rollback(self):self.db.rollback()
    def close(self):self.db.close()


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.conn=LocalConn();self.addCleanup(self.conn.close)
        self.conn.db.execute('INSERT INTO parent VALUES(?,?)',(1,'Zażółć\0'))
        self.conn.db.execute('INSERT INTO child VALUES(?,?,?)',(2,1,b'\0\xff'))
        self.conn.commit()
        for name,value in [('schema_for',lambda c:SCHEMA),('begin_snapshot',lambda c:c.db.execute('BEGIN'))]:
            mock=patch.object(snap,name,value);mock.start();self.addCleanup(mock.stop)
    def snapshot(self):
        stream=io.BytesIO();snap.backup_to(self.conn,stream);return stream.getvalue()
    def change(self):
        self.conn.db.execute("UPDATE parent SET value='new'");self.conn.commit()
    def test_roundtrip(self):
        original=self.snapshot();self.change();snap.restore_from(self.conn,io.BytesIO(original))
        self.assertEqual(self.conn.db.execute('SELECT * FROM parent').fetchall(),[(1,'Zażółć\0')])
        self.assertEqual(self.conn.db.execute('SELECT * FROM child').fetchall(),[(2,1,b'\0\xff')])
        self.assertEqual(self.snapshot(),original)
    def test_truncated_rollback(self):
        original=self.snapshot();self.change()
        with self.assertRaises(ValueError):snap.restore_from(self.conn,io.BytesIO(original[:-10]))
        self.assertEqual(self.conn.db.execute('SELECT value FROM parent').fetchone(),('new',))
    def test_bad_digest_rolls_back(self):
        original=self.snapshot();self.change();original=original.replace(b'Za',b'Xa',1)
        with self.assertRaises(ValueError):snap.restore_from(self.conn,io.BytesIO(original))
        self.assertEqual(self.conn.db.execute('SELECT value FROM parent').fetchone(),('new',))
    def test_schema_mismatch_no_delete(self):
        original=self.snapshot();self.change();original=original.replace(b'sunhill-innodb-logical-v1',b'sunhill-innodb-logical-v2')
        with self.assertRaisesRegex(ValueError,'schema mismatch'):snap.restore_from(self.conn,io.BytesIO(original))
        self.assertEqual(self.conn.db.execute('SELECT value FROM parent').fetchone(),('new',))
    def test_typed_values(self):
        for value in (None,0,2**63-1,-3,1.25,-0.0,'ą\0',b'\0\xff'):
            self.assertEqual(snap.decode(snap.encode(value)),value)
        for bad in (['i','000'],['s',4],['b','!'],['f','0x1p0'],['x',None]):
            with self.assertRaises((ValueError,TypeError)):snap.decode(bad)

if __name__=='__main__':unittest.main()
