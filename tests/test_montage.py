"""Multi-camera export: ordered sources, complete coverage, ACL and real MP4."""
import contextlib, io, json, sqlite3, subprocess, tempfile, unittest
from pathlib import Path
from sys import path
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import archive,database,jobs,security,export_service,media
from sunhill_nvr.web import Application

class MontageTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.storage=self.root/'archive';self.storage.mkdir();self.exports=self.root/'exports';self.exports.mkdir()
        self.dbpath=self.root/'db';self.db=database.open_db(self.dbpath,create=True);self.addCleanup(self.db.close)
        security.initialize(self.db);database.migrate(self.db);archive.initialize(self.db);jobs.initialize(self.db)
        self.uid=security.create_user(self.db,'viewer','viewer-password','viewer')
        with self.db:
            for i in (1,2,4):
                self.db.execute('INSERT INTO cameras VALUES(?,?,?,1)',(i,f'cam{i}',f'Camera {i}'))
                self.db.execute('INSERT INTO camera_permissions VALUES(?,?,1)',(self.uid,i))
        self.session=security.authenticate(self.db,'viewer','viewer-password','client')
        self.app=Application(self.dbpath,self.storage,self.exports,allowed_origin='https://nvr.example',archive_lock=self.root/'archive.lock')
        self.payload={'montage':[{'camera_id':1,'start':'2026-11-21T18:09:00Z','end':'2026-11-21T18:09:02Z'}, {'camera_id':2,'start':'2026-11-21T18:09:02Z','end':'2026-11-21T18:09:04Z'}]}
    def call(self,url,method='GET',data=None,csrf=True):
        body=json.dumps(data).encode() if data is not None else b'';response={}
        env={'PATH_INFO':url,'REQUEST_METHOD':method,'CONTENT_TYPE':'application/json','CONTENT_LENGTH':str(len(body)),'REMOTE_ADDR':'192.0.2.1','HTTP_ORIGIN':'https://nvr.example','HTTP_COOKIE':'sunhill_session='+self.session.token,'HTTP_X_CSRF_TOKEN':self.session.csrf if csrf else '', 'wsgi.input':io.BytesIO(body)}
        result=b''.join(self.app(env,lambda status,headers:response.update(status=status,headers=headers)))
        return response['status'],result
    def source(self,cid,*,real=False,duration=4):
        file=self.storage/f'cam{cid}/2026/11/21/190900.mp4';file.parent.mkdir(parents=True,exist_ok=True)
        if real:
            color,dimensions,rate={1:('red','160x120','25'),2:('blue','320x180','15'),4:('lime','240x180','20')}[cid]
            args=['ffmpeg','-v','error','-f','lavfi','-i',f'color={color}:s={dimensions}:r={rate}:d={duration}']
            if cid==1:args+=['-f','lavfi','-i',f'sine=frequency=440:duration={duration}','-c:a','aac']
            args+=['-c:v','libx264','-threads','2','-pix_fmt','yuv420p','-t',str(duration),str(file)]
            subprocess.run(args,check=True)
        else:file.write_bytes(b'fake')
        info=file.stat()
        with self.db:self.db.execute('INSERT INTO recordings(relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,1)',(str(file.relative_to(self.storage)),f'cam{cid}','2026-11-21T19:09:00','2026-11-21T18:09:00+00:00',duration,info.st_size,info.st_mtime_ns))
        return file
    def test_api_validation_gap_and_acl(self):
        self.source(1);self.source(2,duration=3)
        status,body=self.call('/api/montage/preview','POST',self.payload);self.assertEqual(status,'200 OK');self.assertEqual(json.loads(body)['missing_seconds'],1)
        self.assertEqual(self.call('/api/montage/jobs','POST',self.payload)[0],'400 Bad Request')
        self.assertEqual(self.call('/api/montage/preview','POST',self.payload,csrf=False)[0],'403 Forbidden')
        broken=json.loads(json.dumps(self.payload));broken['montage'][1]['start']='2026-11-21T18:09:01Z';self.assertEqual(self.call('/api/montage/preview','POST',broken)[0],'400 Bad Request')
        broken=json.loads(json.dumps(self.payload));broken['montage'][0]['camera_id']=True;self.assertEqual(self.call('/api/montage/preview','POST',broken)[0],'400 Bad Request')
        with self.db:self.db.execute('DELETE FROM camera_permissions WHERE user_id=? AND camera_id=2',(self.uid,))
        self.assertEqual(self.call('/api/montage/preview','POST',self.payload)[0],'403 Forbidden')
        self.assertEqual(self.call('/api/montage/jobs','POST',self.payload)[0],'403 Forbidden')
    def test_render_two_cameras_with_audio_and_originals_unchanged(self):
        files=[self.source(i,real=True) for i in (1,2)];before=[f.read_bytes() for f in files]
        status,body=self.call('/api/montage/jobs','POST',self.payload);self.assertEqual(status,'201 Created');jid=json.loads(body)['id']
        self.assertEqual(export_service.run_one(self.db,self.storage,self.exports,archive_lock=self.root/'archive.lock',free=lambda _:10**12),jid)
        state,name,error=self.db.execute('SELECT status,result_name,error FROM export_jobs WHERE id=?',(jid,)).fetchone();self.assertEqual(state,'done',error)
        result=self.exports/name;info=media.probe(result);self.assertAlmostEqual(float(info['format']['duration']),4,delta=.1)
        video=next(s for s in info['streams'] if s['codec_type']=='video');self.assertEqual((video['width'],video['height'],video['codec_name']),(1920,1080,'h264'));self.assertTrue(any(s['codec_name']=='aac' for s in info['streams']))
        def rgb(t):
            return subprocess.check_output(['ffmpeg','-v','error','-ss',str(t),'-i',str(result),'-frames:v','1','-vf','crop=2:2:960:540,scale=1:1','-pix_fmt','rgb24','-f','rawvideo','-'])
        for t,channel in ((.5,0),(1.96,0),(2.04,2),(3.5,2)):
            color=rgb(t);self.assertEqual(len(color),3);self.assertGreater(color[channel],180);self.assertLess(color[2-channel],60)
        self.assertEqual(before,[f.read_bytes() for f in files])
        self.assertEqual(self.call(f'/api/export-jobs/{jid}/file')[0],'200 OK')
        row=json.loads(self.call('/api/export-jobs')[1])['jobs'][0];self.assertEqual(row['camera'],'Montaż wielokamerowy');self.assertTrue(row['download_ready'])
        # Revoking ONLY the second camera interrupts the already-open download.
        env={'PATH_INFO':f'/api/export-jobs/{jid}/file','REQUEST_METHOD':'GET','HTTP_COOKIE':'sunhill_session='+self.session.token,'wsgi.input':io.BytesIO()};response={}
        result.write_bytes(b'x'*(800*1024)) # synthetic larger response for revocation check
        stream=self.app(env,lambda status,headers:response.update(status=status));self.assertEqual(response['status'],'200 OK')
        clock=[0.0];stream.monotonic=lambda:clock[0];chunks=iter(stream);self.assertEqual(len(next(chunks)),256*1024)
        with self.db:self.db.execute('DELETE FROM camera_permissions WHERE user_id=? AND camera_id=2',(self.uid,))
        clock[0]=6
        with self.assertRaises(StopIteration):next(chunks)
        self.assertIsNone(stream.fd);self.assertEqual(self.call(f'/api/export-jobs/{jid}/file')[0],'403 Forbidden');self.assertFalse(json.loads(self.call('/api/export-jobs')[1])['jobs'][0]['download_ready'])
    def test_multi_batch_switch_back_and_forth(self):
        for cid in (1,2):self.source(cid,real=True,duration=6)
        payload={'montage':[{'camera_id':i%2+1,'start':f'2026-11-21T18:09:0{i}Z','end':f'2026-11-21T18:09:0{i+1}Z'} for i in range(6)]}
        jid=jobs.enqueue(self.db,self.uid,0,payload)
        export_service.run_one(self.db,self.storage,self.exports,archive_lock=self.root/'archive.lock',free=lambda _:10**12)
        state,name,error=self.db.execute('SELECT status,result_name,error FROM export_jobs WHERE id=?',(jid,)).fetchone();self.assertEqual(state,'done',error)
        result=self.exports/name;self.assertAlmostEqual(float(media.probe(result)['format']['duration']),6,delta=.1)
        for i in range(6):
            rgb=subprocess.check_output(['ffmpeg','-v','error','-ss',str(i+.5),'-i',str(result),'-frames:v','1','-vf','crop=2:2:960:540,scale=1:1','-pix_fmt','rgb24','-f','rawvideo','-'])
            self.assertGreater(rgb[2*(i%2)],180);self.assertLess(rgb[2-2*(i%2)],60)
    def test_switch_1_2_1_4(self):
        files=[self.source(i,real=True,duration=4) for i in (1,2,4)]
        before=[f.read_bytes() for f in files]
        sequence=[1,2,1,4]
        payload={'montage':[{'camera_id':cid,'start':f'2026-11-21T18:09:0{i}Z','end':f'2026-11-21T18:09:0{i+1}Z'} for i,cid in enumerate(sequence)]}
        status,body=self.call('/api/montage/jobs','POST',payload);self.assertEqual(status,'201 Created');jid=json.loads(body)['id']
        export_service.run_one(self.db,self.storage,self.exports,archive_lock=self.root/'archive.lock',free=lambda _:10**12)
        state,name,error=self.db.execute('SELECT status,result_name,error FROM export_jobs WHERE id=?',(jid,)).fetchone();self.assertEqual(state,'done',error)
        result=self.exports/name;self.assertAlmostEqual(float(media.probe(result)['format']['duration']),4,delta=.1)
        for i,cid in enumerate(sequence):
            rgb=subprocess.check_output(['ffmpeg','-v','error','-ss',str(i+.5),'-i',str(result),'-frames:v','1','-vf','crop=2:2:960:540,scale=1:1','-pix_fmt','rgb24','-f','rawvideo','-'])
            channel={1:0,2:2,4:1}[cid];self.assertGreater(rgb[channel],180);self.assertTrue(all(v<60 for j,v in enumerate(rgb) if j!=channel))
        self.assertEqual(before,[f.read_bytes() for f in files])
    def test_revocation_after_claim_and_missing_source_before_execution(self):
        self.source(1);self.source(2)
        jid=jobs.enqueue(self.db,self.uid,0,self.payload)
        job=jobs.claim(self.db)
        with self.db:self.db.execute('DELETE FROM camera_permissions WHERE user_id=? AND camera_id=2',(self.uid,))
        self.assertFalse(jobs.complete(self.db,job,'safe.mp4',require_access=True))
        jobs.fail(self.db,job,reason='permission')
        with self.db:self.db.execute('INSERT INTO camera_permissions VALUES(?,?,1)',(self.uid,2))
        jid=jobs.enqueue(self.db,self.uid,0,self.payload)
        with self.db:self.db.execute('DELETE FROM recordings WHERE camera=\'cam2\'')
        export_service.run_one(self.db,self.storage,self.exports,archive_lock=self.root/'archive.lock',free=lambda _:10**12)
        self.assertEqual(self.db.execute('SELECT status,error FROM export_jobs WHERE id=?',(jid,)).fetchone(),('failed',jobs.FAILURE_MESSAGES['montage_gap']))
        self.assertEqual(list(self.exports.iterdir()),[])

if __name__=='__main__':unittest.main()
