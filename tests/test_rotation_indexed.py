"""Offline behavior tests using explicit fake query results, not a DB engine."""
import contextlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from sunhill_nvr import retention, rotation_candidates as candidates, rotation_metadata as journal, metadata_retention as metadata
from sunhill_nvr.storage import identify_directory


class Result(list):
    rowcount=1
    def fetchone(self):return self[0] if self else None
    def fetchall(self):return list(self)


class CandidateDB:
    def __init__(self, rows):self.rows=rows;self.calls=[]
    def execute(self, query, params=()):
        self.calls.append((query,params))
        if query.startswith('SELECT DISTINCT'):return Result([(x,) for x in sorted({r[0] for r in self.rows})])
        camera=params[0];second=query.startswith('SELECT utc_second,')
        rows=sorted((r[3] if second else r[2],i,r[1]) for i,r in enumerate(self.rows,1) if r[0]==camera and r[2] is not None and (r[3] is not None)==second)
        if len(params)>2:rows=[r for r in rows if r[:2]>(params[1],params[3])]
        return Result(rows[:params[-1]])


class CandidateTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/'archive';self.root.mkdir()
        self.marker=identify_directory(self.root);self.lock=self.root.parent/'lock'
    def make(self,relative):
        p=self.root/relative;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'old');os.utime(p,(1,1));return p
    def test_index_paging_and_exact_utc_order_no_full_scan(self):
        rows=[]
        for camera,name,first,second in [('a','023000.mp4','2026-10-25T00:30:00+00:00','2026-10-25T01:30:00+00:00'),('b','20261025T024500+0200.mp4','2026-10-25T00:45:00+00:00',None),('b','20261025T030000+0100.mp4','2026-10-25T02:00:00+00:00',None),('b','20261025T024500+0200-1.mp4','2026-10-25T00:45:00+00:00',None)]:
            p=f'{camera}/2026/10/25/{name}';self.make(p);rows.append((camera,p,first,second))
        db=CandidateDB(rows)
        with patch.object(candidates,'PAGE',1),patch.object(candidates,'list_recordings',side_effect=AssertionError('unexpected full scan')):
            stream=candidates.candidates(db,self.root,'Europe/Warsaw',now=2_000_000_000)
            actual=[str(next(stream).path.relative_to(self.root)) for _ in range(4)]
        self.assertEqual(actual,[rows[3][1],rows[1][1],rows[0][1],rows[2][1]])
    def test_rotation_stops_after_byte_goal_and_does_not_scan_archive(self):
        rows=[]
        for i in range(3):
            p=f'a/2026/01/01/00000{i}.mp4';self.make(p);rows.append(('a',p,f'2026-01-01T00:00:0{i}+00:00',None))
        db=CandidateDB(rows)
        with patch.object(candidates,'list_recordings',side_effect=AssertionError('unexpected scan')):
            result=retention.run(self.root,self.marker,minimum=5,target=10,lock_file=self.lock,protected=lambda _:False,active=lambda _:False,preview=False,free=lambda _:0 if (self.root/rows[0][1]).exists() else 10,timezone_name='UTC',candidates=lambda:candidates.candidates(db,self.root,'UTC'))
        self.assertEqual(result.selected,(rows[0][1],));self.assertTrue(result.reached_target)
    def test_invalid_index_time_falls_back_to_real_order(self):
        p='a/2026/01/01/000000.mp4';self.make(p)
        db=CandidateDB([('a',p,'2026-01-02T00:00:00+00:00',None)])
        self.assertEqual(str(next(candidates.candidates(db,self.root,'UTC')).path.relative_to(self.root)),p)
    def test_temporary_archive_contention_is_distinguished_from_exhaustion(self):
        p='a/2026/01/01/000000.mp4';self.make(p)
        with retention.shared_archive_lock(self.lock):
            result=retention.run(self.root,self.marker,minimum=5,target=10,lock_file=self.lock,protected=lambda _:False,active=lambda _:False,preview=False,free=lambda _:0,timezone_name='UTC')
        self.assertTrue(result.deferred);self.assertFalse(result.reached_target);self.assertTrue((self.root/p).exists())

    def test_preview_ignores_index_candidate_provider(self):
        p='a/2026/01/01/000000.mp4';self.make(p)
        result=retention.run(self.root,self.marker,minimum=5,target=10,lock_file=self.lock,protected=lambda _:False,active=lambda _:False,preview=True,free=lambda _:0,timezone_name='UTC',candidates=lambda:(_ for _ in ()).throw(AssertionError('preview must scan filesystem')))
        self.assertEqual(result.selected,(p,));self.assertTrue((self.root/p).exists())


class JournalDB:
    def __init__(self,relative,row):self.records={relative:row};self.settings={};self.in_transaction=False
    def __enter__(self):self.in_transaction=True;return self
    def __exit__(self,*args):self.in_transaction=False
    def execute(self,q,params=()):
        if q.startswith('SELECT id,camera,'):return Result([self.records[params[0]]] if params[0] in self.records else [])
        if q.startswith('INSERT INTO `system_settings`'):self.settings[params[0]]=params[1];return Result()
        if q.startswith('SELECT `key`,value'):return Result([(k,v) for k,v in sorted(self.settings.items()) if params[0]<k<=params[1]][:params[2]])
        if q.startswith('DELETE FROM system_settings'):
            if self.settings.get(params[0])==params[1]:del self.settings[params[0]]
            return Result()
        if q.startswith('DELETE FROM recordings'):
            if self.records.get(params[1],(None,))[0]==params[0]:del self.records[params[1]]
            return Result()
        raise AssertionError(q)


class JournalTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        self.relative='cam/2026/01/01/000000.mp4';self.path=self.root/self.relative;self.path.parent.mkdir(parents=True);self.path.write_bytes(b'old')
        self.marker=identify_directory(self.root);self.row=(1,'cam','2026-01-01T00:00:00+00:00',None,900);self.db=JournalDB(self.relative,self.row)
        self.now=datetime(2026,1,2,tzinfo=timezone.utc).timestamp()
    def remember(self):journal.remember(self.db,self.root,self.marker,self.relative)
    def drain(self,**kwargs):return journal.drain(self.db,self.root,self.marker,guard=lambda:True,lock=contextlib.nullcontext,now=self.now,**kwargs)
    def test_crash_after_unlink_recovers_index_and_metadata(self):
        self.remember();self.path.unlink()
        with patch.object(metadata,'reconcile',return_value=3) as reconcile:
            self.assertEqual(self.drain(),1)
        self.assertFalse(self.db.records);self.assertFalse(self.db.settings)
        self.assertEqual(reconcile.call_args.kwargs['removed'],[self.row[1:]])
    def test_crash_before_unlink_preserves_file_and_index(self):
        self.remember()
        with patch.object(metadata,'reconcile',side_effect=AssertionError('file still present')):
            self.assertEqual(self.drain(),1)
        self.assertTrue(self.path.exists());self.assertEqual(self.db.records[self.relative],self.row);self.assertFalse(self.db.settings)
    def test_temporary_lock_and_budget_keep_durable_intent(self):
        self.remember();self.path.unlink()
        with patch.object(metadata,'reconcile',side_effect=metadata.ReconcileDeferred()):self.assertEqual(self.drain(),0)
        self.assertEqual(len(self.db.settings),1);self.assertFalse(self.db.records)
        with patch.object(metadata,'reconcile',return_value=0):self.assertEqual(self.drain(),1)
        self.assertFalse(self.db.settings)
    def test_new_index_at_same_path_not_deleted(self):
        self.remember();self.path.unlink();self.db.records[self.relative]=(2,*self.row[1:])
        with patch.object(metadata,'reconcile',side_effect=AssertionError('replacement must survive')):self.assertEqual(self.drain(),1)
        self.assertEqual(self.db.records[self.relative][0],2)
    def test_different_storage_is_not_authorized(self):
        self.remember();self.path.unlink();key=next(iter(self.db.settings));value=json.loads(self.db.settings[key]);value[0][2]+=1;self.db.settings[key]=json.dumps(value)
        with patch.object(metadata,'reconcile',side_effect=AssertionError('different archive')):self.assertEqual(self.drain(),0)
        self.assertTrue(self.db.records);self.assertTrue(self.db.settings)


class CoverageTests(unittest.TestCase):
    def test_two_index_ranges_preserve_dst_overlap(self):
        class DB:
            def __init__(self):self.calls=[]
            def execute(self,q,p):
                self.calls.append((q,p))
                return Result([] if 'IS NULL' in q or 'utc_first>=' in q else [('2026-10-25T00:30:00+00:00','2026-10-25T01:30:00+00:00',900)])
        db=DB();start=int(datetime.fromisoformat('2026-10-25T01:35:00+00:00').timestamp()*1000);end=start+600_000
        spans=metadata.coverage_for_scope(db,'cam',start,end)
        self.assertEqual(list(metadata.gaps(spans,start,end)),[])
        self.assertEqual(len(db.calls),3);self.assertEqual(db.calls[1][1],('cam','2026-10-24T01:35:00+00:00','2026-10-25T01:45:00+00:00'))


class AuditInventoryTests(unittest.TestCase):
    def test_all_native_tables_classified_exactly_once(self):
        from sunhill_nvr import native_schema
        root=Path(__file__).resolve().parents[1]
        text=(root/'docs/audyt-mariadb-3.0.8.md').read_text()
        rows=[r.split('|')[2].strip() for r in text.splitlines() if r.startswith('| ') and not r.startswith('| Grupa')]
        names=[name.strip() for row in rows for name in row.split(',')]
        self.assertEqual(len(names),48)
        self.assertEqual(set(names),{name for name,_ in native_schema.statements()})
