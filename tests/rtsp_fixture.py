"""Synthetic loopback RTSP/RTP source, shared by native acceptance tests."""
import re, socket, struct, subprocess, threading, time

class Camera:
    def __init__(self, *, continuous=False):
        self.continuous=continuous;self.stop=threading.Event();self.clients=set();self.workers=[];self.lock=threading.Lock()
        raw = subprocess.check_output(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i',
            'color=blue:s=64x48:r=10:d=2','-c:v','libx264','-tune','zerolatency',
            '-x264-params','aud=1:keyint=10','-f','h264','pipe:1'])
        self.frames = []
        for nal in re.split(rb'\x00\x00\x00?\x01',raw):
            if not nal:continue
            if nal[0]&31 == 9 or not self.frames:self.frames.append([])
            self.frames[-1].append(nal)
        self.audio = subprocess.check_output(['ffmpeg','-hide_banner','-loglevel','error','-f','lavfi','-i',
            'sine=frequency=440:sample_rate=8000:duration=2','-c:a','pcm_alaw','-f','alaw','pipe:1'])
        self.server = socket.socket()
        try:self.server.bind(('127.0.0.1',0));self.server.listen(8 if continuous else 1)
        except BaseException:self.server.close();raise
        self.server.settimeout(.25 if continuous else 10)
        self.port = self.server.getsockname()[1]
        self.errors = [];self.played = threading.Event()
        self.thread = threading.Thread(target=self.serve_many if continuous else self.serve,daemon=True);self.thread.start()

    def close(self):
        self.stop.set();self.server.close();self.thread.join(timeout=12)
        with self.lock:
            for client in self.clients:
                try:client.shutdown(socket.SHUT_RDWR)
                except OSError:pass
        for worker in self.workers:worker.join(timeout=2)

    def serve_many(self):
        while not self.stop.is_set():
            try:client,_=self.server.accept()
            except TimeoutError:continue
            except OSError:
                if not self.stop.is_set():raise
                return
            with self.lock:self.clients.add(client)
            worker=threading.Thread(target=self.serve,args=(client,),daemon=True)
            self.workers.append(worker);worker.start()

    def serve(self,client=None):
        try:
            if client is None:client,_=self.server.accept()
            client.settimeout(10)
            with client,client.makefile('rb') as stream:
                channels={}
                while True:
                    line=stream.readline().decode('ascii').strip()
                    if not line:raise RuntimeError('client closed before PLAY')
                    method,url,_=line.split();headers={}
                    while True:
                        header=stream.readline().decode('ascii').strip()
                        if not header:break
                        key,value=header.split(':',1);headers[key.lower()]=value.strip()
                    body=b'';extra=''
                    if method=='OPTIONS':extra='Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n'
                    elif method=='DESCRIBE':
                        body=('v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=fixture\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\na=control:*\r\n'
                            'm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=fmtp:96 packetization-mode=1\r\na=control:trackID=0\r\n'
                            'm=audio 0 RTP/AVP 8\r\na=rtpmap:8 PCMA/8000/1\r\na=control:trackID=1\r\n').encode()
                        extra=f'Content-Type: application/sdp\r\nContent-Base: rtsp://127.0.0.1:{self.port}/cam/\r\nContent-Length: {len(body)}\r\n'
                    elif method=='SETUP':
                        channel=int(re.search(r'interleaved=(\d+)',headers['transport']).group(1));channels[int(url[-1])]=channel
                        extra=f'Transport: RTP/AVP/TCP;unicast;interleaved={channel}-{channel+1}\r\nSession: 12345678\r\n'
                    elif method=='PLAY':extra='Session: 12345678\r\nRange: npt=0.000-\r\n'
                    else:raise RuntimeError('unexpected RTSP request')
                    client.sendall(f'RTSP/1.0 200 OK\r\nCSeq: {headers["cseq"]}\r\n{extra}\r\n'.encode()+body)
                    if method=='PLAY':break
                self.played.set();seq=[0,0]
                def packet(track,payload,timestamp,marker):
                    seq[track]+=1
                    data=struct.pack('!BBHII',0x80,(0x80 if marker else 0)|(96 if track==0 else 8),seq[track],timestamp,100+track)+payload
                    client.sendall(struct.pack('!BBH',36,channels[track],len(data))+data)
                index=0
                while not self.stop.is_set():
                    if not self.continuous and index>=len(self.frames):break
                    frame_index=index%len(self.frames);frame=self.frames[frame_index]
                    if 0 in channels:
                        for j,nal in enumerate(frame):
                            if len(nal)>1400:raise RuntimeError('fixture packet too large')
                            packet(0,nal,index*9000,j==len(frame)-1)
                    if 1 in channels:
                        for j in range(5):
                            offset=(frame_index*5+j)*160;timestamp=(index*5+j)*160
                            packet(1,self.audio[offset:offset+160],timestamp,False)
                    index+=1
                    self.stop.wait(.1 if self.continuous else .02)
                if not self.continuous:time.sleep(.2)
        except (BrokenPipeError,ConnectionResetError) as exc:
            # A failed audio-copy attempt can close the RTSP socket early.
            if not self.played.is_set():self.errors.append(exc)
        except Exception as exc:
            if not self.stop.is_set():self.errors.append(exc)
        finally:
            if client is not None:
                client.close()
                with self.lock:self.clients.discard(client)
