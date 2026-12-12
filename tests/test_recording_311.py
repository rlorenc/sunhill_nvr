import datetime as dt
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo
from sunhill_nvr import recording_quality as q,recording_gaps,index_control,history_retention,archive
from sunhill_nvr.recorder import recording_command
from sunhill_nvr.supervisor import Supervisor


class Process:
    def __init__(self):self.code=None;self.stopped=False
    def poll(self):return self.code
    def terminate(self):self.stopped=True;self.code=0


class RecordingQualityTests(unittest.TestCase):
    start=dt.datetime(2026,12,3,9,33,53,tzinfo=dt.timezone(dt.timedelta(hours=1))).timestamp()
    name='20261203T093353+0100.mp4'
    inspection={'format':{'duration':'7096.472'},'streams':[{'codec_type':'video','duration':'2.2'},{'codec_type':'audio','duration':'7096.4'}]}
    def test_native_anomaly_and_clock_bounds(self):
        def detect(name,wall,raw=None,now=None):
            inspection=self.inspection if raw is None else {'format':{'duration':raw}}
            return q.publication_anomaly(name,int((self.start+wall)*1e9),inspection,now=self.start+wall+1 if now is None else now,segment_seconds=900)
        self.assertTrue(detect(self.name,2.256)['audio_tail'])
        self.assertIsNone(detect(self.name,60,61))
        self.assertIsNone(detect('20261203T093353.mp4',2))
        self.assertIsNone(detect(self.name,-5))
        self.assertIsNone(detect(self.name,2,now=self.start+10000))
        self.assertIsNone(detect(self.name,2,'N/A'))
    def test_health_does_not_count_false_future_coverage(self):
        first=dt.datetime.fromtimestamp(self.start,dt.timezone.utc).isoformat();written=int((self.start+60)*1e9)
        self.assertEqual(q.recording_end('cam/'+self.name,first,None,7096,written,self.start+70),int(self.start+60))
        self.assertEqual(q.recording_end('cam/093353.mp4',first,None,7096,written,self.start+70),int(self.start+7096))
        self.assertEqual(q.recording_end('cam/'+self.name,first,None,5,written,self.start-1),int(self.start+5))
    def test_repeated_anomalies_restart_only_affected_camera_and_preserve_originals(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);stage=root/'stage';target=root/'archive';stage.mkdir();target.mkdir();commands=[]
            def spawn(cmd):commands.append(cmd);return Process()
            def inspect(path):return self.inspection if path.relative_to(stage).parts[0]=='bad' else {'format':{'duration':2},'streams':[{'codec_type':'video'}]}
            worker=Supervisor(stage,target,timezone='UTC',active=lambda p:False,spawn=spawn,inspect=inspect)
            worker.tick({'bad','good'},self.start,segment_seconds=900)
            bad=worker.running['bad'];good=worker.running['good']
            for i in (0,1):
                start=self.start+i*60;stamp=dt.datetime.fromtimestamp(start,dt.timezone.utc);p=stage/'bad'/bad.session/stamp.strftime('%Y/%m/%d/%Y%m%dT%H%M%S%z.mp4');p.write_bytes(b'original'+bytes([i]));os.utime(p,(start+3,start+3))
                worker.tick({'bad','good'},start+4,segment_seconds=900)
                self.assertEqual(bad.process.stopped,bool(i))
                self.assertFalse(good.process.stopped)
            self.assertEqual(len(list((target/'bad').rglob('*.mp4'))),2)
            self.assertEqual({p.read_bytes() for p in (target/'bad').rglob('*.mp4')},{b'original\x00',b'original\x01'})
            worker.tick({'bad','good'},self.start+65,segment_seconds=900);worker.tick({'bad','good'},self.start+69,segment_seconds=900)
            self.assertIsNot(worker.running['bad'],bad);self.assertIs(worker.running['good'],good)
            self.assertIn('+genpts',commands[-1]);self.assertEqual(commands[-1][commands[-1].index('-c:a')+1],'aac')
            self.assertNotIn('+genpts',recording_command('cam',stage))
    def test_codec_probe_exception_isolated(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);stage=root/'stage';target=root/'archive';stage.mkdir();target.mkdir()
            def codec(slug):
                if slug=='bad':raise RuntimeError('probe failure')
                return 'hevc'
            worker=Supervisor(stage,target,active=lambda p:False,spawn=lambda cmd:Process(),codec_probe=codec)
            worker.tick({'bad','good'},self.start)
            self.assertEqual(set(worker.running),{'bad','good'});self.assertTrue(worker.running['good'].hevc)
    def test_packet_summary_dts_not_pts_reordering(self):
        data=q.summarize_packets([{'stream_index':0,'pts_time':'2','dts_time':'1'},{'stream_index':0,'pts_time':'1.5','dts_time':'2'}, {'stream_index':0,'dts_time':'1'}, {'stream_index':1,'pts_time':'1'}])
        self.assertEqual(data[0]['backward_dts'],1);self.assertEqual(data[0]['missing_pts'],1);self.assertEqual(data[1]['missing_dts'],1)
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'requires FFmpeg')
    def test_real_bounded_packet_probe_preserves_file(self):
        with tempfile.TemporaryDirectory() as t:
            file=Path(t)/'sample.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=64x64:r=10','-t','2','-c:v','libx264','-threads','1',str(file)],check=True,timeout=15)
            raw=file.read_bytes();fd=os.open(file,os.O_RDONLY)
            try:result=q.inspect_packets(fd,limit=5)
            finally:os.close(fd)
            self.assertEqual(result[0]['packets'],5);self.assertEqual(result[0]['backward_dts'],0);self.assertEqual(file.read_bytes(),raw)


class IndexPolicyTests(unittest.TestCase):
    def test_recent_dates_wide_retry_and_midnight(self):
        schedule=index_control.RecentDates();now=dt.datetime(2026,12,3,23,30,tzinfo=dt.timezone.utc).timestamp()
        dates,wide=schedule.select('Europe/Warsaw',now=now,monotonic=10)
        self.assertTrue(wide);self.assertEqual(len(dates),4)
        self.assertTrue(schedule.select('Europe/Warsaw',now=now,monotonic=11)[1])
        schedule.complete(wide,monotonic=12)
        self.assertEqual(schedule.select('Europe/Warsaw',now=now,monotonic=13),({dt.date(2026,12,4),dt.date(2026,12,5)},False))
        self.assertTrue(schedule.select('Europe/Warsaw',now=now,monotonic=1812)[1])
    def test_gap_union_and_dst(self):
        self.assertEqual(recording_gaps.gaps([(1,4),(3,7),(9,10)],0,12,threshold=2),[(7,9),(10,12)])
        zone=ZoneInfo('Europe/Warsaw');day=dt.date(2026,10,25)
        with patch.object(recording_gaps.archive_queries,'day_page',return_value=[]):
            report=recording_gaps.report(None,'cam',day,zone,as_of=2e9)
        self.assertEqual(report['gap_seconds'],25*3600)
    def test_default_history_disabled_and_no_write(self):
        from unittest.mock import MagicMock
        db=MagicMock();db.execute.return_value.fetchone.return_value=None
        self.assertEqual(history_retention.prune(db,now=100),{'audit':0,'rotation':0,'failed-export':0})
        self.assertEqual(db.begin.call_count,0)
