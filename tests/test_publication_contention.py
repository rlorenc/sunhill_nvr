"""Regression of 3.0.3 HA alarm storms during activity checks/rotation."""
import datetime as dt
import errno
import fcntl
import os
import tempfile
import unittest
from pathlib import Path
from sys import path
from unittest.mock import patch
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import activity_rpc,retention
from sunhill_nvr.supervisor import Supervisor
from sunhill_nvr.storage import identify_directory

class FakeProcess:
    def __init__(self):self.stopped=False
    def poll(self):return 0 if self.stopped else None
    def terminate(self):self.stopped=True

class Activity:
    def __init__(self):self.open=set();self.batches=[];self.single=[];self.unavailable=False;self.bad=set();self.final_unavailable=False
    def batch(self,paths):
        self.batches.append(tuple(paths))
        if self.unavailable:raise activity_rpc.ActivityUnavailable('helper timeout')
        if self.bad.intersection(paths):raise activity_rpc.ActivityPathUnavailable('path')
        return [p in self.open for p in paths]
    def __call__(self,p):
        self.single.append(p)
        if self.unavailable or self.final_unavailable:raise activity_rpc.ActivityUnavailable('helper timeout')
        if p in self.bad:raise activity_rpc.ActivityPathUnavailable('path')
        return p in self.open

class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.stage=self.root/'staging';self.archive=self.root/'archive'
        self.stage.mkdir();self.archive.mkdir();self.lock=self.root/'archive.lock'
        self.clock=0;self.wall=dt.datetime(2026,12,11,15,tzinfo=dt.timezone.utc).timestamp()
        self.cams={f'cam-{i:02}' for i in range(11)};self.activity=Activity();self.probes=[];self.published=[]
        self.worker=Supervisor(self.stage,self.archive,active=self.activity,archive_lock=self.lock,spawn=lambda _:FakeProcess(),
                               inspect=self.inspect,monotonic=lambda:self.clock)
        self.tick(0)
        self.processes={slug:state.process for slug,state in self.worker.running.items()}
        self.files=[]
        for slug in sorted(self.cams):
            p=self.stage/slug/self.worker.running[slug].session/'2026/12/11/20261211T160000+0100.mp4'
            p.write_bytes(b'closed segment fixture');self.files.append(p)
    def inspect(self,p):self.probes.append(p);return {'streams':[{'codec_type':'video'}]}
    def tick(self,t):
        self.clock=t
        with patch('sunhill_nvr.supervisor.PUBLICATION_LOCK_WAIT_SECONDS',0):
            self.worker.tick(self.cams,self.wall+t,segment_seconds=900,on_published=lambda p,s,i:self.published.append(p))
    def same_recorders(self):
        self.assertEqual(self.processes,{s:v.process for s,v in self.worker.running.items()})
        self.assertFalse(any(p.stopped for p in self.processes.values()))
    def test_11_active_segments_one_batch_and_fresh_checks_when_closed(self):
        self.activity.open=set(self.files);self.tick(5)
        self.assertEqual(len(self.activity.batches),1);self.assertEqual(len(self.activity.batches[0]),11)
        self.assertEqual(self.activity.single,[]);self.assertEqual(self.probes,[]);self.assertEqual(self.published,[])
        self.activity.open.clear();self.tick(900)
        self.assertEqual(len(self.activity.batches),2);self.assertEqual(set(self.activity.single),set(self.files))
        self.assertEqual(len(self.published),11);self.assertFalse(any(p.exists() for p in self.files))
        self.assertTrue(all(p.read_bytes()==b'closed segment fixture' for p in self.published));self.same_recorders()
    def test_brief_rotation_lock_no_alarm_sustained_lock_alarm_then_clear(self):
        with retention.exclusive_worker_lock(self.lock):
            self.tick(900);self.assertEqual(self.worker.blocked_cameras,set())
            self.tick(929);self.assertEqual(self.worker.blocked_cameras,set())
            self.tick(930);self.assertEqual(self.worker.blocked_cameras,self.cams)
            self.tick(1201);self.assertEqual(self.worker.blocked_cameras,self.cams)
            self.assertTrue(all(p.exists() for p in self.files));self.same_recorders()
        self.tick(1202);self.assertEqual(self.worker.blocked_cameras,set());self.assertEqual(len(self.published),11);self.same_recorders()
    def test_recovered_brief_contention_never_alarms(self):
        with retention.exclusive_worker_lock(self.lock):
            self.tick(900);self.assertEqual(self.worker.blocked_cameras,set())
        self.tick(905);self.assertEqual(self.worker.blocked_cameras,set());self.assertEqual(len(self.published),11)
        self.same_recorders()
    def test_helper_outage_fail_closed_no_restart_and_one_failed_batch_per_tick(self):
        self.activity.unavailable=True
        self.tick(900);self.assertFalse(self.worker.blocked_cameras)
        self.tick(930);self.assertEqual(self.worker.blocked_cameras,self.cams)
        self.assertEqual(len(self.activity.batches),2);self.assertEqual(self.activity.single,[])
        self.assertEqual(self.probes,[]);self.assertTrue(all(p.exists() for p in self.files));self.same_recorders()
        self.activity.unavailable=False;self.tick(935);self.assertEqual(len(self.published),11)
        self.assertFalse(self.worker.blocked_cameras);self.same_recorders()
    def test_growing_live_segments_during_helper_outage_are_not_publication_errors(self):
        self.activity.unavailable=True
        for t in (900,915,930,945,960):
            for p in self.files:
                with p.open('ab') as stream:stream.write(b'new data')
            self.tick(t);self.assertFalse(self.worker.blocked_cameras)
        self.tick(990);self.assertEqual(self.worker.blocked_cameras,self.cams)
        self.same_recorders()
    def test_fresh_check_active_file_is_never_published(self):
        self.activity.batch=lambda paths:[False]*len(paths)
        self.activity.open=set(self.files)
        self.tick(900);self.assertEqual(len(self.activity.single),11)
        self.assertEqual(self.published,[]);self.assertTrue(all(p.exists() for p in self.files))
        self.same_recorders()
    def test_failed_fresh_check_never_publishes_any_file(self):
        self.activity.final_unavailable=True;self.tick(900)
        self.assertEqual(len(self.activity.single),1);self.assertEqual(len(self.published),0)
        self.assertTrue(all(p.exists() for p in self.files));self.same_recorders()
        self.activity.final_unavailable=False;self.tick(905);self.assertEqual(len(self.published),11)
    def test_path_specific_batch_rejection_does_not_block_other_cameras(self):
        bad=self.files[0];self.activity.bad.add(bad);self.tick(900)
        self.assertEqual(len(self.published),10);self.assertEqual(len(self.activity.single),10);self.assertTrue(bad.exists());self.same_recorders()
        self.tick(930);self.assertEqual(self.worker.blocked_cameras,{bad.relative_to(self.stage).parts[0]})
        self.activity.bad.clear();self.tick(935);self.assertEqual(len(self.published),11);self.assertFalse(self.worker.blocked_cameras)
    def test_disk_error_immediate_alert_and_no_segment_loss(self):
        with patch('sunhill_nvr.supervisor.publish_closed_segment',side_effect=OSError(errno.ENOSPC,'disk full')):
            with self.assertLogs(level='ERROR') as logs:self.tick(900)
        self.assertEqual(self.worker.blocked_cameras,self.cams);self.assertIn('disk full',' '.join(logs.output))
        self.assertTrue(all(p.exists() for p in self.files));self.same_recorders()
        self.tick(916);self.assertEqual(len(self.published),11);self.assertFalse(self.worker.blocked_cameras)
    def test_lock_file_permission_error_is_not_grace_period(self):
        real_open=os.open
        def open_file(p,*args,**kwargs):
            if p==self.lock:raise PermissionError(errno.EACCES,'denied')
            return real_open(p,*args,**kwargs)
        with patch('sunhill_nvr.supervisor.os.open',side_effect=open_file):self.tick(900)
        self.assertEqual(self.worker.blocked_cameras,self.cams);self.assertTrue(all(p.exists() for p in self.files));self.same_recorders()
    def test_gate_yields_to_waiting_publication(self):
        # Real locks, held by different file descriptions. No DB or time spoofing.
        gate=retention.publication_gate(self.lock);fd=os.open(gate,os.O_CREAT|os.O_RDWR,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_SH)
            with self.assertRaises(retention.RetentionBusy):
                with retention.rotation_archive_lock(self.lock):pass
            with retention.shared_archive_lock(self.lock):pass
        finally:os.close(fd)
        with retention.rotation_archive_lock(self.lock):pass

class RotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/'archive';self.root.mkdir();self.lock=self.root.parent/'archive.lock'
        self.file=self.root/'cam/2026/12/10/120000.mp4';self.file.parent.mkdir(parents=True);self.file.write_bytes(b'video');os.utime(self.file,(1,1))
        self.identity=identify_directory(self.root)
    def run_rotation(self,**kw):
        args=dict(minimum=10,target=11,lock_file=self.lock,protected=lambda _:False,active=lambda _:False,
                  preview=False,free=lambda _:8 if self.file.exists() else 11)
        args.update(kw);return retention.run(self.root,self.identity,**args)
    def test_unindexed_file_never_takes_archive_lock_or_calls_helper(self):
        def unindexed(*args):
            with retention.shared_archive_lock(self.lock):pass
            return False
        result=self.run_rotation(verified_index=unindexed,active=lambda _:self.fail('unindexed file must not call helper'))
        self.assertFalse(result.reached_target);self.assertTrue(self.file.exists())
    def test_final_index_and_protection_checks_still_mandatory(self):
        checks=[]
        def indexed(*args):checks.append(True);return len(checks)==1
        self.run_rotation(verified_index=indexed);self.assertEqual(len(checks),2);self.assertTrue(self.file.exists())
        checks.clear()
        def protected(_):checks.append(True);return len(checks)>1
        self.run_rotation(protected=protected);self.assertTrue(self.file.exists())
    def test_failed_helper_does_not_delete(self):
        def unavailable(_):raise activity_rpc.ActivityUnavailable('timeout')
        with self.assertRaises(activity_rpc.ActivityUnavailable):self.run_rotation(active=unavailable)
        self.assertTrue(self.file.exists())
        with retention.shared_archive_lock(self.lock):pass
    def test_priority_gate_defers_rotation_then_reclaims_space(self):
        gate=retention.publication_gate(self.lock);fd=os.open(gate,os.O_CREAT|os.O_RDWR,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_SH)
            result=self.run_rotation(active=lambda _:self.fail('must yield to publication'))
            self.assertFalse(result.reached_target);self.assertTrue(self.file.exists())
        finally:os.close(fd)
        self.assertTrue(self.run_rotation().reached_target);self.assertFalse(self.file.exists())

class EmptyCleanupTests(unittest.TestCase):
    def test_activity_before_write_transaction_and_protection_rechecked(self):
        import time
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from sunhill_nvr import workers
        with tempfile.TemporaryDirectory() as t:
            root=Path(t)/'archive';root.mkdir();file=root/'cam/2026/12/10/120000.mp4'
            file.parent.mkdir(parents=True);file.touch();os.utime(file,(1,1))
            cfg=SimpleNamespace(archive=root,archive_lock=root.parent/'archive.lock')
            db=MagicMock();observed=file.stat();now=time.time()+90000
            with patch('sunhill_nvr.workers.rotation_permitted',return_value=True),patch('sunhill_nvr.workers.protection.is_protected',side_effect=[False,True]) as protected,patch('sunhill_nvr.export_reservations.protected',return_value=False),patch('sunhill_nvr.workers.sql.begin_write') as begin:
                def active(_):
                    begin.assert_not_called()
                    # The inode stays pinned while the slow activity RPC runs.
                    with retention.shared_archive_lock(cfg.archive_lock):pass
                    return False
                self.assertFalse(workers.remove_empty_recording(cfg,db,file,observed,guard=lambda:True,active=active,now=now))
                self.assertEqual(protected.call_count,2);begin.assert_called_once();self.assertTrue(file.exists());db.execute.assert_not_called()

class RPCFailureTests(unittest.TestCase):
    def test_missing_socket_is_typed_failure_not_closed(self):
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaises(activity_rpc.ActivityUnavailable):activity_rpc.query(Path(t)/'missing.sock','staging',['file'])

if __name__=='__main__':unittest.main()
