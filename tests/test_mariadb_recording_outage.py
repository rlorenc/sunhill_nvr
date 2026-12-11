"""Synthetic FFmpeg input; real supervisor and durable queue, not RTSP acceptance."""
import contextlib, os, shutil, subprocess, tempfile, time, threading, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sunhill_nvr import database, mariadb_runtime, pending_index, workers
from sunhill_nvr.native_schema import create_empty
from sunhill_nvr.config import MariaDBTarget
from sunhill_nvr.deferred_index import DeferredIndex
from sunhill_nvr.supervisor import Supervisor

@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'requires FFmpeg')
class OutageTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get('SUNHILL_TEST_MARIADB_OUTAGE_DATABASE'),'requires isolated real InnoDB database')
    def test_real_connector_outage_and_innodb_replay(self):
        self.scenario()

    def scenario(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=root/'input.mp4';staging=root/'staging';storage=root/'archive';staging.mkdir();storage.mkdir()
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=160x90:r=10','-t','2','-c:v','libx264','-threads','1','-g','10','-pix_fmt','yuv420p',str(source)],check=True,timeout=15)
            original=database.open_db
            cfg=SimpleNamespace(database=root/'state',archive=storage,staging=staging,archive_lock=root/'lock',timezone='UTC',mariadb=MariaDBTarget('/no/socket','sunhill_test_local','lab','/unused'))
            import mariadb
            name=os.environ['SUNHILL_TEST_MARIADB_OUTAGE_DATABASE'];self.assertTrue(name.startswith('sunhill_test_'))
            socket=os.environ.get('SUNHILL_TEST_MARIADB_SOCKET','/run/mysqld/mysqld.sock')
            user=os.environ.get('SUNHILL_TEST_MARIADB_USER','root');password=os.environ.get('SUNHILL_TEST_MARIADB_PASSWORD','')
            app=os.environ['SUNHILL_TEST_MARIADB_OUTAGE_APP_USER'];secret=os.environ['SUNHILL_TEST_MARIADB_OUTAGE_APP_PASSWORD'];self.assertNotEqual(app,'root')
            with contextlib.closing(mariadb.connect(unix_socket=socket,user=user,password=password,database=name,autocommit=False)) as raw:create_empty(raw,name)
            credential=root/'password';credential.write_text(secret);credential.chmod(0o600)
            cfg.mariadb=MariaDBTarget(socket,name,app,str(credential))
            def restored(*a,**k):return original(cfg.mariadb)
            with contextlib.closing(restored()) as db,db:
                for i in range(1,12):db.execute('INSERT INTO cameras VALUES(?,?,?,1)',(i,f'cam-{i}',f'cam-{i}'))
            processes=[];attempted=threading.Event()
            def spawn(command):
                cmd=list(command)
                for option in ('-rtsp_transport','-timeout'):
                    pos=cmd.index(option);del cmd[pos:pos+2]
                pos=cmd.index('-i');cmd[pos:pos+2]=['-stream_loop','-1','-re','-i',str(source)]
                cmd[cmd.index('-segment_time')+1]='2'  # test-only shorter segments
                p=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env={**os.environ,'TZ':'UTC'});processes.append(p);return p
            def active(path):
                for p in processes:
                    if p.poll() is not None:continue
                    try:
                        for fd in Path(f'/proc/{p.pid}/fd').iterdir():
                            try:
                                if os.readlink(fd)==str(path):return True
                            except FileNotFoundError:pass
                    except FileNotFoundError:pass
                return False
            def fail(*a,**k):
                attempted.set()
                return mariadb_runtime.connect(unix_socket=str(root/'missing.sock'),user=app,password=secret,database=name)
            cams={f'cam-{i}' for i in range(1,12)}
            sup=Supervisor(staging,storage,timezone='UTC',active=active,spawn=spawn,archive_lock=cfg.archive_lock)
            with patch.object(workers,'writes_permitted',return_value=True),patch.object(workers,'storage_guard',return_value=lambda:True):
                with patch.object(database,'open_db',side_effect=fail):
                    deferred=DeferredIndex(cfg)
                    try:
                        sup.tick(cams,time.time(),segment_seconds=30,on_published=deferred.submit)
                        pids={slug:s.process.pid for slug,s in sup.running.items()};self.assertEqual(len(pids),11)
                        deadline=time.monotonic()+35
                        while time.monotonic()<deadline:
                            sup.tick(cams,time.time(),segment_seconds=30,on_published=deferred.submit)
                            self.assertEqual({slug:s.process.pid for slug,s in sup.running.items()},pids)
                            self.assertTrue(all(p.poll() is None for p in processes))
                            if min(len(list((storage/slug).rglob('*.mp4'))) for slug in cams)>=2 and attempted.is_set():break
                            time.sleep(.15)
                        else:self.fail('not all 11 cameras published two segments')
                    finally:
                        sup.stop_all();deferred.close()
                        for p in processes:
                            if p.poll() is None:p.kill()
                            p.wait(timeout=5)
                files=sorted(storage.rglob('*.mp4'));self.assertGreaterEqual(len(files),22)
                self.assertEqual(len(pending_index.entries(cfg)),len(files))
                for p in files:subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(p),'-f','null','-'],check=True,timeout=10)
                # Restart worker and recover on the selected test backend.
                with patch.object(database,'open_db',side_effect=restored):
                    deferred=DeferredIndex(cfg)
                    try:
                        deadline=time.monotonic()+35
                        while pending_index.entries(cfg) and time.monotonic()<deadline:
                            deferred.wake.set();time.sleep(.1)
                        self.assertEqual(pending_index.entries(cfg),[])
                    finally:deferred.close()
                with contextlib.closing(restored()) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM recordings').fetchone()[0],len(files))
                    self.assertEqual(db.execute('SELECT COUNT(DISTINCT camera) FROM recordings').fetchone()[0],11)
                    for p in files:self.assertTrue(pending_index.indexed(db,str(p.relative_to(storage)),p.stat()))
                self.assertFalse(cfg.database.exists())
