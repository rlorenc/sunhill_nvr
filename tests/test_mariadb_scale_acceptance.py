import contextlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import mariadb_scale_acceptance as scale
from mariadb_schema import source_tables
from mariadb_prepare_lab import prepare_lab
from sunhill_nvr import database, object_analytics
from sunhill_nvr.config import MariaDBTarget


class ScaleFixtureTests(unittest.TestCase):
    def test_fixture_schema_and_retention_boundaries(self):
        with tempfile.TemporaryDirectory() as temp:
            source=Path(temp)/'source.sqlite';report=scale.create_source(source,8*scale.MIB)
            self.assertGreaterEqual(report['source_bytes'],8*scale.MIB)
            self.assertEqual(report['camera_count'],11)
            self.assertGreater(report['metadata_rows'],scale.CAMERAS*scale.GAP)
            self.assertEqual(source.stat().st_mode&0o777,0o600)
            with contextlib.closing(database.open_db(source)) as db:
                self.assertEqual(len(source_tables(db)),47)
                self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(),[])
                self.assertEqual(db.execute('SELECT COUNT(*) FROM camera_metadata_history').fetchone()[0],report['metadata_rows'])
                stamp=(report['last_stamp']+1)*1000
                with patch('sunhill_nvr.workers.writes_permitted',return_value=True):
                    self.assertTrue(object_analytics.snapshot(db,11,'rtsp://192.0.2.11/main',stamp,scale.objects(stamp,11),'native:lab',received=stamp))
                with db:
                    db.execute('INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?,?,?)',(report['recordings']+1,'cam-11/probe.mp4','cam-11',scale.iso(report['last_stamp']+1),scale.iso(report['last_stamp']+1),None,1.,1024,stamp*1000000,1))
            result=scale.verify_retention(source,report,estimate_size=False)
            self.assertEqual(result['deleted_metadata_rows'],6600)
            self.assertEqual(result['remaining_metadata_rows'],report['metadata_rows']+1-6600)
            with self.assertRaises(FileExistsError):scale.create_source(source,1)

    def test_space_guard_on_shared_filesystem(self):
        with tempfile.TemporaryDirectory() as temp:
            from collections import namedtuple
            Usage=namedtuple('Usage','total used free')
            with patch.object(scale.shutil,'disk_usage',return_value=Usage(100,50,50)):
                with self.assertRaisesRegex(RuntimeError,'5x'):scale.check_space(temp,temp,11)
                scale.check_space(temp,temp,10)


@unittest.skipUnless(os.environ.get('SUNHILL_TEST_MARIADB_SCALE_DATABASE'),'requires isolated real InnoDB scale schema')
class RealScaleTests(unittest.TestCase):
    def test_real_scale_smoke_migration_and_retention(self):
        import mariadb
        name=os.environ['SUNHILL_TEST_MARIADB_SCALE_DATABASE'];self.assertTrue(name.startswith('sunhill_test_'))
        socket=os.environ.get('SUNHILL_TEST_MARIADB_SOCKET','/run/mysqld/mysqld.sock')
        app=os.environ['SUNHILL_TEST_MARIADB_SCALE_APP_USER'];password=os.environ['SUNHILL_TEST_MARIADB_SCALE_APP_PASSWORD'];self.assertNotEqual(app,'root')
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=root/'source.sqlite';fixture=scale.create_source(source,16*scale.MIB)
            with contextlib.closing(mariadb.connect(unix_socket=socket,user=os.environ.get('SUNHILL_TEST_MARIADB_USER','root'),password=os.environ.get('SUNHILL_TEST_MARIADB_PASSWORD',''),database=name,autocommit=False)) as raw:
                imported=prepare_lab(source,root/'snapshot',raw,expected_database=name)
            self.assertGreaterEqual(imported['rows'],fixture['metadata_rows'])
            secret=root/'password';secret.write_text(password);secret.chmod(0o600)
            result=scale.exercise(MariaDBTarget(socket,name,app,str(secret)),fixture)
            self.assertEqual(result['deleted_metadata_rows'],6600)
            self.assertEqual(result['remaining_metadata_rows'],fixture['metadata_rows']+1-6600)
            self.assertGreater(result['recording_id'],fixture['recordings'])
