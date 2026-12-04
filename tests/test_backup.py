import contextlib
from datetime import datetime,timedelta,timezone
import hashlib,io,json,os,sqlite3,tempfile,time,unittest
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
    self.sent={}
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
            check();data=b''.join(iter(lambda:reader.read(4),b''));self.assertEqual(size,len(data));self.sent[path]=data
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
 def test_https_bearer_wsgi(self):
    app=Application(self.db_path,self.root,self.base/'exports',allowed_origin='https://nvr.example',archive_lock=self.config.archive_lock,trust_client_header=True)
    def call(path,method='POST',data=None,auth=self.auth,extra=None):
        raw=json.dumps(data).encode() if data is not None else b'';env={'PATH_INFO':path,'REQUEST_METHOD':method,'CONTENT_LENGTH':str(len(raw)),'CONTENT_TYPE':'application/json','wsgi.input':io.BytesIO(raw),'REMOTE_ADDR':'127.0.0.1','HTTP_AUTHORIZATION':auth}
        env.update(extra or {});response={};body=b''.join(app(env,lambda status,headers:response.update(status=status)))
        return response['status'],json.loads(body)
    self.assertEqual(call('/api/v1/backup',data=self.data,auth='')[0],'401 Unauthorized')
    self.assertEqual(call('/api/v1/backup',data=self.data,extra={'HTTP_X_SUNHILL_LAN_ORIGIN':'http://192.168.1.1','HTTP_X_SUNHILL_CLIENT_IP':'192.168.1.2','HTTP_HOST':'192.168.1.1'})[0],'403 Forbidden')
    code,result=call('/api/v1/backup',data=self.data);self.assertEqual(code,'202 Accepted');jid=result['job_id'];self.assertNotIn('VERY-SECRET-PASSWORD',json.dumps(result));self.assertEqual(call('/api/v1/backup/'+jid,'GET')[1]['status'],'queued');self.assertEqual(call('/api/v1/backup/'+jid,'DELETE')[1]['status'],'cancelled')

if __name__=='__main__':unittest.main()
