"""Regression of 3.0.9 recovery; no real media or MariaDB mutation."""
import contextlib
import copy
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sunhill_nvr import archive, archive_time, index_control, retention, rotation, rotation_metadata, workers
from sunhill_nvr.storage import identify_directory


class ArchiveDirectoryTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)/'archive';self.root.mkdir()
        self.day=self.root/'cam'/'2026'/'11'/'23';self.day.mkdir(parents=True)
    def test_remove_all_empty_parents_but_keep_camera(self):
        self.assertEqual(rotation.prune_empty_parents(self.root,self.day),3)
        self.assertTrue((self.root/'cam').is_dir());self.assertFalse(self.day.exists());self.assertTrue(self.root.is_dir())
    def test_nonempty_and_concurrent_creation(self):
        (self.day/'keep.txt').write_text('keep')
        self.assertEqual(rotation.prune_empty_parents(self.root,self.day),0)
        self.assertTrue((self.day/'keep.txt').exists())
        (self.day/'keep.txt').unlink()
        original=os.rmdir
        def create_then_remove(name,*,dir_fd):
            (self.day/'new.mp4').write_bytes(b'new')
            return original(name,dir_fd=dir_fd)
        with patch.object(rotation.os,'rmdir',side_effect=create_then_remove):
            self.assertEqual(rotation.prune_empty_parents(self.root,self.day),0)
        self.assertTrue((self.day/'new.mp4').exists())
    def test_refuse_symlink_outside_and_mount_change(self):
        outside=self.root.parent/'outside';outside.mkdir();(outside/'23').mkdir()
        self.day.rmdir();self.day.symlink_to(outside/'23',target_is_directory=True)
        self.assertEqual(rotation.prune_empty_parents(self.root,self.day),0)
        self.assertEqual(rotation.prune_empty_parents(self.root,outside/'23'),0)
        self.assertEqual(rotation.prune_empty_parents(self.root,self.day.parent,mount_guard=lambda:False),0)
        self.assertTrue((outside/'23').exists());self.assertTrue(self.day.is_symlink())
    def test_discovery_orders_day_across_cameras_and_skips_symlinks(self):
        for p in ('b/2026/11/23','a/2026/11/24','a/2026/11/23','cam/2026/10','cam/2025'):
            (self.root/p).mkdir(parents=True,exist_ok=True)
        (self.root/'fake').symlink_to(self.root/'a',target_is_directory=True)
        days,empty=rotation.archive_directories(self.root)
        self.assertEqual(days,[('a','2026-11-23'),('b','2026-11-23'),('cam','2026-11-23'),('a','2026-11-24')])
        self.assertEqual(empty,['cam/2025','cam/2026/10'])
    def test_rotation_removes_empty_directory_and_respects_preview(self):
        file=self.day/'000000.mp4';file.write_bytes(b'old');os.utime(file,(1,1))
        kwargs=dict(minimum=1,target=2,lock_file=self.root.parent/'lock',protected=lambda _:False,active=lambda _:False,free=lambda _:0 if file.exists() else 2)
        retention.run(self.root,identify_directory(self.root),**kwargs,preview=True)
        self.assertTrue(file.exists())
        retention.run(self.root,identify_directory(self.root),**kwargs,preview=False)
        self.assertFalse(self.day.exists());self.assertTrue((self.root/'cam').exists())
    def test_rotation_waits_for_old_unindexed_above_configured_minimum(self):
        old=self.day/'000000.mp4';new=self.day/'000100.mp4'
        for p in (old,new):p.write_bytes(b'old');os.utime(p,(1,1))
        kwargs=dict(minimum=15,target=20,lock_file=self.root.parent/'lock',protected=lambda _:False,active=lambda _:False,
            verified_index=lambda relative,info:relative.endswith('000100.mp4'),stop_at_unindexed_above=10,preview=False)
        report=retention.run(self.root,identify_directory(self.root),free=lambda _:12,**kwargs)
        self.assertTrue(report.deferred);self.assertTrue(new.exists());self.assertTrue(old.exists())
        report=retention.run(self.root,identify_directory(self.root),free=lambda _:5 if new.exists() else 20,**kwargs)
        self.assertTrue(report.reached_target);self.assertTrue(old.exists());self.assertFalse(new.exists())
    def test_streamed_physical_order_matches_complete_sort_across_offsets(self):
        paths=('a/2026/10/25/20261025T025900+0200.mp4','a/2026/10/25/20261025T020000+0100.mp4',
               'b/2026/10/24/20261024T235959-2300.mp4','b/2026/10/25/20261025T000000+2300.mp4',
               'a/2026/10/26/20261026T000000+2300.mp4','a/2026/10/27/120000.mp4',
               'a/2026/12/01/120000.mp4')
        for rel in paths:
            p=self.root/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'old');os.utime(p,(1,1))
        expected=[r.path for r in rotation.list_recordings(self.root)]
        self.assertEqual([r.path for r in rotation.physical_candidates(self.root)],expected)
        calls=[];original=rotation.iter_recordings
        def observe(*a,**kw):calls.extend(kw['dates']);return original(*a,**kw)
        with patch.object(rotation,'iter_recordings',side_effect=observe):
            source=rotation.physical_candidates(self.root);self.assertEqual(next(source).path,expected[0]);source.close()
        self.assertLess(len(calls),len({p.split('/')[1]+'/'+p.split('/')[2]+'/'+p.split('/')[3] for p in paths}))

    def test_old_noncanonical_mp4_marks_index_incomplete(self):
        bad=self.day/'not-indexable.mp4';bad.write_bytes(b'old');os.utime(bad,(1,1))
        invalid=[]
        self.assertEqual(list(rotation.iter_recordings(self.root,on_invalid=invalid.append)),[])
        self.assertEqual(invalid,[bad])


class GuardTests(unittest.TestCase):
    def test_only_acquisition_retries_body_never_replayed(self):
        attempts=[];clock=[0.0];bodies=[]
        @contextlib.contextmanager
        def guard(_):
            attempts.append(1)
            if len(attempts)<3:raise retention.RetentionBusy()
            yield
        def sleep(seconds):clock[0]+=seconds
        with patch.object(retention,'index_write_guard',side_effect=guard):
            with self.assertRaises(retention.RetentionBusy):
                with retention.wait_index_write_guard(Path('/unused'),monotonic=lambda:clock[0],sleep=sleep):
                    bodies.append(1);raise retention.RetentionBusy('body failure')
        self.assertEqual(len(attempts),3);self.assertEqual(bodies,[1])
    def test_wait_stops_on_cancel(self):
        with patch.object(retention,'index_write_guard') as guard:
            with self.assertRaises(retention.RetentionBusy):
                with retention.wait_index_write_guard(Path('/unused'),should_stop=lambda:True):pass
            guard.assert_not_called()
    def test_metadata_intents_preserved_while_coverage_incomplete(self):
        db=MagicMock()
        self.assertEqual(rotation_metadata.drain(db,Path('/unused'),None,guard=lambda:True,lock=contextlib.nullcontext,allow_metadata=False),0)
        db.execute.assert_not_called()
    def test_duration_warning_once_per_unchanged_file(self):
        relative='cam/2026/12/03/20261203T093353+0100.mp4'
        first='2026-12-03T08:33:53+00:00';mtime=int((archive_time.epoch(first)+2.256)*1e9)
        archive_time.warn_unresolved.cache_clear()
        with self.assertLogs('sunhill_nvr.archive_time',level='WARNING') as log:
            for _ in range(3):self.assertEqual(archive_time.index_duration(relative,first,None,mtime,7096.472),7096.472)
        self.assertEqual(len(log.output),1)


class JobTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name);self.cfg=SimpleNamespace(archive=self.root)
        self.db=MagicMock();self.state={'id':'job','state':'queued','camera':None,'start':None,'end':None}
        self.calls=[];self.finalized=[];self.fail=set();self.busy=set();self.shutdown=False
        for cam in ('a','b','c','d'):(self.root/cam/'2026'/'11'/'23').mkdir(parents=True)
        def read(_):return copy.deepcopy(self.state)
        def save(_,value):self.state=copy.deepcopy(value)
        def update(_,ident,**fields):
            if self.state.get('id')!=ident or self.state['state'] not in ('running','queued'):return False
            self.state.update(copy.deepcopy(fields));return True
        def index(cfg,db,**kw):
            slug=kw['camera'];self.calls.append(slug)
            if slug in self.busy:raise retention.RetentionBusy()
            if slug in self.fail:return archive.ScanReport(1,1,0,scanned=2)
            return archive.ScanReport(1,0,0,scanned=1)
        patches=[patch.object(index_control,'read',side_effect=read),patch.object(index_control,'save',side_effect=save),patch.object(index_control,'update',side_effect=update),patch.object(index_control.sql,'begin_write'),patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'mark_index_coverage'),patch.object(workers,'writes_permitted',return_value=True),patch.object(workers,'cleanup_archive_directory'),patch.object(workers,'finalize_full_index',side_effect=lambda *a,**kw:self.finalized.append(1) or 0),patch.object(workers,'index_once',side_effect=index)]
        for p in patches:p.start();self.addCleanup(p.stop)
    def run_job(self):return index_control.run(self.cfg,self.db,automatic=True,should_stop=lambda:self.shutdown)
    def test_busy_day_rotates_and_persists_checkpoint_across_runs(self):
        self.busy={'a'};first=self.run_job()
        self.assertTrue(first.interrupted);self.assertEqual(self.calls,['a','b','c','d']);self.assertEqual(self.state['units_done'],3)
        self.assertEqual(self.state['pending_units'],[['a','2026-11-23']]);self.assertEqual(self.state['state'],'running');self.assertFalse(self.finalized)
        self.busy.clear();second=self.run_job()
        self.assertFalse(second.interrupted);self.assertEqual(self.calls,['a','b','c','d','a']);self.assertEqual(self.state['state'],'done');self.assertEqual(self.state['accepted'],4);self.assertEqual(self.finalized,[1])
    def test_failed_scope_retries_only_failed_and_never_finalizes_partial(self):
        self.fail={'b'};self.run_job();self.assertEqual(self.state['state'],'error');self.assertEqual(self.state['units_done'],3);self.assertFalse(self.finalized)
        self.fail.clear();self.run_job();self.assertEqual(self.calls,['a','b','c','d','b']);self.assertEqual(self.state['state'],'done');self.assertEqual(self.state['accepted'],4);self.assertEqual(self.state['failed'],0)
    def test_pause_resume_same_scope_preserves_completed_units(self):
        self.busy={'a'};self.run_job();index_control.pause(self.db);self.assertEqual(self.state['state'],'paused')
        self.assertIsNone(self.run_job());index_control.request(self.db);self.assertEqual(self.state['state'],'queued')
        self.busy.clear();self.run_job();self.assertEqual(self.calls,['a','b','c','d','a']);self.assertEqual(self.state['state'],'done')
