import sqlite3,unittest
from datetime import date,datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from sys import path
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import archive,archive_time

class ArchiveTimeTests(unittest.TestCase):
    def test_native_wall_bound_and_future(self):
        start='2026-11-30T08:00:00+00:00';a=archive_time.epoch(start)
        name='cam/2026/11/30/20261130T090000+0100.mp4'
        self.assertEqual(archive_time.coverage_duration(name,start,None,33960,int(a+120)*10**9,a+3600),120)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a+120)*10**9,a+3600),120)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a+119)*10**9,a+3600),120)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a+120)*10**9,a-1),0)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a+120)*10**9,a+60),60)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a-100)*10**9,a+3600),120)
    def test_legacy_and_dst_do_not_infer_file_write_clock(self):
        first='2026-10-25T00:30:00+00:00';second='2026-10-25T01:30:00+00:00';a=archive_time.epoch(first)
        self.assertEqual(archive_time.coverage_duration('cam/2026/10/25/023000.mp4',first,second,120,int(a+30)*10**9,a+7200),120)
        self.assertEqual(archive_time.coverage_duration('cam/2026/10/25/023000.mp4',first,None,120,int(a+30)*10**9,a+7200),120)
        self.assertEqual(archive_time.coverage_duration('x',first,second,120,1,a+30),30)
        self.assertEqual(archive_time.coverage_duration('x','2026-10-25T00:30:00',None,120,1,a+30),0)
    def test_audit_preserves_index_and_reports_local_times(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);archive.initialize(db)
        start='2026-11-30T08:00:00+00:00';a=archive_time.epoch(start)
        db.execute('INSERT INTO recordings(relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?)',('cam/2026/11/30/20261130T090000+0100.mp4','cam','2026-11-30T09:00:00',start,33960,1,int(a+120)*10**9,1));db.commit()
        result=list(archive_time.audit(db,date(2026,11,30),ZoneInfo('Europe/Warsaw'),a+3600,'cam'))
        self.assertEqual(len(result),1);self.assertEqual(result[0]['indexed_end_local'],'2026-11-30T18:26:00+01:00');self.assertEqual(result[0]['coverage_duration_s'],120);self.assertIn('duration_beyond_last_write',result[0]['issues'])
        self.assertEqual(db.execute('SELECT duration FROM recordings').fetchone()[0],33960)
