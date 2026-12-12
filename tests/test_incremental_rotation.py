import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sunhill_nvr import retention, metadata_retention, workers, rotation_metadata
from sunhill_nvr.storage import identify_directory


class RotationPolicyTests(unittest.TestCase):
    def test_threshold_scales_with_both_panel_values(self):
        gb=1_000_000_000
        for minimum,buffer,step in [(10,5,0.5),(100,50,5),(1000,500,50),(10,100,1),(100,10,1),(0,100,10)]:
            with self.subTest(minimum=minimum,buffer=buffer):
                self.assertEqual(retention.rotation_step(minimum*gb,buffer*gb),int(step*gb))
                self.assertEqual(retention.rotation_trigger(minimum*gb,buffer*gb),int((minimum+buffer-step)*gb))
        self.assertEqual(retention.rotation_trigger(10,0),10)
        self.assertEqual(retention.rotation_trigger(10,1),10)

    def test_goal_adapts_to_actual_deficit(self):
        self.assertEqual(retention.cycle_target(148,100,50,10),150)
        self.assertEqual(retention.cycle_target(130,100,50,10),135)
        self.assertEqual(retention.cycle_target(80,100,50,10),100)
        self.assertEqual(retention.cycle_target(9,100,50,10),150)
        self.assertEqual(retention.cycle_target(80,100,0,10),100)
        self.assertEqual(retention.cycle_target(70,0,100,1),80)
        self.assertEqual(retention.cycle_target(89,0,100,1),100)

    def test_rotation_worker_propagates_metadata_batch_and_does_not_alarm_on_limit(self):
        cfg=SimpleNamespace(archive=Path('/unused'),archive_lock=Path('/unused.lock'),timezone='Europe/Warsaw')
        db=MagicMock();db.execute.return_value.fetchone.return_value=('cam','2026-01-01T00:00:00+00:00',None,900)
        def run(*a,**kw):
            self.assertEqual(kw['minimum'],59)
            self.assertEqual(kw['target'],60)
            self.assertEqual(kw['cycle_goal'](55),56)
            self.assertEqual(kw['cycle_goal'](58),60)
            kw['on_remove']('cam/2026/01/01/000000.mp4')
            return retention.RetentionResult(54,56,('cam/2026/01/01/000000.mp4',),False,False,limited=True)
        with patch.object(workers,'rotation_permitted',return_value=True), patch.object(workers,'storage_guard',return_value=lambda:True), patch.object(workers,'identify'), patch.object(workers,'storage_limits',return_value=(50,10)), patch.object(workers,'detector'), patch.object(retention,'run',side_effect=run), patch.object(rotation_metadata,'drain') as reconcile, patch.object(workers.rotation_service,'record') as record:
            workers.retention_once(cfg,db,preview=False)
        self.assertEqual(reconcile.call_args.args[0],db)
        self.assertEqual(metadata_retention.ROTATION_DELETE_BATCH,100)
        self.assertEqual(record.call_args.args[1],'rotation_ok')

    def test_contention_above_minimum_does_not_send_false_rotation_alarm(self):
        cfg=SimpleNamespace(archive=Path('/unused'),archive_lock=Path('/unused.lock'),timezone='Europe/Warsaw')
        db=MagicMock()
        for free in (55,5):
            result=retention.RetentionResult(free,free,(),False,False,deferred=True)
            with patch.object(workers,'rotation_permitted',return_value=True), patch.object(workers,'storage_guard',return_value=lambda:True), patch.object(workers,'identify'), patch.object(workers,'storage_limits',return_value=(50,10)), patch.object(workers,'detector'), patch.object(retention,'run',return_value=result), patch.object(rotation_metadata,'drain'), patch.object(workers.rotation_service,'record') as record:
                workers.retention_once(cfg,db,preview=False)
            if free>=50:record.assert_not_called()
            else:self.assertEqual(record.call_args.args[1],'rotation_blocked')

    def test_worker_reloads_panel_configuration_each_cycle(self):
        cfg=SimpleNamespace(archive=Path('/unused'),archive_lock=Path('/unused.lock'),timezone='Europe/Warsaw',minimum_free=10,free_buffer=5)
        db=MagicMock();settings={'minimum_free':'100','free_buffer':'50'}
        def execute(query,*args):
            if 'FROM system_settings' in query and 'minimum_free' in query:return list(settings.items())
            return MagicMock()
        db.execute.side_effect=execute
        calls=[]
        def run(*a,**kw):
            calls.append((kw['minimum'],kw['target'],kw['cycle_goal'](100)))
            return retention.RetentionResult(kw['target'],kw['target'],(),False,True)
        with patch.object(workers,'rotation_permitted',return_value=True), patch.object(workers,'storage_guard',return_value=lambda:True), patch.object(workers,'identify'), patch.object(workers,'detector'), patch.object(retention,'run',side_effect=run), patch.object(rotation_metadata,'drain'), patch.object(workers.rotation_service,'record'):
            workers.retention_once(cfg,db,preview=False)
            settings.update(minimum_free='200',free_buffer='100')
            workers.retention_once(cfg,db,preview=False)
        self.assertEqual(calls,[(145,150,105),(290,300,300)])


class RotationBatchTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)/'archive';self.root.mkdir()
        self.identity=identify_directory(self.root);self.lock=self.root.parent/'lock'
        self.paths=[]
        for i in range(40):
            p=self.root/f'cam/2026/01/01/00{i:02d}00.mp4';p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'old');os.utime(p,(1,1));self.paths.append(p)

    def rotate(self,*,preview=False,base=50,emergency=1,minimum=50,buffer=100,unit=1,protected=lambda _:False):
        return retention.run(self.root,self.identity,minimum=retention.rotation_trigger(minimum,buffer),target=minimum+buffer,lock_file=self.lock,
            protected=protected,active=lambda _:False,preview=preview,
            free=lambda _:base+unit*sum(not p.exists() for p in self.paths),
            cycle_goal=lambda free:retention.cycle_target(free,minimum,buffer,emergency))

    def test_repeated_small_batches_keep_order_and_protection(self):
        keep=lambda p:p.endswith('/000000.mp4')
        first=self.rotate(protected=keep)
        self.assertEqual(len(first.selected),5);self.assertTrue(first.limited);self.assertFalse(first.reached_target)
        self.assertTrue(self.paths[0].exists());self.assertTrue(all(not p.exists() for p in self.paths[1:6]))
        second=self.rotate(protected=keep)
        self.assertEqual(len(second.selected),5);self.assertTrue(all(not p.exists() for p in self.paths[6:11]))

    def test_larger_segments_need_fewer_deletions(self):
        result=self.rotate(unit=10)
        self.assertEqual(len(result.selected),1);self.assertEqual(result.after,60);self.assertTrue(result.limited)

    def test_larger_reserve_allows_more_than_previous_fixed_limit(self):
        result=self.rotate(base=400,minimum=400,buffer=1000)
        self.assertEqual(len(result.selected),40);self.assertTrue(result.limited)

    def test_preview_remains_full_and_non_destructive(self):
        result=self.rotate(preview=True,minimum=50,buffer=100_000_000)
        self.assertEqual(len(result.selected),40);self.assertFalse(result.limited);self.assertTrue(all(p.exists() for p in self.paths))

    def test_emergency_uses_full_target(self):
        result=self.rotate(base=0,emergency=10,minimum=20,buffer=20)
        self.assertEqual(len(result.selected),40);self.assertFalse(result.limited);self.assertTrue(result.reached_target)

    def test_catchup_restores_minimum_before_incremental_rotation(self):
        result=self.rotate(base=15,minimum=50,buffer=100)
        self.assertEqual(len(result.selected),35);self.assertTrue(result.limited);self.assertEqual(result.after,50)

    def test_zero_buffer_recovers_to_minimum(self):
        result=self.rotate(base=45,minimum=50,buffer=0)
        self.assertEqual(len(result.selected),5);self.assertTrue(result.reached_target);self.assertFalse(result.limited)

    def test_idle_space_check_never_scans_archive(self):
        with patch.object(retention,'list_recordings',side_effect=AssertionError('unexpected scan')):
            self.assertTrue(self.rotate(base=145,minimum=50,buffer=100).reached_target)

    def test_target_reached_not_marked_limited(self):
        result=self.rotate(base=143,minimum=50,buffer=100)
        self.assertEqual(len(result.selected),7);self.assertTrue(result.reached_target);self.assertFalse(result.limited)

    def test_concurrent_writes_raise_goal_to_emergency_target(self):
        # Space is lost after the first unlink; the same cycle must not stop at
        # the previous small goal even when the recorder reserve recovers.
        values=iter([90,5]+list(range(15,156,10)))
        result=retention.run(self.root,self.identity,minimum=145,target=150,lock_file=self.lock,
            protected=lambda _:False,active=lambda _:False,preview=False,free=lambda _:next(values,155),
            cycle_goal=lambda free:retention.cycle_target(free,50,100,10))
        self.assertTrue(result.reached_target);self.assertFalse(result.limited)
