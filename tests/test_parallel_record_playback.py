"""11 independent recording commands with concurrent authenticated HTTP reads.

Synthetic file input substitutes for RTSP; publication and indexing use the
production functions. No real camera, Gunicorn, Nginx or supervisor is mocked
as having been tested.
"""
import concurrent.futures
import contextlib
import datetime as dt
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from socketserver import ThreadingMixIn
from sys import path
from wsgiref.simple_server import make_server, WSGIServer, WSGIRequestHandler

path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import archive, database, recorder, security, retention
from sunhill_nvr.storage import identify_directory
from sunhill_nvr.media import probe
from sunhill_nvr.web import Application

class ThreadedServer(ThreadingMixIn,WSGIServer):
    daemon_threads=True

class QuietHandler(WSGIRequestHandler):
    def log_message(self,*args):pass

class ParallelRecordPlaybackTests(unittest.TestCase):
    def test_eleven_recorders_and_eleven_http_readers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);storage=root/'archive';storage.mkdir();staging=root/'staging';exports=root/'exports';exports.mkdir()
            source=root/'input.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=160x90:r=10','-t','6','-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-movflags','+faststart',str(source)],check=True)
            original=source.read_bytes();dbfile=root/'db.sqlite'
            with contextlib.closing(database.open_db(dbfile,create=True)) as db:
                security.initialize(db);database.migrate(db);archive.initialize(db)
                security.create_user(db,'admin','long-test-password','admin')
                with db:
                    for i in range(1,12):
                        slug=f'cam-{i}';db.execute('INSERT INTO cameras VALUES(?,?,?,1)',(i,slug,slug))
                        db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(?,?,'rtsp')",(i,'rtsp://camera/live'))
                        old=storage/slug/'2026/11/21/190900.mp4';old.parent.mkdir(parents=True);shutil.copyfile(source,old);st=old.stat()
                        db.execute('INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?,?,?)',(i,str(old.relative_to(storage)),slug,'2026-11-21T19:09:00','2026-11-21T18:09:00+00:00',None,6,st.st_size,st.st_mtime_ns,0))
                session=security.authenticate(db,'admin','long-test-password','127.0.0.1')
            app=Application(dbfile,storage,exports,allowed_origin='https://nvr.example',archive_lock=root/'archive.lock',control_state=root/'control')
            server=make_server('127.0.0.1',0,app,server_class=ThreadedServer,handler_class=QuietHandler)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            base=f'http://127.0.0.1:{server.server_port}';processes=[];barrier=threading.Barrier(11)
            try:
                for i in range(1,12):
                    slug=f'cam-{i}';recorder.prepare_days(staging,slug,dt.datetime.now(dt.timezone.utc).date())
                    cmd=recorder.recording_command(slug,staging,segment_seconds=120)
                    for option in ('-rtsp_transport','-timeout'):
                        pos=cmd.index(option);del cmd[pos:pos+2]
                    pos=cmd.index('-i');cmd[pos:pos+2]=['-re','-i',str(source)]
                    processes.append(subprocess.Popen(cmd,env={**os.environ,'TZ':'UTC'},stdout=subprocess.DEVNULL,stderr=subprocess.PIPE))
                # Real deletion in an isolated archive while all 11 FFmpeg
                # processes record. Keep the 11 HTTP test recordings intact.
                expired=storage/'cam-1/2026/11/20/190900.mp4'
                expired.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,expired)
                os.utime(expired,(1,1))
                rotated=retention.run(storage,identify_directory(storage),minimum=10,target=11,
                    lock_file=root/'archive.lock',protected=lambda name:False,active=lambda p:False,
                    preview=False,free=lambda p:8 if expired.exists() else 11)
                self.assertTrue(rotated.reached_target);self.assertEqual(len(rotated.selected),1)
                self.assertFalse(expired.exists())
                self.assertTrue(all(p.poll() is None for p in processes),'rotation must not stop recording')
                def read(i):
                    barrier.wait(timeout=10)
                    req=urllib.request.Request(f'{base}/api/recordings/{i}/file',headers={'Cookie':f'sunhill_session={session.token}','Range':'bytes=0-4095'})
                    with urllib.request.urlopen(req,timeout=10) as response:
                        self.assertEqual(response.status,206);self.assertEqual(response.read(),original[:4096])
                with concurrent.futures.ThreadPoolExecutor(max_workers=11) as pool:
                    list(pool.map(read,range(1,12)))
                self.assertTrue(all(p.poll() is None for p in processes),'all 11 recorders must still be active after HTTP reads')
                for proc in processes:
                    _,err=proc.communicate(timeout=15);self.assertEqual(proc.returncode,0,err.decode(errors='replace'))
                with contextlib.closing(database.open_db(dbfile)) as db:
                    for i in range(1,12):
                        slug=f'cam-{i}';files=list((staging/slug).rglob('*.mp4'));self.assertEqual(len(files),1)
                        path=recorder.publish_closed_segment(staging,storage,slug,files[0]);st=path.stat()
                        info=probe(path);video=next(s for s in info['streams'] if s['codec_type']=='video')
                        self.assertGreater(float(video['duration']),5.5)
                        archive.index_published(db,storage,path,'Europe/Warsaw',(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns),info,mount_check=lambda:True)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM recordings').fetchone()[0],22)
                    self.assertEqual(db.execute('SELECT COUNT(DISTINCT camera) FROM recordings').fetchone()[0],11)
                for i in range(1,12):self.assertEqual((storage/f'cam-{i}/2026/11/21/190900.mp4').read_bytes(),original)
            finally:
                for proc in processes:
                    if proc.poll() is None:proc.kill()
                    proc.communicate()
                server.shutdown();server.server_close();thread.join(timeout=5)
