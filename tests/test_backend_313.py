import fcntl
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from sunhill_nvr import export_reservations, export_service, jobs, retention, rotation, rotation_service
from sunhill_nvr.export_plan import Clip, create_plan
from sunhill_nvr.storage import identify_directory


class Backend313Tests(unittest.TestCase):
    def test_export_releases_global_flock_only_after_reservation(self):
        start=datetime(2026,1,1,tzinfo=timezone.utc);end=start+timedelta(seconds=30)
        relative=Path('cam/2026/01/01/000000.mp4')
        job=jobs.Job(1,1,1,{'start':start.isoformat(),'end':end.isoformat(),'gaps':'skip'},'token')
        db=MagicMock();db.execute.return_value.fetchone.return_value=(1,'admin','admin',1)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);archive=root/'archive';exports=root/'exports';exports.mkdir();lock=root/'lock'
            source=archive/relative;source.parent.mkdir(parents=True);source.write_bytes(b'video')
            info=source.stat();plan=create_plan([Clip(relative,start,30)],start,end)
            phases=[]
            def reserve(db_arg,job_arg,paths):
                self.assertEqual(list(paths),[relative]);self.assertEqual(job_arg,job)
                with self.assertRaises(retention.RetentionBusy):
                    with retention.rotation_archive_lock(lock):pass
                phases.append('reserved');return True
            def encode(cuts,output,**kwargs):
                self.assertEqual(phases,['reserved'])
                with retention.rotation_archive_lock(lock):pass
                # The individual source is still shared-locked.
                fd=os.open(source,os.O_RDONLY)
                try:
                    with self.assertRaises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                finally:os.close(fd)
                output.write_bytes(b'export');phases.append('encoded')
            with patch.object(jobs,'claim',return_value=job),patch.object(jobs,'may_download',return_value=True),patch.object(jobs,'cancel_requested',return_value=False),patch.object(jobs,'reserve_result',return_value=True),patch.object(jobs,'heartbeat',return_value=True),patch.object(jobs,'complete',return_value=True),patch.object(export_service,'plan',return_value=(plan,{relative:(info.st_size,info.st_mtime_ns,tuple(map(str,(info.st_dev,info.st_ino,info.st_ctime_ns))))})),patch.object(export_reservations,'reserve',side_effect=reserve),patch.object(export_service,'export',side_effect=encode):
                self.assertEqual(export_service.run_one(db,archive,exports,archive_lock=lock,free=lambda _:10**12),1)
            self.assertEqual(phases,['reserved','encoded']);self.assertTrue(source.exists())

    def test_reservation_rejects_stale_lease_without_write(self):
        db=MagicMock();db.execute.return_value.fetchone.return_value=None
        job=jobs.Job(1,1,1,{},'old')
        self.assertFalse(export_reservations.reserve(db,job,['cam/2026/01/01/000000.mp4'],now=10))
        db.executemany.assert_not_called();db.rollback.assert_called_once()

    def test_progress_can_be_insufficient_over_time(self):
        gb=10**9;previous=None
        for i,free in enumerate((1090,1085,1080,1075,1070)):
            result=retention.RetentionResult((free-1)*gb,free*gb,('a',),False,False,limited=True)
            previous=rotation_service.describe_cycle(result,1100*gb,500*gb,10*gb,previous=previous,now=100+i*30)
        self.assertEqual(previous['status'],'blocked');self.assertTrue(previous['sustained_depletion'])
        self.assertLess(previous['net_free_bps'],0);self.assertGreater(previous['seconds_to_emergency'],0)
        reset=rotation_service.describe_cycle(result,1000*gb,500*gb,10*gb,previous=previous,now=250)
        self.assertFalse(reset['sustained_depletion']);self.assertEqual(len(reset['trend_samples']),1)

    def test_lookahead_overlaps_rotation_and_commits_on_caller_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'archive';root.mkdir();paths=[]
            for i in range(32):
                path=root/'cam'/'2026'/'01'/'01'/f'0000{i:02}.mp4';path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'x');os.utime(path,(1,1));paths.append(path)
            caller=threading.get_ident();started=threading.Event();released=threading.Event();commits=[]
            def ahead(page,stop):
                self.assertNotEqual(threading.get_ident(),caller);started.set();self.assertTrue(released.wait(3));return page
            def active(path):
                self.assertTrue(started.wait(3));released.set();return False
            def commit(page):
                self.assertEqual(threading.get_ident(),caller);commits.append(len(page));return 0
            result=retention.run(root,identify_directory(root),minimum=1,target=20,lock_file=root.parent/'lock',protected=lambda _:False,active=active,preview=False,free=lambda _:sum(not p.exists() for p in paths),prepare_page=lambda _:0,prepare_ahead=ahead,commit_ahead=commit)
            self.assertEqual(len(result.selected),20);self.assertEqual(commits,[16])

    def test_reserved_source_not_removed_while_other_camera_rotates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'archive';root.mkdir();paths=[]
            for cam in ('a','b'):
                path=root/cam/'2026'/'01'/'01'/'000000.mp4';path.parent.mkdir(parents=True);path.write_bytes(b'x');os.utime(path,(1,1));paths.append(path)
            result=retention.run(root,identify_directory(root),minimum=1,target=1,lock_file=root.parent/'lock',protected=lambda r:r.startswith('a/'),active=lambda _:False,preview=False,free=lambda _:sum(not p.exists() for p in paths))
            self.assertTrue(result.reached_target);self.assertTrue(paths[0].exists());self.assertFalse(paths[1].exists())

    def test_shared_slots_leave_one_for_backup_and_recover_on_close(self):
        from sunhill_nvr import auxiliary_slots
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)
            with auxiliary_slots.acquire(state,'export',2,4) as exports:
                self.assertEqual(exports,2)
                with auxiliary_slots.acquire(state,'backup',4,4) as backups:
                    self.assertEqual(backups,2)
                    with auxiliary_slots.acquire(state,'export',1,4) as denied:
                        self.assertEqual(denied,0)
                # A pressure reduction still admits one backup to free sources.
                with auxiliary_slots.acquire(state,'backup',4,1) as backup:
                    self.assertEqual(backup,1)
            with auxiliary_slots.acquire(state,'backup',4,4) as recovered:
                self.assertEqual(recovered,4)

    def test_source_busy_after_reservation_defers_owned_job(self):
        start=datetime(2026,1,1,tzinfo=timezone.utc);end=start+timedelta(seconds=30)
        relative=Path('cam/2026/01/01/000000.mp4')
        job=jobs.Job(1,1,1,{'start':start.isoformat(),'end':end.isoformat(),'gaps':'skip'},'token')
        db=MagicMock();db.execute.return_value.fetchone.return_value=(1,'admin','admin',1)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);archive=root/'archive';exports=root/'exports';exports.mkdir();lock=root/'lock'
            source=archive/relative;source.parent.mkdir(parents=True);source.write_bytes(b'video')
            info=source.stat();plan=create_plan([Clip(relative,start,30)],start,end)
            fd=os.open(source,os.O_RDONLY)
            try:
                fcntl.flock(fd,fcntl.LOCK_EX)
                with patch.object(jobs,'claim',return_value=job),patch.object(jobs,'may_download',return_value=True),patch.object(jobs,'cancel_requested',return_value=False),patch.object(jobs,'reserve_result',return_value=True),patch.object(jobs,'defer',return_value=True) as defer,patch.object(jobs,'fail') as fail,patch.object(export_service,'plan',return_value=(plan,{relative:(info.st_size,info.st_mtime_ns,tuple(map(str,(info.st_dev,info.st_ino,info.st_ctime_ns))))})),patch.object(export_reservations,'reserve',return_value=True),patch.object(export_service,'export') as encode:
                    self.assertEqual(export_service.run_one(db,archive,exports,archive_lock=lock,free=lambda _:10**12),1)
                    defer.assert_called_once_with(db,job);fail.assert_not_called();encode.assert_not_called()
                self.assertTrue(source.exists())
            finally:os.close(fd)
