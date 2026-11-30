import sqlite3,unittest
from datetime import date,datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from sys import path
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import archive,archive_time

class ArchiveTimeTests(unittest.TestCase):
    def test_native_wall_bound_and_future(self):
        start='2026-11-30T08:00:00+00:00';a=archive_time.epoch(start)
        name='cam/2026/11/30/20261130T090000+0100.mp4'
        self.assertEqual(archive_time.coverage_duration(name,start,None,33960,int(a+120)*10**9,a+3600),120)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a+120)*10**9,a+3600),120)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a+119)*10**9,a+3600),120)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a+120)*10**9,a-1),0)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a+120)*10**9,a+60),60)
        self.assertEqual(archive_time.coverage_duration(name,start,None,120,int(a-100)*10**9,a+3600),120)
    def test_legacy_and_dst_do_not_infer_file_write_clock(self):
        first='2026-10-25T00:30:00+00:00';second='2026-10-25T01:30:00+00:00';a=archive_time.epoch(first)
        self.assertEqual(archive_time.coverage_duration('cam/2026/10/25/023000.mp4',first,second,120,int(a+30)*10**9,a+7200),120)
        self.assertEqual(archive_time.coverage_duration('cam/2026/10/25/023000.mp4',first,None,120,int(a+30)*10**9,a+7200),120)
        self.assertEqual(archive_time.coverage_duration('x',first,second,120,1,a+30),30)
        self.assertEqual(archive_time.coverage_duration('x','2026-10-25T00:30:00',None,120,1,a+30),0)
    def test_audit_preserves_index_and_reports_local_times(self):
        db=sqlite3.connect(':memory:');self.addCleanup(db.close);archive.initialize(db)
        start='2026-11-30T08:00:00+00:00';a=archive_time.epoch(start)
        db.execute('INSERT INTO recordings(relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?)',('cam/2026/11/30/20261130T090000+0100.mp4','cam','2026-11-30T09:00:00',start,33960,1,int(a+120)*10**9,1));db.commit()
        result=list(archive_time.audit(db,date(2026,11,30),ZoneInfo('Europe/Warsaw'),a+3600,'cam'))
        self.assertEqual(len(result),1);self.assertEqual(result[0]['indexed_end_local'],'2026-11-30T18:26:00+01:00');self.assertEqual(result[0]['coverage_duration_s'],120);self.assertIn('duration_beyond_last_write',result[0]['issues'])
        self.assertEqual(db.execute('SELECT duration FROM recordings').fetchone()[0],33960)

class ContainerTimelineTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.relative='cam/2026/11/30/20261130T093132+0100.mp4'
        self.first='2026-11-30T08:31:32+00:00';self.start=archive_time.epoch(self.first)
        self.file=self.root/self.relative;self.file.parent.mkdir(parents=True)
        self.data={'format':{'start_time':'0','duration':'32133.420813'},'streams':[{'codec_type':'video','start_time':'0','duration':'120'},{'codec_type':'audio','duration':'32133.420813'}]}
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close);archive.initialize(self.db)

    def test_correction_requires_independent_video_evidence(self):
        from copy import deepcopy
        mtime=int((self.start+120.777)*1e9)
        self.assertEqual(archive_time.index_duration(self.relative,self.first,None,mtime,self.data),120)
        for video in ({'codec_type':'video','duration':'120'},{'codec_type':'video','duration':'32133','start_time':'0'},{'codec_type':'video','duration':'120','start_time':'9000'}):
            data=deepcopy(self.data);data['streams'][0]=video
            self.assertIsNone(archive_time.verified_video_duration(self.relative,self.first,None,32133.420813,mtime,data))
        self.assertIsNone(archive_time.verified_video_duration('cam/2026/11/30/093132.mp4',self.first,None,32133.420813,mtime,self.data))
        self.assertEqual(archive_time.index_duration(self.relative,self.first,None,mtime,{'format':{'duration':'120.5'}}),120.5)

    def test_both_index_paths_and_explicit_repair(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch
        self.file.write_bytes(b'original')
        os.utime(self.file,(self.start+120.777,self.start+120.777))
        st=self.file.stat();sig=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)
        archive.index_published(self.db,self.root,self.file,'Europe/Warsaw',sig,self.data,mount_check=lambda:True)
        rid,d=self.db.execute('SELECT id,duration FROM recordings').fetchone();self.assertEqual(d,120)
        self.db.execute('UPDATE recordings SET duration=32133.420813');self.db.commit()
        a=list(archive_time.audit(self.db,date(2026,11,30),ZoneInfo('Europe/Warsaw'),self.start+3600))[0]
        cfg=SimpleNamespace(archive=self.root,archive_lock=self.root/'lock')
        with patch('sunhill_nvr.workers.storage_guard',return_value=lambda:True),patch('sunhill_nvr.workers.writes_permitted',return_value=True),patch('sunhill_nvr.media.probe',return_value=self.data):
            self.assertEqual(archive_time.inspect_anomaly(self.db,cfg,a)['repair_status'],'candidate')
            self.assertEqual(self.db.execute('SELECT duration FROM recordings').fetchone()[0],32133.420813)
            self.assertEqual(archive_time.inspect_anomaly(self.db,cfg,a,apply=True)['repair_status'],'repaired_index')
            self.assertEqual(archive_time.inspect_anomaly(self.db,cfg,a,apply=True)['repair_status'],'not_repaired')
        self.assertEqual(self.db.execute('SELECT id,duration FROM recordings').fetchone(),(rid,120))
        self.assertEqual(self.file.read_bytes(),b'original')
        self.file.write_bytes(b'new original');os.utime(self.file,(self.start+120.777,self.start+120.777))
        result=archive.refresh(self.db,self.root,'Europe/Warsaw',inspect_duration=lambda p:self.data,is_open=lambda p:False,mount_check=lambda:True,now=self.start+3600)
        self.assertEqual(result.accepted,1);self.assertEqual(self.db.execute('SELECT id,duration FROM recordings').fetchone(),(rid,120))

    def test_real_fragmented_mp4_with_audio_timestamp_discontinuity(self):
        import os,shutil,subprocess,hashlib
        from sunhill_nvr import media
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):self.skipTest('FFmpeg tools required')
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i','color=c=red:s=64x64:r=10:d=2','-itsoffset','32100','-f','lavfi','-i','sine=frequency=440:sample_rate=48000:duration=2','-c:v','libx264','-c:a','aac','-movflags','+frag_keyframe+empty_moov+default_base_moof',str(self.file)],check=True,timeout=30)
        os.utime(self.file,(self.start+2.5,self.start+2.5));st=self.file.stat();before=hashlib.sha256(self.file.read_bytes()).digest()
        info=media.probe(self.file)
        self.assertGreater(float(info['format']['duration']),32000)
        archive.index_published(self.db,self.root,self.file,'Europe/Warsaw',(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns),info,mount_check=lambda:True)
        self.assertLess(self.db.execute('SELECT duration FROM recordings').fetchone()[0],3)
        frame=subprocess.run(['ffmpeg','-v','error','-i',str(self.file),'-map','0:v:0','-an','-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','-'],stdout=subprocess.PIPE,check=True,timeout=10).stdout
        self.assertEqual(len(frame),64*64*3);self.assertGreater(frame[0],200);self.assertLess(frame[1],30)
        self.assertEqual(hashlib.sha256(self.file.read_bytes()).digest(),before)

    def test_export_does_not_use_phantom_tail(self):
        from sunhill_nvr import security,export_service
        from unittest.mock import patch
        from datetime import timezone,timedelta
        security.initialize(self.db)
        self.db.execute("INSERT INTO cameras VALUES(1,'cam','Cam',1)")
        for rel,first,start,duration in [(self.relative,self.first,self.start,32133.420813),('cam/2026/11/30/20261130T093332+0100.mp4','2026-11-30T08:33:32+00:00',self.start+120,120)]:
            self.db.execute('INSERT INTO recordings(relative_path,camera,local_time,utc_first,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?)',(rel,'cam','2026-11-30T09:31:32',first,duration,1,int((start+120)*1e9),1))
        self.db.commit()
        with patch('sunhill_nvr.archive_time.now',return_value=self.start+3600):
            start=datetime.fromtimestamp(self.start+130,timezone.utc)
            plan,_=export_service.plan(self.db,1,start,start+timedelta(seconds=10))
        self.assertEqual(len(plan.segments),1);self.assertTrue(str(plan.segments[0].path).endswith('093332+0100.mp4'));self.assertEqual(plan.segments[0].offset,10)
