"""Synthetic FFmpeg input; real supervisor and durable queue, not RTSP acceptance."""
import contextlib, os, shutil, sqlite3, subprocess, tempfile, time, threading, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sunhill_nvr import archive, database, jobs, mariadb_runtime, pending_index, security, workers
from sunhill_nvr.config import MariaDBTarget
from sunhill_nvr.deferred_index import DeferredIndex
from sunhill_nvr.supervisor import Supervisor

@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'requires FFmpeg')
class OutageTests(unittest.TestCase):
    def test_eleven_recorders_and_durable_replay(self):
        self.scenario(real=False)

    @unittest.skipUnless(os.environ.get('SUNHILL_TEST_MARIADB_OUTAGE_DATABASE'),'requires isolated real InnoDB database')
    def test_real_connector_outage_and_innodb_replay(self):
        self.scenario(real=True,server_outage_seconds=int(os.environ.get('SUNHILL_TEST_MARIADB_SERVER_OUTAGE_SECONDS','0')))

    def server_soak(self,cfg,sup,cams,processes,restored,seconds):
        """Actual server shutdown, synthetic media, continuous supervisor."""
        from datetime import datetime
        if seconds!=7200 or os.geteuid()!=0 or os.environ.get('GITHUB_ACTIONS')!='true' or os.environ.get('RUNNER_ENVIRONMENT')!='github-hosted':
            raise RuntimeError('two-hour outage requires disposable GitHub-hosted VM and root')
        def ctl(action):
            subprocess.run(['systemctl',action,'mariadb.service'],check=True,timeout=120)
        def active():
            return subprocess.run(['systemctl','is-active','--quiet','mariadb.service'],timeout=10).returncode==0
        def files():
            return {slug:sorted((cfg.archive/slug).rglob('*.mp4')) for slug in cams}
        def counts():
            return {slug:len(paths) for slug,paths in files().items()}
        self.assertTrue(active())
        with patch.object(database,'open_db',side_effect=restored):
            deferred=DeferredIndex(cfg)
            try:
                sup.tick(cams,time.time(),segment_seconds=30,on_published=deferred.submit)
                pids={slug:s.process.pid for slug,s in sup.running.items()}
                self.assertEqual(len(pids),11)
                def tick():
                    sup.tick(cams,time.time(),segment_seconds=30,on_published=deferred.submit)
                    self.assertEqual({slug:s.process.pid for slug,s in sup.running.items()},pids)
                    self.assertTrue(all(p.poll() is None for p in processes))
                deadline=time.monotonic()+150
                while time.monotonic()<deadline:
                    tick()
                    if min(counts().values())>=2 and not pending_index.entries(cfg):break
                    time.sleep(.5)
                else:self.fail('online prelude did not publish and index all cameras')
                ctl('stop')
                self.assertFalse(active())
                baseline=counts();started=time.monotonic();last_report=-300
                while time.monotonic()-started<seconds:
                    tick()
                    elapsed=time.monotonic()-started
                    if elapsed-last_report>=300:
                        self.assertFalse(active(),'MariaDB restarted during the outage')
                        self.assertGreaterEqual(min(counts()[slug]-baseline[slug] for slug in cams),max(0,int(elapsed/30)-2))
                        print(f'Soak: {elapsed:.0f}s offline, pending={len(pending_index.entries(cfg))}',flush=True)
                        last_report=elapsed
                    time.sleep(.5)
                tick();self.assertFalse(active())
                offline_counts=counts()
                self.assertGreaterEqual(min(offline_counts[slug]-baseline[slug] for slug in cams),seconds//30-2)
                self.assertGreaterEqual(len(pending_index.entries(cfg)),11*(seconds//30-2))
                print('Outage completed with original FFmpeg PIDs and durable backlog',flush=True)
                ctl('start');self.assertTrue(active())
                deadline=time.monotonic()+600
                while time.monotonic()<deadline:
                    tick()
                    if all(counts()[slug]>offline_counts[slug] for slug in cams) and not pending_index.entries(cfg):break
                    time.sleep(.5)
                else:self.fail('backlog did not recover while recording continued')
                sup.stop_all()
                deadline=time.monotonic()+120
                while pending_index.entries(cfg) and time.monotonic()<deadline:
                    deferred.wake.set();time.sleep(.2)
                self.assertEqual(pending_index.entries(cfg),[])
            finally:
                try:
                    sup.stop_all()
                finally:
                    deferred.close()
                    for p in processes:
                        if p.poll() is None:p.kill()
                        p.wait(timeout=5)
                    if not active():ctl('start')
        by_camera=files()
        all_files=[p for paths in by_camera.values() for p in paths]
        with contextlib.closing(restored()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM recordings').fetchone()[0],len(all_files))
            for slug,paths in by_camera.items():
                self.assertGreaterEqual(len(paths),seconds//30-2)
                rows=db.execute('SELECT utc_first,duration FROM recordings WHERE camera=? ORDER BY utc_first',(slug,)).fetchall()
                self.assertEqual(len(rows),len(paths))
                previous_end=None
                for stamp,duration in rows:
                    start=datetime.fromisoformat(stamp).timestamp()
                    self.assertGreaterEqual(duration,27)
                    if previous_end is not None:self.assertLessEqual(start-previous_end,3,'gap exceeds three seconds: '+slug)
                    previous_end=start+duration
                for p in paths:
                    self.assertTrue(pending_index.indexed(db,str(p.relative_to(cfg.archive)),p.stat()))
                    subprocess.run(['ffmpeg','-v','error','-xerror','-i',str(p),'-f','null','-'],check=True,timeout=30)
        self.assertFalse(cfg.database.exists())
        print(f'PASS: {seconds}s actual MariaDB stop, {len(all_files)} decoded and indexed files, 11 unchanged FFmpeg PIDs; synthetic media',flush=True)

    def scenario(self,*,real,server_outage_seconds=0):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);source=root/'input.mp4';staging=root/'staging';storage=root/'archive';staging.mkdir();storage.mkdir()
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=160x90:r=10','-t','2','-c:v','libx264','-threads','1','-g','10','-pix_fmt','yuv420p',str(source)],check=True,timeout=15)
            dbpath=root/'replay.sqlite';original=database.open_db
            with contextlib.closing(original(dbpath,create=True)) as db:
                security.initialize(db);database.migrate(db);archive.initialize(db);jobs.initialize(db)
                with db:
                    for i in range(1,12):db.execute('INSERT INTO cameras VALUES(?,?,?,1)',(i,f'cam-{i}',f'cam-{i}'))
            cfg=SimpleNamespace(database=root/'retained.sqlite',archive=storage,staging=staging,archive_lock=root/'lock',timezone='UTC',mariadb=MariaDBTarget('/no/socket','sunhill_test_local','lab','/unused'))
            if real:
                import mariadb, sys
                sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
                from mariadb_prepare_lab import prepare_lab
                name=os.environ['SUNHILL_TEST_MARIADB_OUTAGE_DATABASE'];self.assertTrue(name.startswith('sunhill_test_'))
                socket=os.environ.get('SUNHILL_TEST_MARIADB_SOCKET','/run/mysqld/mysqld.sock')
                user=os.environ.get('SUNHILL_TEST_MARIADB_USER','root');password=os.environ.get('SUNHILL_TEST_MARIADB_PASSWORD','')
                app=os.environ['SUNHILL_TEST_MARIADB_OUTAGE_APP_USER'];secret=os.environ['SUNHILL_TEST_MARIADB_OUTAGE_APP_PASSWORD'];self.assertNotEqual(app,'root')
                with contextlib.closing(mariadb.connect(unix_socket=socket,user=user,password=password,database=name,autocommit=False)) as raw:
                    prepare_lab(dbpath,root/'snapshot',raw,expected_database=name)
                credential=root/'password';credential.write_text(secret);credential.chmod(0o600)
                cfg.mariadb=MariaDBTarget(socket,name,app,str(credential))
                def restored(*a,**k):return original(cfg.mariadb)
            else:
                def restored(*a,**k):return original(dbpath)
            processes=[];attempted=threading.Event()
            def spawn(command):
                cmd=list(command)
                for option in ('-rtsp_transport','-timeout'):
                    pos=cmd.index(option);del cmd[pos:pos+2]
                pos=cmd.index('-i');cmd[pos:pos+2]=['-stream_loop','-1','-re','-i',str(source)]
                if not server_outage_seconds:cmd[cmd.index('-segment_time')+1]='2'  # short test only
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
                if real:
                    # Native connector failure; the disposable server remains
                    # running, only this client sees a nonexistent socket.
                    return mariadb_runtime.connect(unix_socket=str(root/'missing.sock'),user=app,password=secret,database=name)
                raise sqlite3.OperationalError('injected unavailable database')
            cams={f'cam-{i}' for i in range(1,12)}
            sup=Supervisor(staging,storage,timezone='UTC',active=active,spawn=spawn,archive_lock=cfg.archive_lock)
            with patch.object(workers,'writes_permitted',return_value=True),patch.object(workers,'storage_guard',return_value=lambda:True):
                if server_outage_seconds:
                    if not real:raise ValueError('server outage requires InnoDB')
                    return self.server_soak(cfg,sup,cams,processes,restored,server_outage_seconds)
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
