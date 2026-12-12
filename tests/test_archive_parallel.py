"""Offline regression for index batching and worker isolation (not an SQL engine)."""
import contextlib
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from sunhill_nvr import archive, metadata_retention, retention


class Result(list):
    rowcount=1
    def fetchone(self):return self[0] if self else None
    def fetchall(self):return list(self)


class IndexDB:
    def __init__(self):
        self.owner=threading.get_ident();self.generation=0;self.highwater=100
        self.records={};self.identities={};self.calls=[];self.in_transaction=False
    def check(self):
        assert threading.get_ident()==self.owner
    def begin(self):self.check();self.in_transaction=True
    def lock(self,domain):self.check();assert domain=='archive' and self.in_transaction
    def commit(self):self.check();self.in_transaction=False
    def rollback(self):self.check();self.in_transaction=False
    def execute(self,query,params=()):
        self.check();self.calls.append(query);params=tuple(params)
        if query.startswith('SELECT generation'):return Result([(self.generation,)])
        if query.startswith('UPDATE archive_scan_state'):self.generation=params[0];return Result()
        if query.startswith('SELECT GREATEST'):return Result([(self.highwater,)])
        if query.startswith('UPDATE archive_recording_sequence'):self.highwater=params[0];return Result()
        if query.startswith('SELECT r.relative_path,r.file_size'):
            return Result([(p,self.records[p][6],self.records[p][7],self.records[p][5],*self.identities[p]) for p in params if p in self.records])
        if query.startswith('SELECT r.relative_path,r.id'):
            return Result([(p,*self.records[p][:8],*self.identities[p]) for p in params if p in self.records])
        if query.startswith('SELECT id,relative_path FROM recordings WHERE generation'):
            gen,last,limit=params;return Result([(row[0],p) for p,row in self.records.items() if row[-1]!=gen and row[0]>last][:limit])
        if query.startswith('INSERT INTO recordings'):
            rid,p,*values=params;self.records[p]=(rid,*values);return Result()
        if query.startswith('UPDATE recordings SET generation='):
            gen,*ids=params;count=0
            for p,row in list(self.records.items()):
                if row[0] in ids:self.records[p]=(*row[:-1],gen);count+=1
            result=Result();result.rowcount=count;return result
        raise AssertionError(query)
    def executemany(self,query,rows):
        self.check();self.calls.append(query)
        assert 'recording_identity' in query
        for path,*identity in rows:self.identities[path]=tuple(identity)


class IndexTests(unittest.TestCase):
    def test_parallel_probes_single_db_owner_and_unchanged_set_update(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);day=root/'cam'/'2026'/'12'/'11';day.mkdir(parents=True)
            for i in range(2):(day/f'12000{i}.mp4').write_bytes(b'video')
            db=IndexDB();barrier=threading.Barrier(2);threads=set();lock=threading.Lock()
            def inspect(path):
                with lock:threads.add(threading.get_ident())
                barrier.wait(2);return 60
            def refresh(callback):return archive.refresh(db,root,'UTC',inspect_duration=callback,is_open=lambda _:False,
                mount_check=lambda:True,min_age_seconds=0,probe_workers=2,camera='cam')
            report=refresh(inspect)
            self.assertEqual((report.accepted,report.failed,len(threads)),(2,0,2))
            self.assertNotIn(db.owner,threads)
            self.assertEqual(db.highwater,102)
            self.assertEqual(sum(q.startswith('UPDATE archive_recording_sequence') for q in db.calls),1)
            self.assertEqual(sum(q.startswith('INSERT INTO recording_identity') for q in db.calls),1)
            before={p:r[0] for p,r in db.records.items()};db.calls.clear()
            report=refresh(lambda _:self.fail('unchanged media should not be probed'))
            self.assertEqual((report.accepted,report.unchanged,report.failed),(2,2,0))
            self.assertEqual({p:r[0] for p,r in db.records.items()},before)
            self.assertEqual(sum(q.startswith('UPDATE recordings SET generation=') for q in db.calls),0)
            self.assertFalse(any(q.startswith('UPDATE archive_scan_state') for q in db.calls))
            self.assertFalse(any(q.startswith('SELECT GREATEST') for q in db.calls))
            self.assertFalse(any(q.startswith('INSERT INTO recording_identity') for q in db.calls))
    def test_complete_scan_still_advances_generation_and_marks_existing(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);day=root/'cam'/'2026'/'12'/'11';day.mkdir(parents=True)
            (day/'120000.mp4').write_bytes(b'video')
            db=IndexDB()
            def refresh(callback):return archive.refresh(db,root,'UTC',inspect_duration=callback,is_open=lambda _:False,
                mount_check=lambda:True,min_age_seconds=0)
            refresh(lambda _:60);db.calls.clear()
            result=refresh(lambda _:self.fail('unchanged media should not be probed'))
            self.assertEqual((result.accepted,result.unchanged),(1,1))
            self.assertEqual(db.generation,2)
            self.assertEqual(sum(q.startswith('UPDATE recordings SET generation=') for q in db.calls),1)

    def test_changed_during_probe_does_not_index(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);day=root/'cam'/'2026'/'12'/'11';day.mkdir(parents=True)
            file=day/'120000.mp4';file.write_bytes(b'video')
            db=IndexDB()
            def inspect(path):path.write_bytes(b'changed');return 60
            report=archive.refresh(db,root,'UTC',inspect_duration=inspect,is_open=lambda _:False,mount_check=lambda:True,
                                   min_age_seconds=0,camera='cam',probe_workers=2)
            self.assertEqual((report.accepted,report.failed),(0,1));self.assertFalse(db.records)


class MetadataLockTests(unittest.TestCase):
    def test_each_camera_gets_its_own_stability_lock(self):
        events=[];held=False
        @contextlib.contextmanager
        def lock():
            nonlocal held
            self.assertFalse(held);held=True;events.append('lock')
            try:yield
            finally:held=False;events.append('unlock')
        def reconcile(db,**kw):self.assertTrue(held);events.append(kw['camera']);return 1
        with patch.object(metadata_retention,'reconcile',side_effect=reconcile):
            count=metadata_retention.reconcile_by_camera(None,guard=lambda:True,lock=lock,removed=[('b',),('a',)])
        self.assertEqual(count,2);self.assertEqual(events,['lock','a','unlock','lock','b','unlock'])
    def test_busy_camera_does_not_delete_from_unlocked_plan(self):
        attempted=[]
        @contextlib.contextmanager
        def lock():
            attempted.append(1)
            if len(attempted)==1:raise retention.RetentionBusy()
            yield
        with patch.object(metadata_retention,'reconcile',return_value=1) as reconcile:
            count=metadata_retention.reconcile_by_camera(None,guard=lambda:True,lock=lock,removed=[('a',),('b',)])
        self.assertEqual(count,1);self.assertEqual(reconcile.call_args.kwargs['camera'],'b')

class IndexStopTests(unittest.TestCase):
    def test_db_pause_is_polled_but_shutdown_immediate(self):
        from sunhill_nvr.index_control import StopPoll
        clock=[0.0];state={'id':'job','state':'running'};calls=[];shutdown=[False]
        def read():calls.append(clock[0]);return state.copy()
        poll=StopPoll(read,'job',lambda:shutdown[0],monotonic=lambda:clock[0])
        for _ in range(1000):self.assertFalse(poll())
        self.assertEqual(len(calls),1)
        state['state']='paused';clock[0]=0.24;self.assertFalse(poll())
        clock[0]=0.25;self.assertTrue(poll());self.assertEqual(len(calls),2)
        state['state']='running';self.assertTrue(poll());self.assertEqual(len(calls),2)
        other=StopPoll(read,'job',lambda:shutdown[0],monotonic=lambda:clock[0]);self.assertFalse(other())
        shutdown[0]=True;self.assertTrue(other());self.assertEqual(len(calls),3)
