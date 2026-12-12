"""Offline adapter tests and explicitly opt-in, real InnoDB concurrency tests."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from sunhill_nvr import archive, backup, database, jobs, mariadb_runtime as rt, security, sql_dialect as sql, object_analytics, camera_events, archive_queries, health_service, protection
from sunhill_nvr.native_schema import create_empty
from sunhill_nvr.config import MariaDBTarget


class FakeServerError(Exception):
    def __init__(self, number):self.errno=number


class FakeCursor:
    def __init__(self, raw):
        self.raw=raw;self.description=None;self.rowcount=1;self.lastrowid=17;self.rows=[];self.closed=False
    def execute(self, query, params):
        self.raw.queries.append((query,params))
        if self.raw.error is not None:
            error,self.raw.error=self.raw.error,None
            raise error
        if query.startswith('SELECT'):
            self.description=('column',)
            if 'sunhill_runtime_locks' in query:self.rows=[tuple(params)]
            elif 'SELECT 1 FROM' in query:self.rows=self.raw.exists[:]
            else:self.rows=[(Decimal('9007199254740993'),)]
    def executemany(self,query,params):
        self.raw.batches.append((query,list(params)))
        if self.raw.error is not None:
            error,self.raw.error=self.raw.error,None
            raise error
    def fetchone(self):return self.rows.pop(0) if self.rows else None
    def fetchall(self):rows,self.rows=self.rows,[];return rows
    def close(self):self.closed=True


class FakeRaw:
    def __init__(self):self.actions=[];self.queries=[];self.batches=[];self.error=None;self.exists=[];self.cursors=[]
    def cursor(self, **kw):
        c=FakeCursor(self);self.cursors.append(c);return c
    def begin(self):self.actions.append('begin')
    def commit(self):self.actions.append('commit')
    def rollback(self):self.actions.append('rollback')
    def close(self):self.actions.append('close')


class OfflineTests(unittest.TestCase):
    def setUp(self):self.raw=FakeRaw();self.db=rt.Connection(self.raw);self.addCleanup(self.db.close)
    def test_reads_do_not_begin_transaction_and_exact_counts(self):
        self.assertEqual(self.db.execute('SELECT count(*) FROM x').fetchone(),(9007199254740993,))
        self.assertEqual(self.raw.actions,[])
        with self.db:
            result=self.db.execute('INSERT INTO x VALUES(?)',(1,))
            self.assertEqual((result.rowcount,result.lastrowid),(1,17));self.assertTrue(self.raw.cursors[-1].closed)
        self.assertEqual(self.raw.actions,['begin','commit'])
    def test_explicit_domain_lock_once_and_rollback(self):
        with self.assertRaisesRegex(ValueError,'injected'):
            with self.db:
                sql.begin_write(self.db,'backup');sql.lock_existing(self.db,'backup');raise ValueError('injected')
        self.assertEqual(self.raw.actions,['begin','rollback'])
        self.assertEqual(len(self.raw.queries),1);self.assertIn('FOR UPDATE',self.raw.queries[0][0])
        self.assertFalse(self.db.in_transaction)
    def test_shared_archive_lock_never_upgrades_and_resets_after_commit(self):
        with self.db:
            self.db.begin();self.db.lock_shared('archive');self.db.lock_shared('archive')
            with self.assertRaises(RuntimeError):self.db.lock('archive')
            with self.assertRaises(RuntimeError):self.db.lock_shared('backup')
        self.assertEqual(len(self.raw.queries),1)
        self.assertIn('LOCK IN SHARE MODE',self.raw.queries[0][0])
        with self.db:sql.begin_write(self.db,'archive')
        self.assertIn('FOR UPDATE',self.raw.queries[-1][0])
        with self.assertRaises(RuntimeError):self.db.execute('SELECT name FROM sunhill_runtime_locks LOCK IN SHARE MODE')

    def test_deadlock_and_timeout_require_new_connection(self):
        for number in (1205,1213):
            with contextlib.closing(rt.Connection(raw:=FakeRaw())) as db:
                with self.assertRaises(FakeServerError):
                    with db:
                        sql.begin_write(db,'archive');raw.error=FakeServerError(number);db.execute('DELETE FROM x')
                self.assertEqual(raw.actions,['begin','rollback'])
                with self.assertRaises(RuntimeError):db.execute('SELECT 1')
    def test_disconnect_during_cursor_creation_requires_new_connection(self):
        self.raw.cursor=Mock(side_effect=FakeServerError(2013))
        with self.assertRaises(FakeServerError):self.db.execute('SELECT 1')
        with self.assertRaises(rt.ConnectionUnusable):self.db.execute('SELECT 1')
        self.raw.cursor.assert_called_once()
    def test_unknown_commit_is_never_replayed(self):
        self.raw.commit=Mock(side_effect=FakeServerError(2013))
        with self.assertRaises(FakeServerError):
            with self.db:self.db.execute('INSERT INTO x VALUES(?)',(1,))
        with self.assertRaises(RuntimeError):self.db.execute('SELECT 1')
        self.raw.commit.assert_called_once()
    def test_reject_implicit_sqlite_or_locking_read(self):
        for query in ('BEGIN IMMEDIATE','PRAGMA busy_timeout=1000','CREATE TABLE x(id INT)','SELECT id FROM x FOR UPDATE'):
            with self.subTest(query=query),self.assertRaises((ValueError,RuntimeError)):self.db.execute(query)
        self.assertFalse(self.db.in_transaction)
    def test_duplicate_only_intended_key_and_other_errors_not_swallowed(self):
        with self.db:
            sql.begin_write(self.db,'backup')
            self.raw.error=FakeServerError(1062);self.raw.exists=[(1,)]
            self.assertEqual(sql.insert_once(self.db,'x',('id','remote'),('id',),(1,'r')),0)
        with self.assertRaises(FakeServerError):
            with self.db:
                sql.begin_write(self.db,'backup');self.raw.exists=[];self.raw.error=FakeServerError(1062)
                sql.insert_once(self.db,'x',('id','remote'),('id',),(2,'r'))
        with self.assertRaises(FakeServerError):
            with self.db:
                sql.begin_write(self.db,'backup');self.raw.error=FakeServerError(1452)
                sql.insert_once(self.db,'x',('id','remote'),('id',),(2,'r'))
    def test_upsert_and_json_are_explicit_dialects(self):
        with self.db:sql.settings_set(self.db,'key','wartość')
        self.assertIn('ON DUPLICATE KEY UPDATE',self.raw.queries[-1][0]);self.assertIn('`key`',self.raw.queries[-1][0]);self.assertIn('JSON_UNQUOTE',backup.identity_match(self.db))
    def test_health_timestamp_assignment_order(self):
        with self.db:
            sql.system_health_set(self.db,'stream_service','stream_service_ok',10,clock_reset=True)
        statement=self.raw.queries[-1][0]
        self.assertIn('ON DUPLICATE KEY UPDATE',statement)
        self.assertIn('changed_at>VALUES(`changed_at`)+30',statement)
        self.assertLess(statement.index('changed_at=CASE'),statement.index('`state`=VALUES'))
    def test_bulk_preserves_order_and_uses_bounded_compatible_groups(self):
        query='INSERT INTO x VALUES (?,?)'
        rows=[(i,'same') for i in range(130)]+[(None,'null'),(2**40,'wide'),(3,'a'),(4,'b')]
        with self.db:self.db.executemany(query,iter(rows))
        self.assertEqual([len(batch) for _,batch in self.raw.batches],[64,64,2,2])
        self.assertEqual([r for _,batch in self.raw.batches for r in batch],rows[:130]+rows[-2:])
        self.assertEqual(self.raw.queries,[(query,rows[130]),(query,rows[131])])
        self.assertEqual(self.raw.actions,['begin','commit'])
    def test_bulk_timeout_not_replayed(self):
        self.raw.error=FakeServerError(1205)
        with self.assertRaises(FakeServerError):
            with self.db:self.db.executemany('DELETE FROM x WHERE id=?',[(1,),(2,)])
        self.assertEqual(len(self.raw.batches),1)
        self.assertFalse(self.raw.queries)
        self.assertEqual(self.raw.actions,['begin','rollback'])
        with self.assertRaises(rt.ConnectionUnusable):self.db.execute('SELECT 1')
    def test_thread_affinity(self):
        with ThreadPoolExecutor(1) as pool:
            with self.assertRaises(RuntimeError):pool.submit(self.db.execute,'SELECT 1').result()


@unittest.skipUnless(os.environ.get('SUNHILL_TEST_MARIADB_RUNTIME_DATABASE'), 'real MariaDB runtime requires isolated empty database')
class RealRuntimeTests(unittest.TestCase):
    def test_native_archive_queue_backup_concurrency(self):
        import mariadb
        name=os.environ['SUNHILL_TEST_MARIADB_RUNTIME_DATABASE']
        self.assertTrue(name.startswith('sunhill_test_'),'never run against production')
        options=dict(unix_socket=os.environ.get('SUNHILL_TEST_MARIADB_SOCKET','/run/mysqld/mysqld.sock'),
                     user=os.environ.get('SUNHILL_TEST_MARIADB_USER','root'),password=os.environ.get('SUNHILL_TEST_MARIADB_PASSWORD',''),database=name)
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);source=base/'state';root=base/'archive';root.mkdir();now=int(time.time())
            token='A'*43;auth='Bearer '+token;start=datetime.fromtimestamp(now-600,timezone.utc);end=start+timedelta(seconds=60)
            with contextlib.closing(mariadb.connect(**options,autocommit=False)) as raw:create_empty(raw,name)
            credential=base/'password';credential.write_text(os.environ['SUNHILL_TEST_MARIADB_RUNTIME_APP_PASSWORD']);credential.chmod(0o600)
            options.update(user=os.environ['SUNHILL_TEST_MARIADB_RUNTIME_APP_USER'],password=credential.read_text())
            target=MariaDBTarget(options['unix_socket'],name,options['user'],str(credential))
            with contextlib.closing(rt.connect(**options)) as db:
                with db:
                    db.execute("INSERT INTO users(id,username,password_hash,role) VALUES(1,'admin','test-only','admin')")
                    db.execute("INSERT INTO cameras VALUES(1,'cam','Podwórko',1)")
                    db.execute("INSERT INTO cameras VALUES(2,'cam2','Brama',1)")
                    db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,'rtsp://x','rtsp')")
                    db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(2,'rtsp://y','rtsp')")
                    db.executemany('INSERT INTO system_settings(`key`,value) VALUES(?,?)',[(backup.TOKEN_KEY,security.token_hash(token)),('ha_enabled','1')])
                    db.execute('UPDATE archive_recording_sequence SET highwater=9000000000')
            def connection(_=None):return rt.connect(**options,lock_wait_seconds=2)
            config=SimpleNamespace(database=source,mariadb=target,archive=root,archive_lock=base/'lock',minimum_free=0,free_buffer=0)
            with contextlib.closing(connection()) as db:
                # Actual connector bulk insertion/update/delete, including
                # incompatible parameter masks and large integer fallback.
                with db:
                    db.executemany('INSERT INTO system_settings(`key`,value) VALUES(?,?)',[(f'bulk_test_{i}',str(i)) for i in range(70)])
                    db.executemany('UPDATE system_settings SET value=? WHERE `key`=?',[('updated','bulk_test_0'),('updated','bulk_test_1')])
                    db.executemany('DELETE FROM system_settings WHERE `key`=?',[('bulk_test_68',),('bulk_test_69',)])
                self.assertEqual(db.execute("SELECT count(*) FROM system_settings WHERE LEFT(`key`,10)='bulk_test_'").fetchone()[0],68)
                self.assertEqual(db.execute("SELECT count(*) FROM system_settings WHERE LEFT(`key`,10)='bulk_test_' AND value='updated'").fetchone()[0],2)
                # Actual InnoDB matched-row semantics and per-domain isolation.
                with db:
                    self.assertEqual(db.execute("UPDATE cameras SET enabled=1 WHERE id=1").rowcount,1)
                with db:
                    sql.begin_write(db,'backup')
                    def independent_lock():
                        with contextlib.closing(connection()) as other,other:
                            sql.begin_write(other,'archive')
                            return other.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1').fetchone()[0]
                    with ThreadPoolExecutor(1) as pool:self.assertEqual(pool.submit(independent_lock).result(5),9000000000)
                # Actual lock timeout does not affect a separate domain.
                with db:
                    sql.begin_write(db,'backup')
                    def blocked():
                        with contextlib.closing(connection()) as other:
                            try:sql.begin_write(other,'backup')
                            except mariadb.Error as e:return e.errno
                    with ThreadPoolExecutor(1) as pool:self.assertEqual(pool.submit(blocked).result(8),1205)
                # Frequent native metadata writes lock only their camera.
                stamp=now*1000
                obj={'id':'1','kind':'person','box':[.1,.2,.3,.4]}
                with db:
                    self.assertTrue(sql.begin_camera_write(db,1))
                    def observe_other_camera():
                        with contextlib.closing(connection()) as other:
                            return object_analytics.snapshot(other,2,'rtsp://y',stamp,[obj],'session',received=stamp)
                    with ThreadPoolExecutor(1) as pool:self.assertTrue(pool.submit(observe_other_camera).result(5))
                self.assertTrue(object_analytics.snapshot(db,1,'rtsp://x',stamp,[obj],'session',received=stamp))
                self.assertTrue(camera_events.snapshot(db,1,'rtsp://x',{'person':True},'onvif-events',now=now))
                camera_events.offline(db,1,'rtsp://x',transport='onvif-events')
                self.assertEqual(db.execute('SELECT COUNT(*) FROM camera_metadata_history').fetchone()[0],2)
                self.assertEqual(db.execute("SELECT ended_at FROM event_markers WHERE camera_id=1 AND source='onvif-events'").fetchone()[0],now)
                # Create a verified file with a synthetic media probe; file and SQL
                # are real, this is not a continuous FFmpeg/RTSP test.
                path=root/'cam'/start.strftime('%Y/%m/%d')/start.strftime('%Y%m%dT%H%M%S+0000.mp4');path.parent.mkdir(parents=True);path.write_bytes(b'original-MP4')
                info=path.stat();signature=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)
                archive.index_published(db,root,path,'UTC',signature,{'format':{'duration':60},'streams':[{'codec_type':'video'}]},mount_check=lambda:True)
                rid=db.execute('SELECT id FROM recordings').fetchone()[0];self.assertGreater(rid,9000000000)
                archive.index_published(db,root,path,'UTC',signature,{'format':{'duration':60},'streams':[{'codec_type':'video'}]},mount_check=lambda:True)
                self.assertEqual(db.execute('SELECT id FROM recordings').fetchone()[0],rid)
                # Exercise the actual MariaDB read queries and transition upserts.
                first=start.replace(hour=0,minute=0,second=0,microsecond=0);last=first+timedelta(days=1)
                self.assertEqual([r[0] for r in archive_queries.day_page(db,'cam',first,last,now,None,10)],[rid])
                self.assertEqual(archive_queries.next_recording(db,'cam',-1,start.timestamp()-1,now)[0],rid)
                self.assertEqual(protection.protect(db,[str(path.relative_to(root))],1),1)
                self.assertEqual(archive_queries.protected_page(db,None,(1,'admin','admin'),now)[0][0],rid)
                self.assertEqual(protection.unprotect(db,[str(path.relative_to(root))]),1)
                with db:
                    sql.begin_write(db,'authorization')
                    for event_source in ('reolink','camera-object'):
                        db.execute('INSERT INTO event_markers(camera_id,started_at,ended_at,last_seen,event_type,source) VALUES(?,?,?,?,?,?)',(1,now-30,now-20,now-20,'vehicle',event_source))
                query=camera_events.day_events_sql()+"SELECT e.source FROM day_events e WHERE e.event_type='vehicle' AND "+camera_events.DAY_VISIBLE_EVENT_SQL
                self.assertEqual(sql.select_day_events(db,query,(now-60,now+1,now-60,now-60)).fetchall(),[('reolink',)])
                health_service.update_storage(db,50,100,now=now)
                health_service.update_storage(db,50,100,now=now+1)
                self.assertEqual(db.execute("SELECT state,changed_at FROM system_health WHERE name='storage'").fetchone(),('disk_low',now))
                health_service.update_storage(db,150,100,now=now+2)
                self.assertEqual(db.execute("SELECT state,changed_at FROM system_health WHERE name='storage'").fetchone(),('disk_ok',now+2))
                # Two claimers must not start two export jobs.
                ids=[jobs.enqueue(db,1,1,{'start':10},now=1),jobs.enqueue(db,1,1,{'start':20},now=2)]
                def claim():
                    with contextlib.closing(connection()) as other:return jobs.claim(other,now=3)
                with ThreadPoolExecutor(2) as pool:claimed=list(pool.map(lambda _:claim(),range(2)))
                job=next(j for j in claimed if j);self.assertEqual(sum(j is not None for j in claimed),1);self.assertEqual(job.id,ids[0]);self.assertTrue(jobs.complete(db,job,'test.mp4',now=4))
                # Two alarm jobs share one segment. Network transport is modeled
                # here; real FTP/FTPS regression remains in test_backup_transport.
                data={'event_id':'event1','incident_id':'incident1','cameras':[1],'start':start.isoformat(),'end':end.isoformat(),'destination':{'protocol':'ftp','host':'backup.example','username':'alarm','password':'secret','directory':'/archive'}}
                jid1=backup.enqueue(db,source,auth,data,now=now)['job_id'];jid2=backup.enqueue(db,source,auth,{**data,'event_id':'event2'},now=now)['job_id']
                self.assertEqual(backup.enqueue(db,source,auth,data,now=now)['job_id'],jid1)
                # Competing claims for the same immutable original. One owner
                # wins; the other is deferred without a second transfer.
                item=backup.discover(db,jid1,start,end)[0]
                destination=backup.destination(data['destination'])
                def reserve(jid):
                    with contextlib.closing(connection()) as other:
                        try:return backup.reserve(other,jid,destination,item)
                        except backup.SegmentBusy:return None
                with ThreadPoolExecutor(2) as pool:claims=list(pool.map(reserve,(jid1,jid2)))
                self.assertEqual(sum(c is not None for c in claims),1)
                key,owner,_=next(c for c in claims if c is not None)
                self.assertIsNotNone(owner);backup.release_claim(db,key,owner)
                sent={};uploads=[];remote_lock=threading.Lock()
                @contextlib.contextmanager
                def remote(_):
                    class Client:
                        def inspect(self,path,check,*,digest=False):
                            check();value=sent.get(path)
                            return None if value is None else hashlib.sha256(value).hexdigest() if digest else len(value)
                        def upload(self,path,reader,size,check):
                            check();value=b''.join(iter(lambda:reader.read(4),b''));self.assert_size(size,value)
                            if getattr(reader,'before_publish',None):reader.before_publish()
                            with remote_lock:
                                if path.endswith('.mp4') and path in sent:raise AssertionError('duplicate media transfer')
                                sent[path]=value;uploads.append(path)
                        @staticmethod
                        def assert_size(size,value):
                            if size!=len(value):raise AssertionError('size mismatch')
                    yield Client()
                def send(*args,**kwargs):return backup.upload_file(*args,**kwargs,open_connection=connection,guard_factory=lambda *_:lambda:True)
                for jid in (jid1,jid2):
                    for _ in range(3):backup.process(config,db,jid,connect=remote,send_file=send,now=now)
                    self.assertEqual(backup.status(db,jid)['status'],'completed')
                self.assertEqual(sum(p.endswith('.mp4') for p in uploads),1)
                self.assertEqual(backup.status(db,jid2)['reused_files'],1)
                self.assertEqual(db.execute("SELECT count(*) FROM pending_notifications WHERE state='backup_completed'").fetchone()[0],2)
                path.unlink()
                archive.refresh(db,root,'UTC',inspect_duration=lambda _:60,is_open=lambda _:False,mount_check=lambda:True)
                self.assertIsNone(db.execute('SELECT id FROM recordings WHERE id=?',(rid,)).fetchone())
                self.assertGreaterEqual(db.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1').fetchone()[0],rid)

                # Multi-file rebuild and unchanged fast path on the real server.
                import threading as _threading
                barrier=_threading.Barrier(2)
                paths=[]
                for offset in (120,240):
                    stamp=start-timedelta(seconds=offset)
                    file=root/'cam'/stamp.strftime('%Y/%m/%d')/stamp.strftime('%Y%m%dT%H%M%S+0000.mp4')
                    file.parent.mkdir(parents=True,exist_ok=True);file.write_bytes(b'new-video');paths.append(file)
                def inspect(_):barrier.wait(5);return 60
                result=archive.refresh(db,root,'UTC',inspect_duration=inspect,is_open=lambda _:False,mount_check=lambda:True,min_age_seconds=0,probe_workers=2)
                self.assertEqual((result.accepted,result.failed),(2,0))
                before=db.execute('SELECT id,relative_path FROM recordings ORDER BY id').fetchall()
                self.assertEqual(len(before),2)
                self.assertGreater(before[0][0],rid)
                self.assertEqual(db.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1').fetchone()[0],before[-1][0])
                result=archive.refresh(db,root,'UTC',inspect_duration=lambda _:self.fail('unchanged file probed'),is_open=lambda _:False,mount_check=lambda:True,min_age_seconds=0,probe_workers=2)
                self.assertEqual((result.accepted,result.unchanged,result.failed),(2,2,0))
                self.assertEqual(db.execute('SELECT id,relative_path FROM recordings ORDER BY id').fetchall(),before)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM recording_identity').fetchone()[0],2)
