"""Real RTSP-over-TCP recording against an isolated synthetic camera."""
from contextlib import closing
import datetime as dt
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from sys import path
path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from sunhill_nvr.media import probe
from sunhill_nvr.supervisor import Supervisor


from rtsp_fixture import Camera

class RTSPIntegrationTests(unittest.TestCase):
    def test_continuous_camera_supports_two_simultaneous_media_consumers(self):
        camera=Camera(continuous=True);processes=[]
        try:
            for _ in range(2):
                processes.append(subprocess.Popen(['ffmpeg','-nostdin','-hide_banner','-loglevel','error',
                    '-rtsp_transport','tcp','-i',f'rtsp://127.0.0.1:{camera.port}/cam',
                    '-map','0:v:0','-map','0:a:0','-t','1','-f','null','-'],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE))
            for process in processes:
                _,error=process.communicate(timeout=20);self.assertEqual(process.returncode,0,error)
            self.assertTrue(camera.played.is_set());self.assertFalse(camera.errors)
        finally:
            for process in processes:
                if process.poll() is None:process.kill();process.communicate(timeout=5)
            camera.close()


    def test_real_rtsp_audio_fallback_and_reconnect_publish_new_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);staging=root/'staging';archive=root/'archive';staging.mkdir();archive.mkdir()
            cameras=[];processes=[]
            def spawn(command):
                camera=Camera();cameras.append(camera)
                command=[arg.replace('rtsp://127.0.0.1:8554/','rtsp://127.0.0.1:'+str(camera.port)+'/') for arg in command]
                process=subprocess.Popen(command,env={**os.environ,'TZ':'UTC'},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                processes.append(process);return process
            def cleanup():
                for process in processes:
                    if process.poll() is None:process.kill();process.wait(timeout=5)
                for camera in cameras:camera.close()
            try:
                # The fixture owns its processes; in production the privileged
                # activity helper determines whether each file is still open.
                worker=Supervisor(staging,archive,timezone='UTC',active=lambda p:any(proc.poll() is None for proc in processes),spawn=spawn)
                now=time.time();worker.tick({'cam'},now)
                first=worker.running['cam'];first.process.wait(timeout=15)
                self.assertTrue(cameras[0].played.is_set());self.assertFalse(cameras[0].errors)
                # PCMA cannot be copied into MP4 on the supported FFmpeg build.
                self.assertNotEqual(first.process.returncode,0)
                worker.tick({'cam'},now+1);worker.tick({'cam'},now+4)
                second=worker.running['cam'];self.assertEqual(second.audio,'aac');self.assertNotEqual(first.session,second.session)
                second.process.wait(timeout=15);self.assertEqual(second.process.returncode,0)
                worker.tick({'cam'},now+5)
                files=list(archive.rglob('*.mp4'));self.assertEqual(len(files),1)
                first_file=files[0];self.assertEqual({s['codec_type']:s['codec_name'] for s in probe(first_file)['streams']},{'video':'h264','audio':'aac'})
                original=first_file.read_bytes();worker.tick({'cam'},now+10)
                third=worker.running['cam'];self.assertEqual(third.audio,'aac');self.assertNotEqual(second.session,third.session)
                third.process.wait(timeout=15);self.assertEqual(third.process.returncode,0)
                worker.tick({'cam'},now+11)
                files=list(archive.rglob('*.mp4'));self.assertEqual(len(files),2);self.assertEqual(first_file.read_bytes(),original)
                for camera in cameras:self.assertTrue(camera.played.is_set());self.assertFalse(camera.errors)
                for file in files:self.assertEqual({s['codec_type']:s['codec_name'] for s in probe(file)['streams']},{'video':'h264','audio':'aac'})
            finally:cleanup()

if __name__=='__main__':unittest.main()
