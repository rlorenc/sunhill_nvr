"""Local scheduling and resource safety; real SQL is covered separately."""
import contextlib
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from sunhill_nvr import archive,auxiliary_budget,backup,database,export_reservations,index_control,priority_index,rotation_preparation,rotation,workers
from sunhill_nvr.rotation_metadata import storage_token


class Backend316Tests(unittest.TestCase):
    def test_dynamic_index_budget_and_distinct_cameras(self):
        p=auxiliary_budget.Pressure
        for pressure,expected in [(p(8,.1,.5,1),3),(p(4,.2,.3,2),2),(p(8,.8,.5,1),1),(p(8,.1,.5,None),1),(p(8,.1,.1,1),1)]:
            self.assertEqual(auxiliary_budget.historical_workers(pressure),expected)
        pending=[['a','2026-01-01'],['a','2026-01-02'],['b','2026-01-01'],['c','2026-01-01']]
        self.assertEqual(index_control.select_units(pending,2),[pending[0],pending[2]])
        self.assertEqual(index_control.select_units(pending,3,[tuple(pending[0])]),pending[1:])

    def test_parallel_historical_connections_owned_by_threads(self):
        barrier=threading.Barrier(2);connections=[];units=[['a','2026-01-01'],['b','2026-01-01']]
        with tempfile.TemporaryDirectory() as tmp:
            cfg=SimpleNamespace(archive=Path(tmp));marker=storage_token(cfg.archive,workers.identify(cfg.archive))
            def open_db(_):
                db=Mock();db.owner=threading.get_ident();connections.append(db);return db
            def scan(cfg,db,**kw):
                self.assertEqual(db.owner,threading.get_ident());self.assertEqual(kw['probe_workers'],1)
                self.assertFalse(kw['should_stop']());barrier.wait(3)
                kw['progress'](archive.ScanReport(1,0,0,scanned=1));return archive.ScanReport(1,0,0,scanned=1)
            with patch.object(database,'target',return_value='target'),patch.object(database,'open_db',side_effect=open_db),patch.object(index_control,'read',return_value={'id':'job','state':'running'}),patch.object(workers,'writes_permitted',return_value=True),patch.object(workers,'index_once',side_effect=scan):
                results=list(index_control.parallel_units(cfg,units,'job',marker,stop=lambda:False,progress=lambda *_:None))
        self.assertCountEqual([tuple(u) for u,_,_ in results],map(tuple,units))
        self.assertTrue(all(r.accepted==1 and e is None for _,r,e in results))
        self.assertEqual(len({db.owner for db in connections}),2);self.assertTrue(all(db.close.called for db in connections))

    def test_backup_incident_waves_respect_total_slots_and_join_on_error(self):
        self.assertEqual(backup.incident_allocations(['a','b'],3),[('a',2),('b',1)])
        self.assertEqual(backup.incident_allocations(['a','b'],1),[('a',1)])
        db=Mock();db.execute.return_value.fetchone.side_effect=[('a','i'),('b','j')]
        self.assertEqual(backup.ready_incidents(db,1),['a','b'])
        self.assertIn('NOT (incident_id <=> ?)',db.execute.call_args.args[0])
        barrier=threading.Barrier(2);finished=threading.Event();connections=[]
        def open_db(_):
            db=Mock();db.owner=threading.get_ident();connections.append(db);return db
        def run(cfg,db,jid,**kw):
            self.assertEqual(db.owner,threading.get_ident());self.assertEqual(kw['transfer_limit'],2);barrier.wait(3)
            if jid=='a':raise RuntimeError('failed')
            finished.set()
        with patch.object(backup,'_STOP',threading.Event()),patch.object(workers,'writes_permitted',return_value=True),patch.object(database,'target',return_value='target'),patch.object(database,'open_db',side_effect=open_db):
            with self.assertRaisesRegex(RuntimeError,'failed'):backup.process_incidents(None,['a','b'],4,None,run=run)
        self.assertTrue(finished.is_set());self.assertTrue(all(db.close.called for db in connections))

    def test_preparation_does_not_wait_between_cycles_and_bounds_queue(self):
        started=threading.Event();released=threading.Event();calls=[]
        def prepare(*args):
            calls.append(args[2]);started.set();self.assertTrue(released.wait(3));return 1
        with rotation_preparation.RotationPreparation() as scheduler:
            with patch.object(scheduler,'_prepare',side_effect=prepare):
                self.assertTrue(scheduler.request(None,None,[1]));self.assertTrue(started.wait(3))
                self.assertFalse(scheduler.request(None,None,[2]));self.assertFalse(scheduler.poll())
                released.set();scheduler._future.result(3)
                self.assertTrue(scheduler.poll());self.assertTrue(scheduler.request(None,None,[3]));scheduler._future.result(3)
        self.assertEqual(calls,[(1,),(3,)])

    def test_priority_prefetch_closes_known_file_before_long_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);paths=[]
            for i in range(2):
                path=root/'cam/2026/01/01'/f'00000{i}.mp4';path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'video');os.utime(path,(1,1));paths.append(path)
            cfg=SimpleNamespace(archive=root,timezone='UTC',archive_lock=root/'lock')
            recs=[rotation.recording_info(root,p) for p in paths];fd_seen={}
            original=__import__('sunhill_nvr.files',fromlist=['open_confined']).open_confined
            def opened(root,path):
                fd,info=original(root,path);fd_seen[path]=fd;return fd,info
            relative=str(paths[0].relative_to(root))
            def inspect(fd,timeout):
                # FD numbers may be reused by the second confined open. The
                # original inode must no longer be held by the preparation.
                try:held=os.fstat(fd_seen[relative])
                except OSError:pass
                else:self.assertNotEqual(held.st_ino,paths[0].stat().st_ino)
                return {'format':{'duration':1},'streams':[{'codec_type':'video'}]}
            with patch('sunhill_nvr.files.open_confined',side_effect=opened),patch('sunhill_nvr.pending_index.indexed_many',return_value={relative}):
                prepared=priority_index.prefetch(cfg,Mock(),recs,guard=lambda:True,activity=lambda _:False,inspect=inspect,probe_only=True)
            self.assertEqual(len(prepared),1);self.assertEqual(prepared[0][0],paths[1])

    def test_cleanup_reservations_bounded_pages(self):
        with patch.object(export_reservations,'cleanup',side_effect=[128,128,3]) as cleanup:
            self.assertEqual(export_reservations.cleanup_pending(Mock()),259);self.assertEqual(cleanup.call_count,3)
        with patch.object(export_reservations,'cleanup',return_value=128) as cleanup:
            self.assertEqual(export_reservations.cleanup_pending(Mock()),512);self.assertEqual(cleanup.call_count,4)
