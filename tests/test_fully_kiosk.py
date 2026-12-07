import http.client
import json
import multiprocessing
import os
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


# Spawn independent processes, without inheriting locks or a server thread.
def poll_process(source, directory, probe):
    fk.fetch_jpeg(source,state_dir=directory,probe_only=probe,
                  connection=lambda _ip,port,timeout:http.client.HTTPConnection('127.0.0.1',port,timeout=timeout))


def abandon_poll(source, directory, now):
    with patch.object(fk,'_request_jpeg',side_effect=lambda *a,**k:os._exit(17)):
        fk.fetch_jpeg(source,state_dir=directory,clock=lambda:now)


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
            connection=lambda _ip,port,timeout:http.client.HTTPConnection('127.0.0.1',port,timeout=timeout)
            with tempfile.TemporaryDirectory() as state:
                def fetch(src,**kw):return original_fetch(src,connection=connection,state_dir=state,**{k:v for k,v in kw.items() if k!='state_dir'})
                with patch.object(fk,'fetch_jpeg',fetch):fk.probe(source)
            for bad in ('redirect','html'):
                mode[0]=bad
                with self.assertRaises(fk.SourceError):fk._request_jpeg(source,connection=connection)
            mode[0]='ok'
            with tempfile.TemporaryDirectory() as tmp:
                output=Path(tmp)/'video.ts';start=time.monotonic()
                def fetch(src):return original_fetch(src,connection=connection,state_dir=Path(tmp)/'poll')
                with output.open('wb') as f:self.assertEqual(fk.encode(source,output=f,fetch=fetch,max_frames=9),9)
                self.assertGreaterEqual(time.monotonic()-start,1.5)
                info=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(output)]))
                self.assertEqual([(s['codec_name'],s['width'],s['height']) for s in info['streams']],[('h264',320,240)])
            self.assertEqual(len(requests),12)
            self.assertTrue(all(r=={'cmd':['getCamshot'],'password':['a& #+z']} for r in requests))
        finally:
            server.shutdown();server.server_close();thread.join()


class PollGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory=Path(self.tmp.name)
        self.source=fk.build('192.168.1.40','secret',fps=10)
        self.now=100.0

    def clock(self):return self.now
    def sleep(self,delay):self.now+=delay
    def poll(self,source=None,**kwargs):
        return fk.fetch_jpeg(source or self.source,state_dir=self.directory,clock=self.clock,sleep=self.sleep,**kwargs)
    def state(self):return json.loads((self.directory/'192.168.1.40.json').read_text())

    def test_slow_requests_no_catchup_and_probe_shares_interval(self):
        starts=[]
        def request(*args,**kwargs):
            starts.append(self.now);self.now+=0.7;return b'jpeg'
        with patch.object(fk,'_request_jpeg',side_effect=request):
            self.poll();self.poll();self.poll(probe_only=True);self.poll()
        self.assertAlmostEqual(starts[1]-starts[0],0.8)
        self.assertAlmostEqual(starts[2]-starts[1],1.7)
        self.assertAlmostEqual(starts[3]-starts[2],1.7)
        self.assertNotIn('secret',str(self.state()))

    def test_failure_cooldown_and_adaptive_cap_persist_across_calls(self):
        with patch.object(fk,'_request_jpeg',side_effect=fk.SourceError('failed')) as request:
            with self.assertRaises(fk.SourceError):self.poll()
            self.assertEqual(self.state()['cap'],5)
            self.now+=29.9
            for probe in (False,True):
                with self.assertRaisesRegex(fk.SourceError,'przerwa ochronna'):self.poll(probe_only=probe)
            self.assertEqual(request.call_count,1)
        self.now+=0.2
        with patch.object(fk,'_request_jpeg',return_value=b'jpeg') as request:
            self.poll();self.poll();self.assertEqual(request.call_count,2)
            self.assertAlmostEqual(self.state()['next_at']-self.now,0.2)
        with patch.object(fk,'_request_jpeg',side_effect=fk.SourceError('failed')):
            with self.assertRaises(fk.SourceError):self.poll()
            self.assertEqual(self.state()['cap'],3)
        deadline=self.state()['cooldown']
        fk.reset_rate(fk.build('192.168.1.40','secret',fps=3),state_dir=self.directory,clock=self.clock,sleep=self.sleep)
        self.assertEqual(self.state()['cooldown'],deadline)
        with patch.object(fk,'_request_jpeg',return_value=b'jpeg') as request:
            with self.assertRaises(fk.SourceError):self.poll(fk.build('192.168.1.40','secret',fps=2))
            request.assert_not_called()
            # A different producer/alias cannot lift the shared cap.
            self.now+=30
            self.poll(fk.build('192.168.1.40','secret',fps=2))
            self.assertEqual(self.state()['cap'],3)
            self.poll();self.assertEqual(self.state()['cap'],3)
            fk.reset_rate(fk.build('192.168.1.40','secret',fps=5),state_dir=self.directory,clock=self.clock,sleep=self.sleep)
            self.assertEqual(self.state()['cap'],5)

    def test_killed_process_guard_and_boot_change(self):
        ctx=multiprocessing.get_context('spawn')
        child=ctx.Process(target=abandon_poll,args=(self.source,self.directory,self.now));child.start();child.join(5)
        self.assertEqual(child.exitcode,17);self.assertTrue(self.state()['active'])
        with patch.object(fk,'_request_jpeg',return_value=b'jpeg') as request:
            with self.assertRaisesRegex(fk.SourceError,'przerwa ochronna'):self.poll()
            self.assertEqual(self.state()['cap'],5);request.assert_not_called()
            self.now+=30;self.poll();self.assertEqual(request.call_count,1)
            with patch.object(fk,'_boot_id',return_value='new boot'):
                with self.assertRaisesRegex(fk.SourceError,'przerwa ochronna'):self.poll()
            self.assertEqual(request.call_count,1)

    def test_cross_process_serialization_real_http(self):
        active=0;peak=0;starts=[];mutex=threading.Lock()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                nonlocal active,peak
                with mutex:
                    active+=1;peak=max(peak,active);starts.append(time.monotonic())
                time.sleep(0.15)
                data=b'\xff\xd8test\xff\xd9'
                with mutex:active-=1
                self.send_response(200);self.send_header('Content-Type','image/jpeg');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        ctx=multiprocessing.get_context('spawn')
        source=fk.build('192.168.1.40','secret',server.server_port,10)
        children=[ctx.Process(target=poll_process,args=(source,self.directory,i==0)) for i in range(4)]
        try:
            for child in children:child.start()
            for child in children:child.join(8)
            self.assertEqual([p.exitcode for p in children],[0]*4)
            self.assertEqual(peak,1);self.assertEqual(len(starts),4)
            self.assertTrue(all(b-a>=0.23 for a,b in zip(starts,starts[1:])),starts)
        finally:
            for child in children:
                if child.is_alive():child.kill();child.join()
            server.shutdown();server.server_close();thread.join()


    def test_real_http_disconnect_does_not_spawn_encoder_in_cooldown(self):
        import socket
        requests=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                requests.append(1)
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        source=fk.build('192.168.1.40','secret',server.server_port,5)
        connection=lambda _ip,port,timeout:http.client.HTTPConnection('127.0.0.1',port,timeout=timeout)
        def fetch(src):return self.poll(src,connection=connection)
        try:
            with self.assertRaises(fk.SourceError):fetch(source)
            self.assertEqual(self.state()['cap'],3)
            with patch.object(fk.subprocess,'Popen') as popen:
                with self.assertRaisesRegex(fk.SourceError,'przerwa ochronna'):
                    fk.encode(source,fetch=fetch,max_frames=1)
                popen.assert_not_called()
            self.assertEqual(len(requests),1)
            # Different tablet IP is not quarantined by the first one.
            with self.assertRaisesRegex(fk.SourceError,'Nie można pobrać'):
                fetch(fk.build('192.168.1.41','secret',server.server_port,5))
            self.assertEqual(len(requests),2)
        finally:
            server.shutdown();server.server_close();thread.join()
