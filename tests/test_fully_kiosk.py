import http.client
import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from sys import path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import fully_kiosk as fk, cameras


class FullyKioskTests(unittest.TestCase):
    def test_validation_and_gateway(self):
        source=fk.build('192.168.1.40','a& #+z',2323,5)
        self.assertEqual(fk.parse(source),('192.168.1.40',2323,'a& #+z',5))
        for ip in ('127.0.0.1','169.254.169.254','8.8.8.8','192.168.1.255','localhost'):
            with self.assertRaises(fk.SourceError):fk.build(ip,'pw')
        for fps in (0,4,11,True):
            with self.assertRaises(fk.SourceError):fk.build('192.168.1.40','pw',fps=fps)
        cfg=json.loads(cameras.go2rtc_config([cameras.Camera('tablet','Tablet',source)]))['streams']
        self.assertEqual(cfg['~tablet'],'rtsp://127.0.0.1:8554/tablet')
        self.assertEqual(cfg['tablet'],fk.gateway_source('tablet',source))
        self.assertNotIn('password',str(cfg));self.assertNotIn('192.168.1.40',str(cfg))
        self.assertNotEqual(fk.fingerprint(source),fk.fingerprint(fk.build('192.168.1.40','different')))
        with self.assertRaises(ValueError):cameras.validate(cameras.Camera('tablet','Tablet',source,'rtsp://camera'))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg unavailable')
    def test_real_http_jpeg_probe_and_h264(self):
        jpeg=subprocess.check_output(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i','color=c=blue:s=320x240:r=1','-frames:v','1','-c:v','mjpeg','-threads','1','-f','image2pipe','pipe:1'])
        requests=[];mode=['ok']
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                requests.append(parse_qs(urlsplit(self.path).query))
                if mode[0]=='redirect':
                    self.send_response(302);self.send_header('Location','http://127.0.0.1/');self.end_headers();return
                data=jpeg if mode[0]=='ok' else b'<html>invalid</html>'
                self.send_response(200);self.send_header('Content-Type','image/jpeg' if mode[0]=='ok' else 'text/html');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            source=fk.build('192.168.1.40','a& #+z',server.server_port,5)
            original_fetch=fk.fetch_jpeg
            def fetch(src):return original_fetch(src,connection=lambda _ip,port,timeout:http.client.HTTPConnection('127.0.0.1',port,timeout=timeout))
            with patch.object(fk,'fetch_jpeg',fetch):fk.probe(source)
            for bad in ('redirect','html'):
                mode[0]=bad
                with self.assertRaises(fk.SourceError):fetch(source)
            mode[0]='ok'
            with tempfile.TemporaryDirectory() as tmp:
                output=Path(tmp)/'video.ts';start=time.monotonic()
                with output.open('wb') as f:self.assertEqual(fk.encode(source,output=f,fetch=fetch,max_frames=9),9)
                self.assertGreaterEqual(time.monotonic()-start,1.5)
                info=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(output)]))
                self.assertEqual([(s['codec_name'],s['width'],s['height']) for s in info['streams']],[('h264',320,240)])
            self.assertEqual(len(requests),12)
            self.assertTrue(all(r=={'cmd':['getCamshot'],'password':['a& #+z']} for r in requests))
        finally:
            server.shutdown();server.server_close();thread.join()
