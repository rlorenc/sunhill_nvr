"""Offline regression of the rotation/priority pipeline; no fake DB acceptance."""
import contextlib
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sys import path
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import archive, database, pending_index, priority_index, retention, rotation, rotation_service, workers
from sunhill_nvr.deferred_index import DeferredIndex
from sunhill_nvr.storage import identify_directory

INSPECTION={'format':{'duration':60},'streams':[{'codec_type':'video'}]}

class Result(list):
    rowcount=1
    def fetchone(self):return self[0] if self else None
    def fetchall(self):return list(self)

class Rotation310Tests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)/'archive';self.root.mkdir()
        self.marker=identify_directory(self.root)
        self.cfg=SimpleNamespace(archive=self.root,archive_lock=self.root.parent/'lock',timezone='UTC',database=self.root.parent/'state')
        self.paths=[]
        for camera,name in [('cam','000000.mp4'),('other','000100.mp4'),('cam','000200.mp4')]:
            path=self.root/camera/'2026'/'11'/'23'/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'old');os.utime(path,(1,1));self.paths.append(path)
        self.known=set()
        self.intents=[]

    def rotate(self,**kwargs):
        options=dict(minimum=10,target=12,lock_file=self.cfg.archive_lock,protected=lambda _:False,
            active=lambda _:False,preview=False,free=lambda _:10-sum(p.exists() for p in self.paths)+2*sum(not p.exists() for p in self.paths),
            verified_index=lambda path,info:path in self.known,before_remove=self.intents.append,
            stop_at_unindexed_above=8)
        options.update(kwargs)
        return retention.run(self.root,self.marker,**options)

    def test_priority_rechecks_backup_after_new_index(self):
        protected_path=str(self.paths[0].relative_to(self.root))
        def index(path,fd,info):
            # Indexing must not hold the global exclusive lock.
            with retention.shared_archive_lock(self.cfg.archive_lock):pass
            self.known.add(path);return True
        result=self.rotate(index_missing=index,protected=lambda p:p==protected_path and p in self.known)
        self.assertTrue(self.paths[0].exists());self.assertFalse(self.paths[1].exists())
        self.assertEqual(result.protected_count,1);self.assertEqual(result.indexed_count,3)
        self.assertNotIn(protected_path,self.intents)

    def test_priority_failure_preserves_media_and_progresses_below_minimum(self):
        first=str(self.paths[0].relative_to(self.root))
        def index(path,fd,info):
            if path==first:return False
            self.known.add(path);return True
        result=self.rotate(index_missing=index)
        self.assertTrue(self.paths[0].exists());self.assertTrue(result.reached_target)
        self.assertEqual(result.index_failed_count,1);self.assertEqual(len(result.selected),2)

    def test_active_file_never_probed_or_unlinked(self):
        first=self.paths[0]
        def index(path,fd,info):self.assertNotEqual(path,str(first.relative_to(self.root)));self.known.add(path);return True
        self.rotate(index_missing=index,active=lambda p:p==first)
        self.assertTrue(first.exists())

    def test_preview_never_calls_priority_index(self):
        self.rotate(preview=True,index_missing=lambda *a:self.fail('preview must not index'),prepare_page=lambda *a:self.fail('preview must not prefetch'))
        self.assertTrue(all(p.exists() for p in self.paths))

    def test_priority_batch_uses_one_commit_call_and_does_not_probe_known(self):
        known=str(self.paths[0].relative_to(self.root));db=MagicMock();calls=[];batch_calls=[]
        def inspect(fd,*,timeout):
            self.assertLessEqual(timeout,10)
            with retention.shared_archive_lock(self.cfg.archive_lock):pass
            calls.append(os.fstat(fd).st_ino);return INSPECTION
        def activity(paths):batch_calls.append(paths);return [False]*len(paths)
        active=lambda p:False;active.batch=activity
        def commit(db,root,tz,entries,**kwargs):
            self.assertEqual(len(entries),2)
            return {str(x[0].relative_to(root)) for x in entries}
        with patch.object(pending_index,'indexed_many',return_value={known}),patch.object(archive,'index_published_batch',side_effect=commit) as store:
            count=priority_index.prefetch(self.cfg,db,rotation.list_recordings(self.root,timezone_name='UTC'),guard=lambda:True,activity=active,inspect=inspect)
        self.assertEqual(count,2);self.assertEqual(len(calls),2);self.assertEqual(len(batch_calls),1);store.assert_called_once()
        self.assertTrue(all(p.exists() for p in self.paths))

    def test_batch_allocates_sequence_once_and_skips_changed_candidate(self):
        db=MagicMock();db.in_transaction=False;calls=[];entries=[]
        db.begin.side_effect=lambda:setattr(db,'in_transaction',True)
        db.__exit__.side_effect=lambda *a:setattr(db,'in_transaction',False)
        db.commit.side_effect=lambda:setattr(db,'in_transaction',False)
        for path in self.paths:
            info=path.stat();entries.append((path,priority_index.signature(info)[:4],INSPECTION,info.st_ctime_ns))
        self.paths[-1].write_bytes(b'changed-size')
        def execute(query,params=()):
            calls.append(query)
            if query.startswith('SELECT generation'):return Result([(0,)])
            if query.startswith('SELECT relative_path,id'):return Result()
            if query.startswith('SELECT highwater'):return Result([(20,)])
            if query.startswith('SELECT COALESCE(MAX(id)'):return Result([(0,)])
            if query.startswith('INSERT INTO recordings'):
                self.assertEqual(list(params[::10]),[21,22]);result=Result();result.rowcount=2;return result
            return Result()
        db.execute.side_effect=execute
        with patch.object(archive,'store_recording') as store:
            indexed=archive.index_published_batch(db,self.root,'UTC',entries,mount_check=lambda:True)
        self.assertEqual(indexed,{str(p.relative_to(self.root)) for p in self.paths[:2]})
        store.assert_not_called();self.assertEqual(db.begin.call_count,2)
        self.assertEqual(db.lock_shared.call_count,2);db.rollback.assert_not_called()
        self.assertEqual(sum(q.startswith('SELECT highwater') for q in calls),1)
        self.assertEqual(sum(q.startswith('UPDATE archive_recording_sequence') for q in calls),1)
        self.assertEqual(sum(q.startswith('INSERT INTO recordings') for q in calls),1)
        self.assertEqual(db.executemany.call_count,2)

    def test_priority_batch_db_failure_does_not_authorize_unlink(self):
        with self.assertRaises(database.mariadb_runtime.ConnectionUnusable):
            self.rotate(index_missing=lambda *a:(_ for _ in ()).throw(database.mariadb_runtime.ConnectionUnusable('restart')))
        self.assertTrue(all(p.exists() for p in self.paths));self.assertEqual(self.intents,[])

    def test_database_restart_reports_on_fresh_session_preserves_error(self):
        old=MagicMock();fresh=MagicMock();error=database.mariadb_runtime.ConnectionUnusable('restart')
        cfg=self.cfg
        with patch.object(workers,'rotation_permitted',return_value=True),patch.object(workers,'storage_guard',return_value=lambda:True),patch.object(workers,'storage_limits',return_value=(10,5)),patch.object(workers,'detector'),patch.object(rotation_service,'last_cycle',return_value=None),patch.object(retention,'run',side_effect=error),patch.object(database,'target',return_value='target'),patch.object(database,'open_db',return_value=fresh),patch.object(rotation_service,'save_cycle') as save,patch.object(rotation_service,'record') as record:
            with self.assertRaises(database.mariadb_runtime.ConnectionUnusable) as caught:workers.retention_once(cfg,old,preview=False)
        self.assertIs(caught.exception,error);save.assert_called_once();self.assertIs(save.call_args.args[0],fresh);fresh.close.assert_called_once();record.assert_not_called()

    def test_adaptive_target_catches_up_below_minimum_and_respects_panel(self):
        gb=10**9
        for minimum,buffer,before,expected in [(1100,500,977,1223),(1100,500,1500,1600),(50,0,45,50),(50,20,1,70)]:
            with self.subTest(minimum=minimum,buffer=buffer,before=before):
                goal=retention.adaptive_cycle_target(before*gb,minimum*gb,buffer*gb,10*gb)
                self.assertEqual(goal,expected*gb)
        self.assertEqual(rotation_service.incoming_bytes({'updated':100,'after':1000},900,now=130),50)
        self.assertEqual(rotation_service.incoming_bytes({'updated':100,'after':1000},900,now=2000),0)

    def test_progress_diagnostic_does_not_claim_full_success(self):
        result=retention.RetentionResult(977,979,('a',),False,False,indexed_count=2,unindexed_count=1)
        report=rotation_service.describe_cycle(result,1100,500,10)
        self.assertEqual(report['status'],'progress');self.assertEqual(report['net'],2);self.assertEqual(report['priority_indexed'],2)

    def test_deferred_index_uses_distinct_thread_owned_connections(self):
        seen=[];guard=threading.Lock();both=threading.Barrier(2);done=threading.Event()
        names=[Path(f'{n:064x}.json') for n in range(4)]
        def connect(*_):return SimpleNamespace(owner=threading.get_ident(),close=lambda:None)
        def replay(cfg,db,page):
            self.assertEqual(db.owner,threading.get_ident());both.wait(timeout=3)
            with guard:
                seen.append((db.owner,tuple(page)))
                if len(seen)==2:done.set()
            return len(page)
        with patch.object(workers,'writes_permitted',return_value=True),patch.object(pending_index,'entries',return_value=names),patch.object(database,'target',return_value='db'),patch.object(database,'open_db',side_effect=connect),patch.object(pending_index,'replay_batch',side_effect=replay):
            index=DeferredIndex(self.cfg)
            try:self.assertTrue(done.wait(5))
            finally:index.close()
        self.assertEqual(len({owner for owner,_ in seen}),2);self.assertCountEqual([p for _,page in seen for p in page],names)

    def test_persistent_contention_below_minimum_escalates(self):
        result=retention.RetentionResult(900,900,(),False,False,deferred=True,busy_count=1)
        first=rotation_service.describe_cycle(result,1100,500,10,now=100)
        self.assertEqual(first['status'],'deferred')
        late=rotation_service.describe_cycle(result,1100,500,10,previous=first,now=161)
        self.assertEqual(late['status'],'blocked')
        self.assertEqual(late['deferred_since'],100)
