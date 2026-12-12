import fcntl
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
from sunhill_nvr import auxiliary_budget as budget,export_service,jobs,media


class AuxiliaryTests(unittest.TestCase):
    def test_budget_follows_live_reserve_and_pressure(self):
        idle=budget.Pressure(8,.2,.6,1)
        self.assertEqual(budget.calculate(1600,1100,500,idle),budget.Budget(4,2))
        self.assertEqual(budget.calculate(1200,1100,500,idle),budget.Budget(2,1))
        self.assertEqual(budget.calculate(977,1100,500,idle),budget.Budget(1,0))
        self.assertEqual(budget.calculate(1600,1700,500,idle),budget.Budget(1,0))
        self.assertEqual(budget.calculate(1600,1100,0,idle),budget.Budget(4,2))
        self.assertEqual(budget.calculate(1600,1100,500,budget.Pressure(8,.2,.5,30)),budget.Budget(1,0))
        self.assertEqual(budget.calculate(1600,1100,500,budget.Pressure(8,.2,.05,1)),budget.Budget(1,0))
        self.assertEqual(budget.calculate(1600,1100,500,budget.Pressure(8,.8,.5,1)),budget.Budget(2,1))
        self.assertEqual(budget.calculate(1600,1100,500,budget.Pressure(8,.2,None,None)),budget.Budget(2,1))
        self.assertEqual(budget.calculate(1600,1100,500,budget.Pressure(1,.2,.5,1)),budget.Budget(1,1))
    def test_busy_archive_does_not_claim_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);lock=root/'lock';fd=os.open(lock,os.O_CREAT|os.O_RDWR,0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX)
                with patch.object(jobs,'claim') as claim:
                    self.assertIsNone(export_service.run_one(Mock(),root,root,archive_lock=lock))
                    claim.assert_not_called()
            finally:os.close(fd)
    def test_pressure_before_claim_releases_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);lock=root/'lock'
            with patch.object(jobs,'claim') as claim:
                self.assertIsNone(export_service.run_one(Mock(),root,root,archive_lock=lock,should_yield=lambda:True))
                claim.assert_not_called()
            fd=os.open(lock,os.O_RDWR)
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            finally:os.close(fd)
    def test_pressure_after_claim_returns_owned_attempt(self):
        job=jobs.Job(1,1,1,{'start':'2026-01-01T00:00:00+00:00','end':'2026-01-01T00:01:00+00:00','gaps':'skip'},'token')
        db=Mock();db.execute.return_value.fetchone.return_value=(1,'admin','admin',1)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);lock=root/'lock'
            with patch.object(jobs,'claim',return_value=job),patch.object(jobs,'may_download',return_value=True),patch.object(jobs,'cancel_requested',return_value=False),patch.object(jobs,'defer',return_value=True) as defer,patch.object(jobs,'fail') as fail:
                self.assertEqual(export_service.run_one(db,root,root,archive_lock=lock,should_yield=Mock(side_effect=[False,True])),1)
                defer.assert_called_once_with(db,job);fail.assert_not_called()
            fd=os.open(lock,os.O_RDWR)
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            finally:os.close(fd)
    def test_many_propagates_encoder_budget(self):
        with patch.object(media,'export') as render:
            media.export_many([media.Cut(Path('video.mp4'),0,1)],Path('out.mp4'),encoder_threads=3)
            self.assertEqual(render.call_args.kwargs['encoder_threads'],3)
    def test_real_ffmpeg_with_limited_threads(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source=root/'source.mp4';output=root/'out.mp4'
            subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i','color=blue:s=64x48:r=25:d=1','-c:v','libx264','-pix_fmt','yuv420p',str(source)],check=True)
            original=source.read_bytes()
            media.export([media.Cut(source,0,.4)],output,encoder_threads=1)
            self.assertAlmostEqual(float(media.probe(output)['format']['duration']),.4,delta=.15)
            self.assertEqual(source.read_bytes(),original)
    def test_budget_read_failure_is_conservative(self):
        with patch('sunhill_nvr.workers.storage_limits',return_value=(1100,500)),patch.object(budget,'space_for',side_effect=OSError):
            self.assertEqual(budget.current(Mock(),Mock()),budget.Budget(1,0))
    def test_parallel_export_scheduler_uses_distinct_thread_connections(self):
        import threading
        from types import SimpleNamespace
        from sunhill_nvr import cli
        barrier=threading.Barrier(3);connections=[]
        def open_db(_):
            db=Mock();db.owner=threading.get_ident();db.execute.return_value.fetchone.return_value=(1,);return db
        def run_one(db,*args,**kw):
            self.assertEqual(db.owner,threading.get_ident())
            self.assertEqual(kw['max_running'],2)
            connections.append(db);barrier.wait(5);return 1
        def stop_after_start(_,stopping):
            barrier.wait(5);stopping[0]=True
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);config=SimpleNamespace(archive=root,exports=root,archive_lock=root/'lock',database=root/'state')
            with patch.object(cli.signal,'signal'),patch.object(cli.database,'target',return_value='test'),patch.object(cli.database,'open_db',side_effect=open_db),patch.object(cli.workers,'writes_permitted',return_value=True),patch.object(cli.workers,'storage_limits',return_value=(0,0)),patch.object(cli.workers,'storage_guard',return_value=lambda:True),patch.object(budget,'current',return_value=budget.Budget(4,2)),patch('sunhill_nvr.export_reservations.expire_leases'),patch('sunhill_nvr.export_reservations.cleanup',return_value=0),patch.object(cli,'run_one',side_effect=run_one),patch.object(cli,'sleep_interruptibly',side_effect=stop_after_start):
                cli.export_loop(config)
        self.assertEqual(len(connections),2);self.assertIsNot(connections[0],connections[1]);self.assertNotEqual(connections[0].owner,connections[1].owner)
        self.assertTrue(all(db.close.called for db in connections))
