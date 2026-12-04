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
        def upload(inner,path,reader,size,check):
            check();data=b''.join(iter(lambda:reader.read(4),b''));self.assertEqual(size,len(data));self.sent[path]=data;self.uploads.append(path)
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

if __name__=='__main__':unittest.main()
