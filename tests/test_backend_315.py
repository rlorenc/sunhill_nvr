"""Local verification of publication/queue ordering, not an InnoDB substitute."""
import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from sunhill_nvr import archive, backup_queue, pending_index, retention, workers, jobs, deferred_index


class Backend315Tests(unittest.TestCase):
    def test_publication_range_burned_only_after_commit(self):
        db=MagicMock();db.in_transaction=False
        db.execute.return_value.fetchone.side_effect=[(20,),(22,)]
        db.execute.return_value.rowcount=1
        self.assertEqual(list(archive.reserve_publication_ids(db,3)),[23,24,25])
        db.execute.assert_any_call('UPDATE archive_recording_sequence SET highwater=? WHERE id=1',(25,))
        db.lock_shared.assert_called_once_with('archive')
        db.reset_mock();db.execute.return_value.fetchone.side_effect=[(25,),(22,)]
        db.__exit__.side_effect=RuntimeError('unknown commit')
        with self.assertRaisesRegex(RuntimeError,'unknown commit'):archive.reserve_publication_ids(db,3)

    def test_camera_lock_order_is_stable_and_deduplicated(self):
        db=MagicMock();db.in_transaction=True
        archive.publication_camera_lock(db,['cam-b','cam-a','cam-b'])
        keys=[c.args[1][0] for c in db.execute.call_args_list]
        self.assertEqual(keys,sorted(set(keys)));self.assertEqual(len(keys),2)
        self.assertTrue(all(k.startswith('archive-publish-lock:') for k in keys))

    def test_publication_enqueues_exact_overlap_not_all_segments(self):
        db=MagicMock();db.in_transaction=False
        path='cam/2026/01/01/000000.mp4';first='2026-01-01T00:00:00+00:00';mid='2026-01-01T00:00:30+00:00';end='2026-01-01T00:01:00+00:00'
        row=(1,'cam',path,first,None,60,10,1,None,None,None,7)
        db.execute.return_value.fetchall.return_value=[('a'*32,mid,end,*row),('b'*32,end,'2026-01-01T00:02:00+00:00',*row),('c'*32,'invalid',end,*row)]
        self.assertEqual(backup_queue.publish_indexed(db,[path,path],now=100),1)
        self.assertEqual(db.executemany.call_args.args[1],[(backup_queue.key('a'*32,path,mid),path)])
        self.assertEqual(db.execute.call_args.args[1],(path,100))
        self.assertIn('NOT EXISTS',db.execute.call_args.args[0])

    def test_index_hint_ack_only_after_queue_commit_and_after_unlock(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t)/'archive';path=root/'cam/2026/01/01/000000.mp4';path.parent.mkdir(parents=True);path.write_bytes(b'video')
            cfg=SimpleNamespace(archive=root,archive_lock=root.parent/'archive.lock',timezone='UTC',database=root.parent/'state')
            info=path.stat();signature=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)
            marker=pending_index.remember(cfg,path,signature,{'format':{'duration':60},'streams':[{'codec_type':'video'}]})
            relative=str(path.relative_to(root));db=MagicMock()
            def publish(db,paths):
                self.assertEqual(paths,{relative});self.assertTrue(marker.exists())
                with retention.rotation_archive_lock(cfg.archive_lock):pass
                raise RuntimeError('database restart')
            with patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'writes_permitted',return_value=True),patch.object(pending_index,'indexed_many',return_value={relative}),patch.object(backup_queue,'publish_indexed',side_effect=publish):
                with self.assertRaisesRegex(RuntimeError,'database restart'):pending_index.replay_batch(cfg,db,[marker])
            self.assertTrue(marker.exists())
            with patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'writes_permitted',return_value=True),patch.object(pending_index,'indexed_many',return_value={relative}),patch.object(backup_queue,'publish_indexed',return_value=1):
                self.assertEqual(pending_index.replay_batch(cfg,db,[marker]),1)
            self.assertFalse(marker.exists());self.assertTrue(path.exists())

    def test_deferred_index_partitions_disjoint_cameras(self):
        paths=[Path(f'{camera}-{n}') for camera,n in [('cam-a',1),('cam-b',1),('cam-a',2),('cam-c',1),('cam-b',2)]]
        lookup={p:p.name.rsplit('-',1)[0]+'/2026/01/01/000000.mp4' for p in paths}
        with patch.object(pending_index,'read',side_effect=lambda p:(lookup[p],None,None,None)):
            partitions=deferred_index.camera_partitions(paths,2)
        self.assertEqual(len(partitions),2)
        self.assertCountEqual([p for group in partitions for p in group],paths)
        self.assertFalse({lookup[p].split('/')[0] for p in partitions[0]} & {lookup[p].split('/')[0] for p in partitions[1]})

    def test_heartbeat_does_not_acquire_global_domain(self):
        db=MagicMock();db.execute.return_value.rowcount=1
        job=jobs.Job(1,1,1,{},'owner')
        self.assertTrue(jobs.heartbeat(db,job,.5,now=100))
        db.lock.assert_not_called();self.assertIn('lease_until>?',db.execute.call_args.args[0]);self.assertIn('NOT EXISTS',db.execute.call_args.args[0])
