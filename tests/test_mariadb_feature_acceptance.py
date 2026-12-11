"""Native MariaDB cross-feature acceptance, without real camera credentials."""
import contextlib
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timezone, timedelta
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from mariadb_fixture import NativeCase, namespace
from sunhill_nvr import (archive, backup, camera_events, cli, database,
    health_service, home_assistant, mariadb_snapshot, object_analytics, security,
    sql_dialect as sql, upgrade_database, upgrade_transaction)
from sunhill_nvr.release import ReleaseError
from sunhill_nvr.web import Application


class IsolationTests(unittest.TestCase):
    def test_feature_namespace_refuses_production_and_other_accounts(self):
        for base,user in [('sunhill_nvr','sunhill_nvr'),('sunhill_test_123_features','root'),
                          ('sunhill_test_0123456789ab_features','root'),
                          ('sunhill_test_0123456789ab_features','sunhill_lab_000000000000')]:
            with self.subTest(base=base,user=user),self.assertRaises(ValueError):namespace(base,user)
        self.assertRegex(namespace('sunhill_test_0123456789ab_features','sunhill_lab_0123456789ab'),
                         r'^sunhill_test_0123456789ab_features_[0-9a-f]{8}$')


class HATransportTests(unittest.TestCase):
    def test_http_retry_and_redirect_does_not_forward_token(self):
        requests=[];responses=[503,200,307]
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                requests.append((self.path,self.headers.get('Authorization'),json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                status=responses.pop(0);self.send_response(status)
                if status==307:self.send_header('Location','/redirect-target')
                self.end_headers()
        server=ThreadingHTTPServer(('127.0.0.1',0),Receiver)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            url=f'http://127.0.0.1:{server.server_port}'
            def send():home_assistant.send(url,'private-token',camera_id='backup',state='backup_completed',details={'job_id':7,'incident_id':'alarm','password':'must-not-leak'})
            with self.assertRaises(home_assistant.NotificationError):send()
            send()
            with self.assertRaises(home_assistant.NotificationError):send()
            self.assertEqual(requests,[('/api/events/sunhill_nvr','Bearer private-token',{'camera':'backup','state':'backup_completed','job_id':7,'incident_id':'alarm'})]*3)
            self.assertEqual(responses,[])
        finally:server.shutdown();server.server_close();thread.join(5)


class FeatureAcceptance(NativeCase):
    def setUp(self):
        super().setUp()
        self.root=self.lab_root;self.archive=self.root/'archive';self.archive.mkdir()
        self.state=self.root/'state';self.cfg=SimpleNamespace(database=self.state,mariadb=self.target,
                  archive=self.archive,archive_lock=self.root/'lock',minimum_free=0,free_buffer=0)
        self.now=int(time.time());self.start=datetime.fromtimestamp(self.now-600,timezone.utc)
        self.url='rtsp://camera.example/cam';self.token='A'*43
        with self.db:
            self.db.execute("INSERT INTO cameras VALUES(1,'cam','Brama',1)")
            self.db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,?,'rtsp')",(self.url,))
            for k,v in [(backup.TOKEN_KEY,security.token_hash(self.token)),('event_token_hash',security.token_hash(self.token)),('ha_enabled','1')]:
                sql.settings_set(self.db,k,v)
        self.admin=security.create_user(self.db,'admin','StrongTestPassword123!','admin')
        self.data={'event_id':'alarm-1','incident_id':'incident-1','cameras':[1],
                   'start':self.start.isoformat(),'end':(self.start+timedelta(seconds=60)).isoformat(),
                   'destination':{'protocol':'ftp','host':'backup.example','username':'alarm','password':'secret','directory':'/archive'}}

    def enqueue(self):return backup.enqueue(self.db,self.state,'Bearer '+self.token,self.data,now=self.now)['job_id']

    def test_backup_transition_uses_current_ha_configuration(self):
        # A committed configuration change must precede the worker's outbox
        # write. Do not rely on timing of thread startup to prove contention.
        jid=self.enqueue()
        for action in ('running','cancel'):
            if action=='cancel':
                with self.db:sql.settings_set(self.db,'ha_enabled','1')
            entered=threading.Event();original=sql.begin_write
            def observed(db,domain):
                if db is not self.db:entered.set()
                return original(db,domain)
            def transition():
                with contextlib.closing(database.open_db(self.target)) as other:
                    if action=='running':backup.set_state(other,jid,'running',now=self.now)
                    else:backup.cancel(other,jid,now=self.now)
            with ThreadPoolExecutor(1) as pool,patch.object(sql,'begin_write',side_effect=observed):
                with self.db:
                    original(self.db,'authorization')
                    future=pool.submit(transition)
                    self.assertTrue(entered.wait(2))
                    with self.assertRaises(TimeoutError):future.result(.2)
                    sql.settings_set(self.db,'ha_enabled','0')
                    health_service.invalidate_delivery(self.db)
                future.result(5)
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM pending_notifications').fetchone(),(0,))
        self.assertEqual(backup.status(self.db,jid)['status'],'cancelled')

    def test_real_ha_http_delivery_retry_and_incoming_event_api(self):
        # Actual TCP/HTTP receiver, not an actual HA installation.
        received=[];responses=[503,200,200]
        class Receiver(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                received.append((self.path,self.headers.get('Authorization'),body))
                self.send_response(responses.pop(0));self.end_headers()
        server=ThreadingHTTPServer(('127.0.0.1',0),Receiver)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with self.db:
                sql.settings_set(self.db,'ha_url',f'http://127.0.0.1:{server.server_port}')
                sql.settings_set(self.db,'ha_token','ha-private-token')
            jid=self.enqueue();backup.set_state(self.db,jid,'running',now=self.now)
            backup.set_state(self.db,jid,'completed',now=self.now)
            self.assertEqual(health_service.deliver(self.db),0)
            self.assertEqual(self.db.execute('SELECT state,attempts FROM pending_notifications ORDER BY id').fetchall(),[('backup_started',1),('backup_completed',0)])
            self.assertEqual(health_service.deliver(self.db),2)
            self.assertEqual([r[2]['state'] for r in received],['backup_started','backup_started','backup_completed'])
            self.assertTrue(all(path=='/api/events/sunhill_nvr' and auth=='Bearer ha-private-token' for path,auth,_ in received))
            self.assertEqual(received[-1][2]['incident_id'],'incident-1')
            self.assertNotIn('secret',json.dumps(received[-1][2]))
            self.assertEqual(self.db.execute('SELECT COUNT(*) FROM pending_notifications').fetchone(),(0,))
        finally:server.shutdown();server.server_close();thread.join(5)
        app=Application(self.state,self.archive,self.root/'exports',allowed_origin='https://nvr.example',archive_lock=self.cfg.archive_lock,database_target=self.target)
        payload={'camera':'cam','type':'person','time':datetime.fromtimestamp(self.now,timezone.utc).isoformat(),'box':[.1,.2,.3,.4],'zone':'brama'}
        def submit(data,token):
            raw=json.dumps(data).encode();environ={'PATH_INFO':'/api/integrations/events','REQUEST_METHOD':'POST','CONTENT_LENGTH':str(len(raw)),'CONTENT_TYPE':'application/json','wsgi.input':io.BytesIO(raw),'REMOTE_ADDR':'127.0.0.1','HTTP_AUTHORIZATION':'Bearer '+token}
            status={};result=b''.join(app(environ,lambda code,headers:status.update(code=code)))
            return status['code'],json.loads(result)
        self.assertEqual(submit(payload,'invalid')[0],'401 Unauthorized')
        self.assertEqual(submit({**payload,'box':[0,0,2,2]},self.token)[0],'400 Bad Request')
        for _ in range(2):self.assertEqual(submit(payload,self.token)[0],'202 Accepted')
        self.assertEqual(self.db.execute("SELECT source,event_type,zone FROM event_markers").fetchall(),[('home_assistant','person','brama')])
        with self.db:sql.settings_set(self.db,'event_token_hash',security.token_hash('B'*43))
        self.assertEqual(submit(payload,self.token)[0],'401 Unauthorized')

    def test_real_upgrade_and_rollback_preserves_all_feature_rows(self):
        # Native data: indexed media, native AI observations, encrypted backup
        # credentials, HA outbox, account and schema revision. Real snapshots
        # and upgrade transaction coordinator; service lifecycle is modeled.
        path=self.archive/'cam'/self.start.strftime('%Y/%m/%d')/self.start.strftime('%Y%m%dT%H%M%S+0000.mp4')
        path.parent.mkdir(parents=True);path.write_bytes(b'fixture-MP4');st=path.stat()
        archive.index_published(self.db,self.archive,path,'UTC',(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns),
              {'format':{'duration':60},'streams':[{'codec_type':'video'}]},mount_check=lambda:True)
        with patch('sunhill_nvr.workers.writes_permitted',return_value=True):
            self.assertTrue(object_analytics.snapshot(self.db,1,self.url,self.now*1000,[{'id':'1','kind':'person','box':[.1,.2,.3,.4]}],'test',received=self.now*1000))
            self.assertTrue(camera_events.snapshot(self.db,1,self.url,{'vehicle':True},'onvif-events',now=self.now))
        jid=self.enqueue();backup.set_state(self.db,jid,'running',now=self.now)
        cli.validate_database(self.cfg)
        before=self.root/'before.innodb.gz';upgrade_database.backup(self.cfg,before)
        versions=self.root/'releases';versions.mkdir();current=self.root/'current';manager=self.root/'manager';manager.mkdir(mode=0o700)
        for version in ('3.0.0','3.0.1','3.0.2','3.1.0'):
            directory=versions/version;directory.mkdir();(directory/'manifest.json').write_text('{}')
        current.symlink_to('releases/3.0.0')
        state={'fenced':False,'running':True}
        def fence():state['fenced']=True
        def unfence():state['fenced']=False
        def stop():state['running']=False
        def stopped():self.assertFalse(state['running']);self.assertTrue(state['fenced'])
        def start():state['running']=True
        def validate(candidate):
            if candidate.name=='3.0.2':
                with contextlib.closing(database.open_db(self.target)) as db,db:
                    db.execute("UPDATE cameras SET name='corrupt upgrade'")
                    db.execute('DELETE FROM pending_notifications')
                    db.execute('DELETE FROM event_markers')
                    db.execute('UPDATE schema_revision SET revision=999')
            cli.validate_database(self.cfg)
        ops=upgrade_transaction.Operations(fence,unfence,stop,stopped,start,lambda:state['running'] and state['fenced'],
              lambda p:upgrade_database.backup(self.cfg,p),lambda p:upgrade_database.restore(self.cfg,p),validate)
        upgrade_transaction.activate(versions,current,manager,'3.0.1',ops)
        self.assertEqual(current.resolve().name,'3.0.1')
        with self.assertRaisesRegex(ReleaseError,'previous version restored'):
            upgrade_transaction.activate(versions,current,manager,'3.0.2',ops)
        self.assertEqual(current.resolve().name,'3.0.1')
        after=self.root/'after.innodb.gz';upgrade_database.backup(self.cfg,after)
        with gzip.open(before,'rb') as a,gzip.open(after,'rb') as b:self.assertEqual(a.read(),b.read())
        self.assertEqual(path.read_bytes(),b'fixture-MP4')
        self.assertEqual(backup.status(self.db,jid)['status'],'running')
        self.assertEqual(state,{'fenced':False,'running':True})
        # A later same-schema upgrade can still proceed after rollback.
        upgrade_transaction.activate(versions,current,manager,'3.1.0',ops)
        self.assertEqual(current.resolve().name,'3.1.0')
        self.assertFalse(self.state.exists())

    def test_corrupt_native_snapshot_rolls_back_all_rows(self):
        jid=self.enqueue();snapshot=self.root/'valid.innodb.gz';upgrade_database.backup(self.cfg,snapshot)
        # Corrupt the logical stream after every table has been replaced, but
        # before the completion marker. Restore must roll back all DML.
        with gzip.open(snapshot,'rb') as src:raw=src.read()
        self.assertTrue(raw.endswith(b'{"complete":true}\n'))
        corrupt=self.root/'invalid.innodb.gz'
        with gzip.open(corrupt,'wb') as out:out.write(raw[:-len(b'{"complete":true}\n')])
        corrupt.chmod(0o600)
        with self.db:self.db.execute("UPDATE cameras SET name='live data'")
        with self.assertRaises(ValueError):upgrade_database.restore(self.cfg,corrupt)
        self.assertEqual(self.db.execute('SELECT name FROM cameras').fetchall(),[('live data',)])
        self.assertEqual(backup.status(self.db,jid)['status'],'queued')
