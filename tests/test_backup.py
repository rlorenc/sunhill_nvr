import contextlib
from datetime import datetime,timedelta,timezone
import hashlib,hmac,io,json,os,sqlite3,tempfile,threading,time,unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sys import path
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import backup,backup_transport,database,security,archive,jobs,health_service,home_assistant
from sunhill_nvr.web import Application

class BackupTests(unittest.TestCase):
 def setUp(self):
    self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
    self.base=Path(self.temp.name);self.root=self.base/'archive';self.root.mkdir();self.db_path=self.base/'db.sqlite'
    self.db=database.open_db(self.db_path,create=True);self.addCleanup(self.db.close)
    security.initialize(self.db);database.migrate(self.db);archive.initialize(self.db);jobs.initialize(self.db)
    self.token='A'*43;self.auth='Bearer '+self.token;self.now=int(time.time());self.start=datetime.fromtimestamp(self.now-600,timezone.utc)
    self.config=SimpleNamespace(database=self.db_path,archive=self.root,archive_lock=self.base/'lock',minimum_free=0,free_buffer=0)
    with self.db:
        self.db.execute("INSERT INTO cameras VALUES(1,'cam','Camera',1)")
        self.db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,'rtsp://x','rtsp')")
        self.db.executemany('INSERT INTO system_settings(key,value) VALUES(?,?)',[(backup.TOKEN_KEY,security.token_hash(self.token)),('ha_enabled','1'),('ha_url','https://ha.example'),('ha_token','ha-secret')])
    self.data={'event_id':'alarm-1','cameras':[1],'start':self.start.isoformat(),'end':(self.start+timedelta(seconds=60)).isoformat(),'destination':{'protocol':'ftp','host':'backup.example','username':'alarm','password':'VERY-SECRET-PASSWORD','directory':'/archive'}}
    self.sent={};self.uploads=[]
 def add(self,offset=0,duration=60,name='120000.mp4',contents=b'original-MP4'):
    rel='cam/2026/12/04/'+name;p=self.root/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(contents);st=p.stat();start=(self.start+timedelta(seconds=offset)).isoformat()
    with self.db:self.db.execute('INSERT INTO recordings(relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?)',(rel,'cam',start,start,duration,st.st_size,st.st_mtime_ns,1))
    return rel
 def enqueue(self):return backup.enqueue(self.db,self.db_path,self.auth,self.data)['job_id']
 @contextlib.contextmanager
 def connect(self,d):
    self.assertEqual(d['password'],'VERY-SECRET-PASSWORD')
    class Remote:
        def inspect(inner,path,check,*,digest=False):
            check();data=self.sent.get(path)
            return None if data is None else hashlib.sha256(data).hexdigest() if digest else len(data)
        def upload(inner,path,reader,size,check):
            check();data=b''.join(iter(lambda:reader.read(4),b''));self.assertEqual(size,len(data))
            if getattr(reader,'before_publish',None):reader.before_publish()
            if path.endswith('.mp4') and path in self.sent:
                self.assertEqual(self.sent[path],data);reader.reused_remote=True;return
            self.sent[path]=data;self.uploads.append(path)
    yield Remote()
 def send(self,*args,**kwargs):return backup.upload_file(*args,**kwargs,guard_factory=lambda *_:lambda:True)
 def process(self,jid,**kwargs):return backup.process(self.config,self.db,jid,connect=self.connect,send_file=self.send,**kwargs)
 def test_durable_queue_upload_manifest_notifications_and_retention(self):
    rel=self.add();jid=self.enqueue();self.assertEqual(jid,self.enqueue());self.assertTrue(backup.protected(self.db,rel))
    row=self.db.execute('SELECT credentials FROM backup_jobs').fetchone()[0];self.assertNotIn(b'VERY-SECRET-PASSWORD',row);self.assertEqual((self.base/'backup-credentials.key').stat().st_mode&0o777,0o600)
    self.db.close();self.db=database.open_db(self.db_path);self.addCleanup(self.db.close)
    self.process(jid);self.assertFalse(backup.protected(self.db,rel));self.process(jid)
    state=backup.status(self.db,jid);self.assertEqual(state['status'],'completed');self.assertEqual(state['files'],1);self.assertEqual(state['manifest']['gaps'],[])
    remote=next(p for p in self.sent if p.endswith('.mp4'));self.assertEqual(self.sent[remote],(self.root/rel).read_bytes());self.assertEqual(state['manifest']['files'][0]['sha256'],hashlib.sha256(self.sent[remote]).hexdigest())
    self.assertEqual(json.loads(next(v for p,v in self.sent.items() if p.endswith('manifest.json'))),state['manifest'])
    self.assertIsNone(self.db.execute('SELECT credentials FROM backup_jobs').fetchone()[0]);self.assertEqual(jid,self.enqueue());self.assertNotIn('VERY-SECRET-PASSWORD',json.dumps(state))
    delivered=[]
    def sender(url,token,**kwargs):delivered.append(json.loads(home_assistant.build_request(url,token,**kwargs).data))
    self.assertEqual(health_service.deliver(self.db,send=sender),2);self.assertEqual([x['state'] for x in delivered],['backup_started','backup_completed']);self.assertEqual(delivered[-1]['job_id'],jid);self.assertNotIn('VERY-SECRET-PASSWORD',json.dumps(delivered))
 def test_protection_exact_utc_boundaries_and_second_candidate(self):
    rel=self.add(offset=-60,duration=60);self.enqueue()
    self.assertFalse(backup.protected(self.db,rel))
    with self.db:
        self.db.execute('UPDATE recordings SET utc_second=? WHERE relative_path=?',((self.start-timedelta(seconds=59,microseconds=999999)).isoformat(),rel))
    self.assertTrue(backup.protected(self.db,rel))
    with self.db:self.db.execute('UPDATE recordings SET utc_second=NULL,utc_first=? WHERE relative_path=?',((self.start+timedelta(seconds=60)).isoformat(),rel))
    self.assertFalse(backup.protected(self.db,rel))
    with self.db:self.db.execute('UPDATE recordings SET utc_first=? WHERE relative_path=?',('invalid',rel))
    self.assertTrue(backup.protected(self.db,rel))
 def test_future_segment_and_incomplete(self):
    # The first available file is sent without waiting for later recordings.
    self.start=datetime.fromtimestamp(self.now-30,timezone.utc);self.data['start']=self.start.isoformat();self.data['end']=(self.start+timedelta(seconds=90)).isoformat()
    rel=self.add(duration=30);jid=self.enqueue();self.process(jid);self.process(jid)
    self.assertEqual(backup.status(self.db,jid)['status'],'waiting');self.assertEqual(backup.status(self.db,jid)['files'],1)
    rel2=self.add(offset=30,duration=60,name='120030.mp4');self.assertTrue(backup.protected(self.db,rel2))
    with patch('sunhill_nvr.archive_time.now',return_value=self.now+61):
        self.process(jid,now=self.now+61);self.process(jid,now=self.now+61)
    self.assertEqual(backup.status(self.db,jid)['status'],'completed')
 def test_missing_coverage_and_cancel(self):
    self.add(duration=30);jid=self.enqueue();self.process(jid);self.process(jid,now=self.now+1000)
    self.assertEqual(backup.status(self.db,jid)['status'],'incomplete');self.assertEqual(len(backup.status(self.db,jid)['manifest']['gaps']),1)
    self.data['event_id']='alarm-2';jid=self.enqueue();self.assertEqual(backup.cancel(self.db,jid)['status'],'cancelled');self.process(jid)
    self.assertIsNone(self.db.execute('SELECT credentials FROM backup_jobs WHERE id=?',(jid,)).fetchone()[0])
 def test_validation_auth_and_idempotency(self):
    jid=self.enqueue();bad={**self.data,'cameras':[2]}
    with self.assertRaises(backup.Conflict):backup.enqueue(self.db,self.db_path,self.auth,bad)
    for dest in ({**self.data['destination'],'directory':'/a/../b'}, {**self.data['destination'],'protocol':'s3'}, {**self.data['destination'],'protocol':'sftp'}, {**self.data['destination'],'password':'x\nPASS x'}):
        with self.assertRaises(ValueError):backup.validate({**self.data,'destination':dest},self.now)
    with self.assertRaises(PermissionError):backup.enqueue(self.db,self.db_path,'Bearer '+('B'*43),self.data)
    self.assertEqual(backup.status(self.db,jid)['cameras'],[1])
 def test_retry_resumes_after_transfer_failure(self):
    rel=self.add();jid=self.enqueue()
    @contextlib.contextmanager
    def fail(_):raise OSError('secret in error');yield
    backup.process(self.config,self.db,jid,connect=fail,send_file=self.send)
    state=backup.status(self.db,jid);self.assertEqual(state['status'],'retrying');self.assertNotIn('secret in error',json.dumps(state));self.assertTrue(backup.protected(self.db,rel))
    with self.db:self.db.execute('UPDATE backup_attempts SET next_attempt=0')
    self.process(jid);self.process(jid);self.assertEqual(backup.status(self.db,jid)['status'],'completed')
 def test_mariadb_transient_upload_error_does_not_count_as_missing_source(self):
    from unittest.mock import Mock
    from sunhill_nvr import mariadb_runtime,sql_dialect
    self.add();jid=self.enqueue()
    dialect=Mock(wraps=sql_dialect);dialect.is_mariadb.return_value=True
    # Keep SQLite as the local stand-in for the application data. Only the
    # exception classifier follows the MariaDB path; no real InnoDB claim.
    with patch.object(backup,'sql',dialect),patch.object(backup,'attach_completed'),patch.object(backup,'set_state'),patch.object(backup,'discover',return_value=[(1,'cam/segment.mp4')]):
        def fail(*args,**kw):raise mariadb_runtime.ConnectionUnusable('lost connection')
        with self.assertRaises(mariadb_runtime.ConnectionUnusable):backup.process(self.config,self.db,jid,connect=self.connect,send_file=fail)
    self.assertEqual(self.db.execute('SELECT COUNT(*) FROM backup_attempts').fetchone()[0],0)
 def incident(self,event,**changes):
    self.data.update(incident_id='incident-1',event_id=event,**changes)
    return self.enqueue()
 def test_incident_overlap_after_rotation_and_distinct_event_manifests(self):
    rel=self.add(duration=120)
    j1=self.incident('event-1',end=(self.start+timedelta(seconds=30)).isoformat())
    self.process(j1);self.process(j1)
    first=backup.status(self.db,j1)['manifest']['files'][0]
    # The remote object has the whole 120 s, not just the first event's 30 s.
    (self.root/rel).unlink()
    with self.db:self.db.execute('DELETE FROM recordings WHERE relative_path=?',(rel,))
    j2=self.incident('event-2',start=(self.start+timedelta(seconds=60)).isoformat(),end=(self.start+timedelta(seconds=120)).isoformat())
    self.db.close();self.db=database.open_db(self.db_path);self.addCleanup(self.db.close)
    self.process(j2)
    second=backup.status(self.db,j2);self.assertEqual(second['status'],'completed');self.assertEqual(second['incident_id'],'incident-1');self.assertEqual(second['reused_files'],1)
    f=second['manifest']['files'][0];self.assertEqual(f['start'],self.data['start']);self.assertEqual(f['end'],self.data['end']);self.assertEqual(f['remote_path'],first['remote_path']);self.assertEqual(f['segment_id'],first['segment_id'])
    self.assertEqual(second['manifest']['gaps'],[]);self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),1);self.assertEqual(len([p for p in self.uploads if p.endswith('manifest.json')]),2)
    notices=[json.loads(r[0]) for r in self.db.execute('SELECT details_json FROM pending_notifications WHERE details_json IS NOT NULL')];self.assertTrue(all(n['incident_id']=='incident-1' for n in notices));self.assertEqual(notices[-1]['reused_files'],1)
    delivered=[]
    def sender(url,token,**kwargs):delivered.append(json.loads(home_assistant.build_request(url,token,**kwargs).data))
    self.assertEqual(health_service.deliver(self.db,send=sender),4);self.assertEqual(delivered[-1]['incident_id'],'incident-1');self.assertEqual(delivered[-1]['event_id'],'event-2')
 def test_four_workers_atomic_claim_and_reuse(self):
    self.add();jobs=[self.incident(f'event-{i}') for i in range(4)]
    item=backup.discover(self.db,jobs[0],self.start,self.start+timedelta(seconds=60))[0];d=backup.destination(self.data['destination'])
    gate=threading.Event();entered=threading.Event();barrier=threading.Barrier(4);busy=threading.Event();results=[];lock=threading.Lock()
    @contextlib.contextmanager
    def blocked(dest):
        entered.set()
        if not gate.wait(8):raise TimeoutError()
        with self.connect(dest) as client:yield client
    def go(j):
        barrier.wait(5)
        try:self.send(self.config,j,'unused',d,item,connect=blocked);return 'uploaded'
        except backup.SegmentBusy:
            with lock:
                results.append(j)
                if len(results)==3:busy.set()
            return 'busy'
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures=[pool.submit(go,j) for j in jobs]
        try:
            self.assertTrue(entered.wait(5));self.assertTrue(busy.wait(5));self.assertEqual(self.db.execute('SELECT state,count(*) FROM backup_segments').fetchone(),('uploading',1))
        finally:gate.set()
        self.assertCountEqual([f.result(10) for f in futures],['uploaded','busy','busy','busy'])
    for j in jobs:self.process(j)
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),1)
    self.assertTrue(all(backup.status(self.db,j)['status']=='completed' for j in jobs));self.assertEqual(sum(backup.status(self.db,j)['reused_files'] for j in jobs),3)
 def test_destination_and_incident_isolation_and_password_rotation(self):
    self.add();j1=self.incident('event-1');self.process(j1);self.process(j1)
    first=backup.status(self.db,j1)['manifest']['files'][0]
    other={**self.data['destination'],'directory':'/archive-other'}
    j2=self.incident('event-2',destination=other);self.process(j2);self.process(j2)
    self.assertNotEqual(first['remote_path'],backup.status(self.db,j2)['manifest']['files'][0]['remote_path'])
    self.data['incident_id']='incident-2';self.data['event_id']='event-3';j3=self.enqueue();self.process(j3);self.process(j3)
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),3)
    d=backup.destination(other);self.assertEqual(backup.destination_key(d),backup.destination_key({**d,'password':'new'}));self.assertNotEqual(backup.destination_key(d),backup.destination_key({**d,'username':'other'}))
 def test_cancel_owner_preserves_shared_inflight(self):
    self.add();j1=self.incident('event-1');j2=self.incident('event-2')
    item=backup.discover(self.db,j1,self.start,self.start+timedelta(seconds=60))[0];d=backup.destination(self.data['destination'])
    @contextlib.contextmanager
    def cancel_during(dest):
        with contextlib.closing(database.open_db(self.db_path)) as db:backup.cancel(db,j1)
        with self.connect(dest) as client:yield client
    self.send(self.config,j1,'event-1',d,item,connect=cancel_during)
    self.assertEqual(backup.status(self.db,j1)['status'],'cancelled');self.process(j2)
    self.assertEqual(backup.status(self.db,j2)['status'],'completed');self.assertEqual(backup.status(self.db,j2)['reused_files'],1);self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),1)
 def test_orphan_claim_recovered_and_failed_transfer_can_be_taken_over(self):
    self.add();j1=self.incident('event-1');j2=self.incident('event-2')
    item=backup.discover(self.db,j1,self.start,self.start+timedelta(seconds=60))[0];d=backup.destination(self.data['destination'])
    key,owner,recovery=backup.reserve(self.db,j1,d,item);self.assertFalse(recovery)
    with self.assertRaises(backup.SegmentBusy):backup.reserve(self.db,j2,d,item)
    self.db.close();self.db=database.open_db(self.db_path);self.addCleanup(self.db.close)
    backup.recover_claims(self.db);self.assertEqual(self.db.execute('SELECT state,owner FROM backup_segments').fetchone(),('pending',None))
    @contextlib.contextmanager
    def fail(_):raise OSError('network down');yield
    with self.assertRaises(OSError):self.send(self.config,j1,'event-1',d,item,connect=fail)
    self.assertEqual(self.db.execute('SELECT state,owner FROM backup_segments').fetchone(),('pending',None))
    @contextlib.contextmanager
    def recovered(dest):
        with self.connect(dest) as remote:
            class Inspect:
                def inspect(inner,*args,**kwargs):return remote.inspect(*args,**kwargs)
                def upload(inner,path,reader,size,check):
                    self.assertTrue(reader.recover_existing);remote.upload(path,reader,size,check)
            yield Inspect()
    self.send(self.config,j2,'event-2',d,item,connect=recovered);self.process(j1);self.process(j2)
    self.assertEqual(self.db.execute('SELECT state,attempts FROM backup_segments').fetchone(),('completed',3));self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),1)
 def test_incident_validation_idempotency_and_migration(self):
    jid=self.enqueue();self.assertEqual(backup.status(self.db,jid)['incident_id'],self.data['event_id']);self.assertEqual(backup.enqueue(self.db,self.db_path,self.auth,{**self.data,'incident_id':self.data['event_id']})['job_id'],jid)
    for value in ('../escape','',None,42):
        with self.assertRaises(ValueError):backup.validate({**self.data,'incident_id':value},self.now)
    with self.assertRaises(backup.Conflict):backup.enqueue(self.db,self.db_path,self.auth,{**self.data,'incident_id':'different'})
    # Construct a v17 job with the original idempotency hash, then migrate.
    oldpath=self.base/'legacy.sqlite'
    with contextlib.closing(database.open_db(oldpath,create=True)) as old:
        security.initialize(old)
        with patch.dict(database.MIGRATIONS,{k:v for k,v in database.MIGRATIONS.items() if k<=17},clear=True):database.migrate(old)
        archive.initialize(old);jobs.initialize(old);cipher,key=backup.key_file(oldpath)
        d=backup.destination(self.data['destination']);eid=self.data['event_id'];start=self.data['start'];end=self.data['end'];digest=hmac.new(key,backup.dumps([eid,start,end,[1],d]).encode(),hashlib.sha256).hexdigest()
        with old:
            old.execute('INSERT INTO system_settings(key,value) VALUES(?,?)',(backup.TOKEN_KEY,security.token_hash(self.token)))
            old.execute("INSERT INTO backup_jobs(id,event_id,request_hash,start,end,created,updated,expires,next_attempt,status,credentials,protocol) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",('legacy',eid,digest,start,end,self.now,self.now,self.now+86400,self.now,'queued',cipher.encrypt(backup.dumps(d).encode()),'ftp'))
            old.execute("INSERT INTO backup_cameras VALUES('legacy',1,'cam')")
        database.migrate(old);database.migrate(old)
        self.assertEqual(backup.enqueue(old,oldpath,self.auth,self.data)['job_id'],'legacy');self.assertEqual(backup.job_scope(old,'legacy'),(eid,None));self.assertEqual(backup.manifest_path(d,'legacy',eid,eid,None),backup.remote_path(d,'legacy',eid,'manifest.json'))
 def test_replaced_source_is_not_reused(self):
    rel=self.add();j1=self.incident('event-1');self.process(j1);self.process(j1)
    p=self.root/rel;p.write_bytes(b'changed MP4 payload');st=p.stat()
    with self.db:self.db.execute('UPDATE recordings SET file_size=?,mtime_ns=? WHERE relative_path=?',(st.st_size,st.st_mtime_ns,rel))
    j2=self.incident('event-2');self.process(j2);self.process(j2)
    first=backup.status(self.db,j1)['manifest']['files'][0];second=backup.status(self.db,j2)['manifest']['files'][0]
    self.assertNotEqual(first['segment_id'],second['segment_id']);self.assertNotEqual(first['remote_path'],second['remote_path']);self.assertEqual(backup.status(self.db,j2)['reused_files'],0)
 def test_http_and_https_bearer_wsgi(self):
    app=Application(self.db_path,self.root,self.base/'exports',allowed_origin='https://nvr.example',archive_lock=self.config.archive_lock,trust_client_header=True)
    def call(path,method='POST',data=None,auth=self.auth,extra=None):
        raw=json.dumps(data).encode() if data is not None else b'';env={'PATH_INFO':path,'REQUEST_METHOD':method,'CONTENT_LENGTH':str(len(raw)),'CONTENT_TYPE':'application/json','wsgi.input':io.BytesIO(raw),'REMOTE_ADDR':'127.0.0.1','HTTP_AUTHORIZATION':auth}
        env.update(extra or {});response={};body=b''.join(app(env,lambda status,headers:response.update(status=status)))
        return response['status'],json.loads(body)
    lan={'HTTP_X_SUNHILL_LAN_ORIGIN':'http://192.168.1.1','HTTP_X_SUNHILL_CLIENT_IP':'192.168.1.2','HTTP_HOST':'192.168.1.1'}
    for extra in ({},lan):
        self.assertEqual(call('/api/v1/backup',data=self.data,auth='',extra=extra)[0],'401 Unauthorized')
        self.assertEqual(call('/api/v1/backup',data=self.data,auth='Bearer invalid',extra=extra)[0],'401 Unauthorized')
    code,result=call('/api/v1/backup',data=self.data,extra=lan);self.assertEqual(code,'202 Accepted');jid=result['job_id'];self.assertNotIn('VERY-SECRET-PASSWORD',json.dumps(result))
    self.assertEqual(call('/api/v1/backup',data=self.data)[1]['job_id'],jid)
    for extra in ({},lan):
        self.assertEqual(call('/api/v1/backup/'+jid,'GET',extra=extra)[1]['status'],'queued')
        self.assertEqual(call('/api/v1/backup/'+jid,'DELETE',auth='',extra=extra)[0],'401 Unauthorized')
    self.assertEqual(call('/api/v1/backup/'+jid,'DELETE',extra=lan)[1]['status'],'cancelled')

 def add_camera_recording(self,cid,name,offset=0,duration=60,filename='20261208T093331+0100.mp4',day='2026/12/08',contents=None):
    slug='cam' if cid==1 else f'cam-{cid}'
    with self.db:
        self.db.execute('INSERT OR IGNORE INTO cameras VALUES(?,?,?,1)',(cid,slug,name))
        self.db.execute('UPDATE cameras SET name=? WHERE id=?',(name,cid))
        self.db.execute("INSERT OR IGNORE INTO camera_details(camera_id,main_url,record_mode) VALUES(?,'rtsp://x','rtsp')",(cid,))
    rel=f'{slug}/{day}/{filename}';p=self.root/rel;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(contents if contents is not None else str(cid).encode());st=p.stat();start=(self.start+timedelta(seconds=offset)).isoformat()
    with self.db:self.db.execute('INSERT INTO recordings(relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?)',(rel,slug,start,start,duration,st.st_size,st.st_mtime_ns,1))
    return rel
 def finish(self,jid):
    for _ in range(10):
        self.process(jid)
        state=backup.status(self.db,jid)
        if state['status'] in backup.TERMINAL:return state
    self.fail(f'job did not finish: {state}')
 def test_flat_all_cameras_and_sanitization(self):
    names=['Salon','Brama','Studzienka','Góra domu','Drzwi wejściowe','Parking','Parking na bramę','Basen','Taras','Podwórko','Salon wejście']
    for cid,name in enumerate(names,1):self.add_camera_recording(cid,name)
    self.add_camera_recording(103,'Łazienka / ../ ściana\x01')
    self.sent['/archive/incident-1/.htaccess']=b'Options +Indexes\n'
    jid=self.incident('all',cameras='all');state=self.finish(jid)
    self.assertEqual(state['status'],'completed');self.assertEqual(state['files'],12)
    expected={f'/archive/incident-1/{backup.camera_directory(i,n)}/20261208T093331+0100.mp4' for i,n in enumerate(names,1)}|{'/archive/incident-1/103_Lazienka_sciana/20261208T093331+0100.mp4'}
    self.assertEqual({f['remote_path'] for f in state['manifest']['files']},expected)
    j2=self.incident('subset',cameras=[2,5,10]);self.assertEqual(self.finish(j2)['reused_files'],3)
    self.assertEqual(self.sent['/archive/incident-1/.htaccess'],b'Options +Indexes\n');self.assertEqual(backup.camera_directory(7,'../../***'),'07_Kamera')
    self.assertEqual(backup.camera_directory(2,'Brama'),'02_Brama');self.assertEqual(len(backup.camera_directory(2147483647,'A'*500)),180)
 def test_flat_camera_name_is_frozen_at_enqueue_and_across_reopen(self):
    self.add_camera_recording(1,'Łąka / brama',duration=120)
    j1=self.incident('event-1',end=(self.start+timedelta(seconds=30)).isoformat())
    with self.db:self.db.execute("UPDATE cameras SET name='Nowa nazwa' WHERE id=1")
    self.db.close();self.db=database.open_db(self.db_path);self.addCleanup(self.db.close)
    j2=self.incident('event-2',start=(self.start+timedelta(seconds=30)).isoformat(),end=(self.start+timedelta(seconds=120)).isoformat())
    self.assertEqual(self.finish(j1)['manifest']['files'][0]['remote_path'],'/archive/incident-1/01_Laka_brama/20261208T093331+0100.mp4')
    self.assertEqual(self.finish(j2)['reused_files'],1)
    self.data.update(incident_id='incident-2',event_id='event-3');j3=self.enqueue();self.assertIn('/01_Nowa_nazwa/',self.finish(j3)['manifest']['files'][0]['remote_path'])
 def test_flat_cross_year_collision_same_filename(self):
    self.start=datetime(2025,12,31,23,59,tzinfo=timezone.utc);self.data.update(start=self.start.isoformat(),end=(self.start+timedelta(seconds=120)).isoformat())
    filename='20261208T093331+0100.mp4'
    self.add_camera_recording(1,'Brama',filename=filename,day='2025/12/31',contents=b'first')
    self.add_camera_recording(1,'Brama',offset=60,filename=filename,day='2026/01/01',contents=b'other')
    jid=self.incident('event-1');result=self.finish(jid);self.assertEqual(result['status'],'completed')
    files=result['manifest']['files'];self.assertEqual(len(files),2)
    self.assertEqual({self.sent[f['remote_path']] for f in files},{b'first',b'other'})
    self.assertEqual(len({f['remote_path'] for f in files}),2)
    self.assertTrue(any(f['remote_path'].endswith('_'+f['segment_id'][:8]+'.mp4') for f in files))
    self.assertTrue(any(f['remote_path'].endswith('/'+filename) for f in files))
    self.assertTrue(all('/01_Brama/' in f['remote_path'] for f in files))
    j2=self.incident('event-2');self.assertEqual(self.finish(j2)['reused_files'],2)
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),2)
 def test_alias_parallel_and_after_rotation(self):
    rel=self.add();j1=self.incident('event-1');d1=backup.destination(self.data['destination']);d2={**d1,'host':'alias.example'};j2=self.incident('event-2',destination=d2)
    item=backup.discover(self.db,j1,self.start,self.start+timedelta(seconds=60))[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(self.send,self.config,j,'event',d,item,connect=self.connect) for j,d in ((j1,d1),(j2,d2))]
        for f in futures:f.result(10)
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),1)
    self.assertEqual(sum(backup.status(self.db,j)['reused_files'] for j in (j1,j2)),1)
    self.assertEqual(self.finish(j1)['status'],'completed');self.assertEqual(self.finish(j2)['status'],'completed')
    (self.root/rel).unlink()
    with self.db:self.db.execute('DELETE FROM recordings WHERE relative_path=?',(rel,))
    j3=self.incident('event-3',destination={**d1,'host':'third.example','protocol':'sftp','port':22,'host_key_fingerprint':'SHA256:'+'A'*43});self.assertEqual(self.finish(j3)['reused_files'],1)
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),1)
 def test_alias_collision_and_independent_target(self):
    self.add(contents=b'first');j1=self.incident('event-1');f1=self.finish(j1)['manifest']['files'][0];d=self.data['destination']
    p=self.root/f1['path'];p.write_bytes(b'other');st=p.stat()
    with self.db:self.db.execute('UPDATE recordings SET file_size=?,mtime_ns=? WHERE relative_path=?',(st.st_size,st.st_mtime_ns,f1['path']))
    j2=self.incident('event-2',destination={**d,'host':'alias.example'});f2=self.finish(j2)['manifest']['files'][0]
    self.assertNotEqual(f1['remote_path'],f2['remote_path']);self.assertEqual(self.sent[f1['remote_path']],b'first');self.assertEqual(self.sent[f2['remote_path']],b'other')
    # A third alias finds the already suffixed object, not another name.
    j3=self.incident('event-3',destination={**d,'host':'another.example'});self.assertEqual(self.finish(j3)['manifest']['files'][0]['remote_path'],f2['remote_path'])
    # Simulate another physical filesystem at exactly the same path.
    old=self.sent;self.sent={};j4=self.incident('event-4',destination={**d,'host':'independent.example'});f4=self.finish(j4)['manifest']['files'][0]
    self.assertEqual(f4['remote_path'],f1['remote_path']);self.assertEqual(self.sent[f4['remote_path']],b'other');self.assertEqual(old[f1['remote_path']],b'first')
 def test_migration_18_active_and_completed_segments_keep_layout(self):
    # Recreate the genuine v18 schema before running the new migration.
    cipher,_=backup.key_file(self.db_path,create=True);rel=self.add();d=backup.destination(self.data['destination']);scope=backup.destination_key(d)
    with self.db:
        self.db.execute('DROP TABLE backup_incident_cameras');self.db.execute('DROP TABLE backup_incidents')
        self.db.execute('DROP INDEX idx_backup_segment_remote');self.db.execute('DROP INDEX idx_backup_segment_alias')
        self.db.execute('ALTER TABLE backup_segments DROP COLUMN path_finalized');self.db.execute('ALTER TABLE backup_segments DROP COLUMN expected_sha256');self.db.execute('DELETE FROM schema_migrations WHERE version=19')
        self.db.execute("INSERT INTO backup_jobs(id,event_id,request_hash,start,end,created,updated,expires,next_attempt,status,protocol,incident_id,destination_key) VALUES('old','old','hash',?,?,?,?,?,?,'completed','ftp','incident-1','scope')",(self.data['start'],self.data['end'],self.now,self.now,self.now+86400,self.now))
        self.db.execute("INSERT INTO backup_segments(incident_id,destination_key,segment_id,camera_id,slug,recording_id,relative_path,start,end,size,mtime_ns,remote_path,state,sha256) VALUES('incident-1','scope','old-id',1,'cam',123,'cam/old.mp4',?,?,1,0,'/archive/incident-1/segments/scope/old-id/cam/old.mp4','completed','hash')",(self.data['start'],self.data['end']))
        self.db.execute("INSERT INTO backup_jobs(id,event_id,request_hash,start,end,created,updated,expires,next_attempt,status,credentials,protocol,incident_id,destination_key) VALUES('old-active','old-active','hash2',?,?,?,?,?,?,'queued',?,'ftp','incident-1',?)",(self.data['start'],self.data['end'],self.now,self.now,self.now+86400,self.now,cipher.encrypt(backup.dumps(d).encode()),scope))
        self.db.execute("INSERT INTO backup_cameras VALUES('old-active',1,'cam')")
        item=backup.discover(self.db,'old-active',self.start,self.start+timedelta(seconds=60))[0];sid=backup.segment_key(item);cid,path,_,_,size,mtime,identity,rid,slug,first,last=item
        old_remote=backup.shared_path(d,'incident-1',scope,sid,path)
        self.db.execute("INSERT INTO backup_segments(incident_id,destination_key,segment_id,camera_id,slug,recording_id,relative_path,start,end,size,mtime_ns,identity,remote_path,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending')",('incident-1',scope,sid,cid,slug,rid,path,first,last,size,mtime,backup.dumps(identity) if identity else None,old_remote))
    database.migrate(self.db);database.migrate(self.db)
    self.assertEqual(backup.layout(self.db,'incident-1'),1)
    self.assertEqual(self.db.execute("SELECT remote_path,path_finalized,sha256 FROM backup_segments WHERE segment_id='old-id'").fetchone(),('/archive/incident-1/segments/scope/old-id/cam/old.mp4',1,'hash'))
    self.assertEqual(self.finish('old-active')['manifest']['files'][0]['remote_path'],old_remote)
    jid=self.incident('new-event');self.assertEqual(self.finish(jid)['manifest']['files'][0]['remote_path'],old_remote)
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),1)
    self.data.update(incident_id='incident-2',event_id='brand-new');self.assertIn('/01_Camera/',self.finish(self.enqueue())['manifest']['files'][0]['remote_path'])
 def test_recovery_after_remote_publication_without_local_source(self):
    rel=self.add();jid=self.incident('event-1');d=backup.destination(self.data['destination']);item=backup.discover(self.db,jid,self.start,self.start+timedelta(seconds=60))[0]
    @contextlib.contextmanager
    def lose_ack(dest):
        with self.connect(dest) as remote:
            class Crash:
                def inspect(inner,*a,**kw):return remote.inspect(*a,**kw)
                def upload(inner,*a,**kw):remote.upload(*a,**kw);raise OSError('lost ack')
            yield Crash()
    with self.assertRaises(OSError):self.send(self.config,jid,'event-1',d,item,connect=lose_ack)
    stored=self.db.execute('SELECT remote_path,path_finalized,expected_sha256,state FROM backup_segments').fetchone();self.assertEqual(stored[1:],(1,hashlib.sha256(b'original-MP4').hexdigest(),'pending'))
    (self.root/rel).unlink()
    with self.db:self.db.execute('DELETE FROM recordings WHERE relative_path=?',(rel,))
    self.db.close();self.db=database.open_db(self.db_path);self.addCleanup(self.db.close);backup.recover_claims(self.db)
    result=self.finish(jid);self.assertEqual(result['status'],'completed');self.assertEqual(result['manifest']['files'][0]['remote_path'],stored[0]);self.assertEqual(result['reused_files'],0);self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),1)

 def test_worker_process_crash_during_stor_and_after_rename(self):
    import subprocess,sys
    from test_backup_transport import ftp_server
    raw=os.urandom(600000);self.add(contents=raw)
    code='''import contextlib,json,os,sys
from pathlib import Path
from types import SimpleNamespace
from sunhill_nvr import backup,backup_transport,database,export_service
base=Path(sys.argv[1]);jid=sys.argv[2];d=json.loads(sys.argv[3]);phase=sys.argv[4]
config=SimpleNamespace(database=base/'db.sqlite',archive=base/'archive',archive_lock=base/'lock',minimum_free=0,free_buffer=0)
backup_transport.address=lambda *a:'127.0.0.1'
original=backup_transport.FTP.upload
def crash(client,path,reader,size,check):
    if phase=='during':
        previous=reader.read
        def read(n=-1):
            if reader.size:os._exit(77)
            return previous(n)
        reader.read=read
    original(client,path,reader,size,check)
    os._exit(77)
backup_transport.FTP.upload=crash
with contextlib.closing(database.open_db(config.database)) as db:
    row=backup.status(db,jid);start,end=map(export_service.parse_instant,(row['start'],row['end']));item=backup.discover(db,jid,start,end)[0]
backup.upload_file(config,jid,row['event_id'],d,item,guard_factory=lambda *_:lambda:True)
'''
    with ftp_server('plain') as server,patch('sunhill_nvr.backup_transport.address',return_value='127.0.0.1'):
        d=backup.destination({**self.data['destination'],'host':'localhost','port':server.server_address[1]})
        for phase in ('during','after'):
            with self.subTest(phase=phase):
                self.data.update(incident_id='crash-'+phase,event_id='crash-'+phase,destination=d);jid=self.enqueue()
                child=subprocess.run([sys.executable,'-c',code,str(self.base),jid,json.dumps(d),phase],env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]/'src')},capture_output=True,timeout=20)
                self.assertEqual(child.returncode,77,child.stderr.decode())
                remote,state,finalized,expected=self.db.execute('SELECT remote_path,state,path_finalized,expected_sha256 FROM backup_segments WHERE incident_id=?',('crash-'+phase,)).fetchone()
                self.assertEqual((state,finalized),('uploading',1))
                if phase=='during':self.assertNotIn(remote,server.files);self.assertIsNone(expected)
                else:self.assertEqual(server.files[remote],raw);self.assertEqual(expected,hashlib.sha256(raw).hexdigest())
                backup.recover_claims(self.db)
                for _ in range(3):backup.process(self.config,self.db,jid,connect=backup_transport.connect,send_file=self.send)
                result=backup.status(self.db,jid);self.assertEqual(result['status'],'completed');self.assertEqual(result['manifest']['files'][0]['remote_path'],remote)
                self.assertEqual(server.files[remote],raw);self.assertNotIn(remote+'.part',server.files)
                self.assertEqual(server.stores.count(remote+'.part'),2 if phase=='during' else 1)

 def test_distinct_segments_keep_four_concurrent_transfers(self):
    for i in range(4):self.add(offset=i*60,name=f'120{i:02d}0.mp4')
    jid=self.incident('event-1',end=(self.start+timedelta(seconds=240)).isoformat());d=backup.destination(self.data['destination'])
    items=backup.discover(self.db,jid,self.start,self.start+timedelta(seconds=240));self.assertEqual(len(items),4)
    barrier=threading.Barrier(4)
    @contextlib.contextmanager
    def blocked(dest):
        with self.connect(dest) as remote:
            class Hold:
                def inspect(inner,*a,**kw):return remote.inspect(*a,**kw)
                def upload(inner,*a,**kw):barrier.wait(5);remote.upload(*a,**kw)
            yield Hold()
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks=[pool.submit(self.send,self.config,jid,'event-1',d,item,connect=blocked) for item in items]
        for task in tasks:task.result(10)
    self.assertEqual(self.finish(jid)['files'],4)
 def test_collision_reservation_survives_retry_even_if_original_name_becomes_free(self):
    self.add();jid=self.incident('event-1');d=backup.destination(self.data['destination']);item=backup.discover(self.db,jid,self.start,self.start+timedelta(seconds=60))[0]
    plain='/archive/incident-1/01_Camera/120000.mp4';self.sent[plain]=b'conflict'
    @contextlib.contextmanager
    def fail(dest):
        with self.connect(dest) as remote:
            class Crash:
                def inspect(inner,*a,**kw):return remote.inspect(*a,**kw)
                def upload(inner,*a,**kw):raise OSError('network lost after reservation')
            yield Crash()
    with self.assertRaises(OSError):self.send(self.config,jid,'event-1',d,item,connect=fail)
    reserved,finalized=self.db.execute('SELECT remote_path,path_finalized FROM backup_segments').fetchone();self.assertEqual(finalized,1);self.assertEqual(reserved,plain[:-4]+'_'+backup.segment_key(item)[:8]+'.mp4')
    del self.sent[plain];self.db.close();self.db=database.open_db(self.db_path);self.addCleanup(self.db.close);backup.recover_claims(self.db)
    self.assertEqual(self.finish(jid)['manifest']['files'][0]['remote_path'],reserved);self.assertNotIn(plain,self.sent)
 def test_failed_migration_rolls_back_without_changes(self):
    oldpath=self.base/'migration.sqlite'
    with contextlib.closing(database.open_db(oldpath,create=True)) as db:
        security.initialize(db)
        with patch.dict(database.MIGRATIONS,{k:v for k,v in database.MIGRATIONS.items() if k<=18},clear=True):database.migrate(db)
        before=db.execute('SELECT name,sql FROM sqlite_master ORDER BY name').fetchall()
        with patch.dict(database.MIGRATIONS,{19:database.MIGRATIONS[19]+'; INVALID_SQL;'}):
            with self.assertRaises(sqlite3.OperationalError):database.migrate(db)
        self.assertEqual(db.execute('SELECT name,sql FROM sqlite_master ORDER BY name').fetchall(),before)
        database.migrate(db);self.assertEqual(db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0],19)

 def test_apache_autoindex_without_nvr_or_ha(self):
    import shutil,socket,subprocess,urllib.request
    apache=shutil.which('apache2');modules=Path('/usr/lib/apache2/modules')
    if not apache or not all((modules/f'mod_{n}.so').exists() for n in ('mpm_event','authz_core','autoindex','dir','mime')):self.skipTest('Apache modules unavailable')
    self.add_camera_recording(1,'Salon');self.add_camera_recording(2,'Brama');jid=self.incident('event-1',cameras='all');self.assertEqual(self.finish(jid)['status'],'completed')
    # Copy the independent external filesystem to a standalone HTTP document root.
    self.base.chmod(0o755);www=self.base/'www';www.mkdir(mode=0o755)
    for path,data in self.sent.items():
        p=www/path.lstrip('/');p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);p.chmod(0o644)
    incident=www/'archive/incident-1';(incident/'.htaccess').write_text('Options +Indexes\n')
    for p in www.rglob('*'):
        if p.is_dir():p.chmod(0o755)
    with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    conf=self.base/'apache.conf';conf.write_text(f'''ServerRoot "{self.base}"
ServerName localhost
Listen 127.0.0.1:{port}
PidFile "{self.base}/apache.pid"
ErrorLog "{self.base}/apache-error.log"
LoadModule mpm_event_module "{modules}/mod_mpm_event.so"
LoadModule authz_core_module "{modules}/mod_authz_core.so"
LoadModule autoindex_module "{modules}/mod_autoindex.so"
LoadModule dir_module "{modules}/mod_dir.so"
LoadModule mime_module "{modules}/mod_mime.so"
TypesConfig /etc/mime.types
User www-data
Group www-data
StartServers 1
ServerLimit 1
ThreadLimit 4
ThreadsPerChild 4
MinSpareThreads 1
MaxSpareThreads 4
MaxRequestWorkers 4
DocumentRoot "{www}"
<Directory "{www}">
  Require all granted
  AllowOverride Options
  Options -Indexes
  DirectoryIndex disabled
</Directory>
''')
    self.db.close() # No NVR database or API access is used by Apache.
    proc=subprocess.Popen([apache,'-f',str(conf),'-DFOREGROUND'],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    try:
        url=f'http://127.0.0.1:{port}/archive/incident-1/'
        for _ in range(50):
            try:
                with urllib.request.urlopen(url,timeout=1) as response:listing=response.read().decode();break
            except OSError:
                if proc.poll() is not None:self.fail(proc.stderr.read().decode())
                time.sleep(.05)
        else:self.fail('Apache did not start')
        self.assertIn('01_Salon/',listing);self.assertIn('02_Brama/',listing);self.assertIn('events/',listing);self.assertNotIn('segments/',listing)
        with urllib.request.urlopen(url+'02_Brama/',timeout=2) as response:self.assertIn('20261208T093331+0100.mp4',response.read().decode())
        with urllib.request.urlopen(url+'02_Brama/20261208T093331+0100.mp4',timeout=2) as response:self.assertEqual(response.read(),b'2')
        self.assertEqual((incident/'.htaccess').read_text(),'Options +Indexes\n')
    finally:
        proc.terminate();proc.communicate(timeout=10)

 def test_actual_ftp_alias_and_relative_absolute_destination(self):
    from test_backup_transport import ftp_server
    raw=os.urandom(600000);self.add(contents=raw)
    with ftp_server('plain') as server,patch('sunhill_nvr.backup_transport.address',return_value='127.0.0.1'):
        d=backup.destination({**self.data['destination'],'host':'first.example','port':server.server_address[1]});j1=self.incident('event-1',destination=d)
        d2={**d,'host':'alias.example','directory':'archive'};j2=self.incident('event-2',destination=d2)
        for jid in (j1,j2):
            for _ in range(3):backup.process(self.config,self.db,jid,connect=backup_transport.connect,send_file=self.send)
            self.assertEqual(backup.status(self.db,jid)['status'],'completed')
        first=backup.status(self.db,j1)['manifest']['files'][0];second=backup.status(self.db,j2)['manifest']['files'][0]
        self.assertEqual(first['remote_path'].lstrip('/'),second['remote_path']);self.assertEqual(second['sha256'],first['sha256']);self.assertTrue(second['reused']);self.assertEqual(server.stores.count(first['remote_path']+'.part'),1)
 def test_distinct_native_filenames_across_calendar_boundary(self):
    self.start=datetime(2025,12,31,23,59,tzinfo=timezone.utc);self.data.update(start=self.start.isoformat(),end=(self.start+timedelta(seconds=120)).isoformat())
    names=['20251231T235900+0000.mp4','20260101T000000+0000.mp4']
    self.add_camera_recording(1,'Brama',filename=names[0],day='2025/12/31');self.add_camera_recording(1,'Brama',offset=60,filename=names[1],day='2026/01/01')
    result=self.finish(self.incident('event-1'));self.assertEqual(result['status'],'completed');self.assertEqual([f['remote_path'] for f in result['manifest']['files']],[f'/archive/incident-1/01_Brama/{name}' for name in names])

 def finish_coverage(self,jid):
    for _ in range(20):
        self.process(jid,now=self.now+1000)
        state=backup.status(self.db,jid)
        if state['status'] in backup.TERMINAL:return state
    self.fail(f'job did not finish: {state}')
 def test_production_coverage_five_jobs_and_notifications(self):
    # Synthetic reproduction of reported durations, not original manifests.
    for cid,gap1,gap2 in [(2,8187,781750),(6,13000,0),(7,0,0),(10,172062,0)]:
        for i in range(5):
            gap=gap1 if i==1 else gap2 if i==4 else 0
            self.add_camera_recording(cid,f'Camera {cid}',offset=i*60+gap/1e6,duration=60-gap/1e6,filename=f'120{i:02d}00.mp4')
    jobs_=[]
    for eid,cameras,offset,expected in [('main',[2,6,7],0,21187),('yard-1',[10],0,172062),('parking',[6],30,13000),('yard-2',[10],30,172062),('gate',[2],30,789937)]:
        jid=self.incident(eid,cameras=cameras,start=(self.start+timedelta(seconds=offset)).isoformat(),end=(self.start+timedelta(seconds=offset+240)).isoformat());jobs_.append((jid,expected))
    for jid,expected in jobs_:
        state=self.finish_coverage(jid);self.assertEqual(state['status'],'completed');r=state['manifest']
        self.assertEqual(sum(round(c['total_gap_seconds']*1e6) for c in r['coverage']),expected)
        self.assertTrue(all(c['complete'] for c in r['coverage']));self.assertTrue(r['gaps']);self.assertFalse(r['unresolved_transfers'])
        self.assertEqual(json.loads(next(v for p,v in self.sent.items() if p.endswith(jid+'/manifest.json'))),r)
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),19)
    self.assertGreater(sum(backup.status(self.db,j)['reused_files'] for j,_ in jobs_),0)
    delivered=[]
    def sender(url,token,**kwargs):delivered.append(json.loads(home_assistant.build_request(url,token,**kwargs).data))
    health_service.deliver(self.db,send=sender)
    self.assertEqual(sum(n['state']=='backup_completed' for n in delivered),5);self.assertFalse(any(n['state']=='backup_incomplete' for n in delivered))
 def test_coverage_wait_preserved_and_restart(self):
    self.data['end']=(self.start+timedelta(seconds=240)).isoformat()
    self.add(duration=119.827938);self.add(offset=120,duration=120,name='120200.mp4');jid=self.enqueue()
    near_end=int(self.start.timestamp())+241
    self.process(jid,now=near_end);self.process(jid,now=near_end)
    self.assertEqual(backup.status(self.db,jid)['status'],'waiting');self.assertEqual(len(self.uploads),2)
    self.db.close();self.db=database.open_db(self.db_path);self.addCleanup(self.db.close);backup.recover_claims(self.db)
    state=self.finish_coverage(jid);self.assertEqual(state['status'],'completed');self.assertEqual(state['manifest']['coverage'][0]['total_gap_seconds'],.172062)
    self.assertEqual(state['manifest']['gaps'],[{'camera_id':1,'start':(self.start+timedelta(seconds=119.827938)).isoformat(),'end':(self.start+timedelta(seconds=120)).isoformat()}])
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),2)
 def test_missing_camera_in_multi_camera_job(self):
    self.data['end']=(self.start+timedelta(seconds=240)).isoformat()
    for cid in range(1,12):self.add_camera_recording(cid,f'Camera {cid}',duration=240)
    with self.db:self.db.execute("DELETE FROM recordings WHERE camera='cam-11'")
    jid=self.incident('all',cameras='all');r=self.finish_coverage(jid);self.assertEqual(r['status'],'incomplete');self.assertEqual(len(r['manifest']['coverage']),11)
    self.assertEqual([c['camera_id'] for c in r['manifest']['coverage'] if not c['complete']],[11])
 def test_failed_transfer_lost_source_blocks_even_full_coverage(self):
    self.add();lost=self.add(offset=20,duration=.5,name='short.mp4');jid=self.enqueue()
    def fail_one(config,jid,eid,d,item,**kwargs):
        if item[1]==lost:raise backup_transport.TransferError('test failure')
        return self.send(config,jid,eid,d,item,**kwargs)
    backup.process(self.config,self.db,jid,connect=self.connect,send_file=fail_one)
    self.assertEqual(backup.status(self.db,jid)['status'],'retrying')
    (self.root/lost).unlink()
    with self.db:self.db.execute('DELETE FROM recordings WHERE relative_path=?',(lost,))
    self.db.close();self.db=database.open_db(self.db_path);self.addCleanup(self.db.close)
    self.process(jid,now=self.now+1000);self.assertEqual(backup.status(self.db,jid)['status'],'retrying')
    report=backup.manifest(self.db,jid);self.assertEqual(report['gaps'],[]);self.assertTrue(report['coverage'][0]['within_tolerance']);self.assertFalse(report['coverage'][0]['complete']);self.assertEqual(report['unresolved_transfers'],[lost])
    expires=self.db.execute('SELECT expires FROM backup_jobs WHERE id=?',(jid,)).fetchone()[0]
    self.process(jid,now=expires);self.assertEqual(backup.status(self.db,jid)['status'],'failed')
    self.assertFalse(any(p.endswith('manifest.json') for p in self.uploads))
 def test_deduplicated_file_resolves_stale_attempt(self):
    rel=self.add(duration=29.99);self.add(offset=30,duration=30,name='120030.mp4')
    j1=self.incident('first');j2=self.incident('second')
    with self.db:self.db.execute('INSERT INTO backup_attempts VALUES(?,?,?,1)',(j2,rel,self.now+300))
    r1=self.finish_coverage(j1);r2=self.finish_coverage(j2)
    self.assertEqual(r1['status'],'completed');self.assertEqual(r2['status'],'completed');self.assertEqual(r2['reused_files'],2);self.assertFalse(r2['manifest']['unresolved_transfers']);self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),2)
 def test_manifest_transfer_failure_does_not_complete(self):
    self.add(duration=29.99);self.add(offset=30,duration=30,name='120030.mp4');jid=self.enqueue();self.process(jid)
    @contextlib.contextmanager
    def fail(_):raise backup_transport.DestinationUnavailable('offline');yield
    backup.process(self.config,self.db,jid,connect=fail,send_file=self.send,now=self.now+1000)
    self.assertEqual(backup.status(self.db,jid)['status'],'retrying');self.assertIsNone(backup.status(self.db,jid)['manifest'])
    r=self.finish_coverage(jid);self.assertEqual(r['status'],'completed');self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),2)
 def test_missing_segment_and_edge_gaps_end_to_end(self):
    self.data['end']=(self.start+timedelta(seconds=240)).isoformat()
    # Camera 1: genuine 60-second missing segment. Camera 2: tiny leading
    # gap. Camera 3: tiny trailing gap. All are independently incomplete.
    self.add_camera_recording(1,'Missing segment',duration=60,filename='first.mp4')
    self.add_camera_recording(1,'Missing segment',offset=120,duration=120,filename='last.mp4')
    self.add_camera_recording(2,'Leading gap',offset=.000001,duration=239.999999,filename='first.mp4')
    self.add_camera_recording(3,'Trailing gap',duration=239.999999,filename='first.mp4')
    self.data['cameras']=[1,2,3];jid=self.enqueue();r=self.finish_coverage(jid)
    self.assertEqual(r['status'],'incomplete');self.assertEqual(r['files'],4)
    self.assertEqual([c['total_gap_seconds'] for c in r['manifest']['coverage']],[60,.000001,.000001])
    self.assertTrue(all(not c['complete'] for c in r['manifest']['coverage']))
    self.assertEqual(self.db.execute('SELECT state FROM pending_notifications ORDER BY rowid DESC LIMIT 1').fetchone()[0],'backup_incomplete')
 def test_parallel_jobs_with_tolerated_gap(self):
    self.add(duration=29.99);self.add(offset=30,duration=30,name='120030.mp4')
    ids=[self.incident(f'parallel-{i}') for i in range(4)]
    barrier=threading.Barrier(4)
    def run(jid):
        with contextlib.closing(database.open_db(self.db_path)) as db:
            barrier.wait(5)
            backup.process(self.config,db,jid,connect=self.connect,send_file=self.send,now=self.now+1000)
    with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(run,ids))
    for jid in ids:
        r=self.finish_coverage(jid);self.assertEqual(r['status'],'completed');self.assertEqual(r['manifest']['coverage'][0]['total_gap_seconds'],.01)
    self.assertEqual(len([p for p in self.uploads if p.endswith('.mp4')]),2)
 def test_old_terminal_manifest_not_reclassified(self):
    self.add(duration=30);jid=self.enqueue();self.process(jid);self.process(jid,now=self.now+1000)
    self.assertEqual(backup.status(self.db,jid)['status'],'incomplete')
    old=backup.status(self.db,jid)['manifest'];old.pop('coverage');old.pop('unresolved_transfers')
    with self.db:self.db.execute('UPDATE backup_jobs SET manifest_json=? WHERE id=?',(backup.dumps(old),jid))
    self.process(jid,now=self.now+2000);self.assertEqual(backup.status(self.db,jid)['manifest'],old);self.assertEqual(backup.status(self.db,jid)['status'],'incomplete')

class CoverageTests(unittest.TestCase):
 def evaluate(self,segments,seconds=240):
    start=datetime(2026,12,8,9,0,tzinfo=timezone.utc)
    intervals=[(start+timedelta(microseconds=a),start+timedelta(microseconds=b)) for a,b in segments]
    return backup.coverage_for(start,start+timedelta(seconds=seconds),intervals)
 def test_no_gaps_overlap_and_invalid_intervals(self):
    gaps,c=self.evaluate([(-100,100_000_000),(50_000_000,240_000_100),(250_000_000,260_000_000),(-20,-10),(10,10),(120_000_000,110_000_000)])
    self.assertEqual(gaps,[]);self.assertEqual(c['covered_seconds'],240);self.assertEqual(c['coverage_percent'],100);self.assertTrue(c['complete'])
    gaps,c=self.evaluate([(100,100),(200,100),(250_000_000,260_000_000)])
    self.assertEqual(c['covered_seconds'],0);self.assertEqual(c['total_gap_seconds'],240);self.assertEqual(len(gaps),1);self.assertFalse(c['complete'])
 def test_single_gap_production_and_boundaries(self):
    for seconds,gap,complete in [(240,8187,True),(240,13000,True),(240,172062,True),(240,781750,True),(240,1000000,True),(240,1000001,True),(240,2100000,True),(240,2400000,True),(240,2400001,False),(600,3000000,True),(600,3000001,False),(240,60_000_000,False)]:
        with self.subTest(seconds=seconds,gap_us=gap):
            gaps,c=self.evaluate([(0,60_000_000),(60_000_000+gap,seconds*1_000_000)],seconds)
            self.assertEqual(len(gaps),1);self.assertEqual(c['total_gap_seconds'],gap/1e6);self.assertEqual(c['max_gap_seconds'],gap/1e6)
            self.assertEqual(c['covered_seconds'],(seconds*1_000_000-gap)/1e6);self.assertEqual(c['coverage_percent'],(seconds*1_000_000-gap)*100/(seconds*1_000_000));self.assertEqual(c['complete'],complete)
 def test_combined_gaps_exact_threshold(self):
    for second,complete in [(1_199_999,True),(1_200_000,True),(1_200_001,False),(1_300_000,False)]:
        with self.subTest(second_gap=second):
            gaps,c=self.evaluate([(0,60_000_000),(61_200_000,120_000_000),(120_000_000+second,240_000_000)])
            self.assertEqual(len(gaps),2);self.assertEqual(c['complete'],complete);self.assertEqual(c['total_gap_tolerance_seconds'],2.4)
 def test_edges_and_missing_camera_never_tolerated(self):
    for intervals in [[],[(1,240_000_000)],[(0,239_999_999)],[(1,239_999_999)]]:
        with self.subTest(intervals=intervals):
            gaps,c=self.evaluate(intervals);self.assertFalse(c['complete']);self.assertTrue(c['leading_gap_seconds'] or c['trailing_gap_seconds']);self.assertTrue(gaps)
 def test_short_request_percentage_is_not_rounded(self):
    for gap,complete in [(10_000,True),(10_001,False)]:
        gaps,c=self.evaluate([(0,100_000),(100_000+gap,1_000_000)],1);self.assertEqual(c['complete'],complete)

if __name__=='__main__':unittest.main()
