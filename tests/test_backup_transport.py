"""Loopback wire tests for FTP and both FTPS modes, using a minimal test server.

This is not certification against a commercial FTP server. SFTP tests use a
real Paramiko protocol server when the Ubuntu dependency is available.
"""
import contextlib,hashlib,io,os,socket,socketserver,ssl,subprocess,tempfile,threading,unittest
from pathlib import Path
from sys import path
from unittest.mock import patch
path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from sunhill_nvr import backup,backup_transport

class WireFTP(socketserver.BaseRequestHandler):
 def handle(self):
    server=self.server;conn=self.request;data_listener=None;file=None;cwd='/';source=None;secure_data=False
    def reply(text):conn.sendall((text+'\r\n').encode())
    try:
        if server.mode=='implicit':conn=server.context.wrap_socket(conn,server_side=True)
        file=conn.makefile('rb');reply('220 test FTP')
        while line:=file.readline():
            line=line.decode().rstrip('\r\n');cmd,_,arg=line.partition(' ');cmd=cmd.upper()
            if cmd=='AUTH':
                reply('234 TLS ready');file.close();conn=server.context.wrap_socket(conn,server_side=True);file=conn.makefile('rb')
            elif cmd=='USER':reply('331 password required')
            elif cmd=='PASS':server.auth.append(arg);reply('230 logged in')
            elif cmd in ('TYPE','PBSZ'):reply('200 OK')
            elif cmd=='PROT':secure_data=True;reply('200 protected')
            elif cmd=='CWD':
                target=arg if arg.startswith('/') else cwd.rstrip('/')+'/'+arg
                if target not in server.dirs:reply('550 missing')
                else:cwd=target;reply('250 OK')
            elif cmd=='MKD':
                target=cwd.rstrip('/')+'/'+arg;server.dirs.add(target);reply('257 directory created')
            elif cmd in ('PASV','EPSV'):
                data_listener=socket.socket();data_listener.bind(('127.0.0.1',0));data_listener.listen();data_listener.settimeout(4);port=data_listener.getsockname()[1]
                reply('229 Entering Extended Passive Mode (|||'+str(port)+'|)' if cmd=='EPSV' else f'227 Entering Passive Mode (127,0,0,1,{port//256},{port%256})')
            elif cmd in ('STOR','RETR'):
                reply('150 ready');data,_=data_listener.accept();data_listener.close();data_listener=None
                data.settimeout(4)
                if secure_data:data=server.context.wrap_socket(data,server_side=True)
                name=cwd.rstrip('/')+'/'+arg
                if cmd=='STOR':
                    chunks=[]
                    while chunk:=data.recv(65536):chunks.append(chunk)
                    server.files[name]=b''.join(chunks);server.stores.append(name)
                else:server.retrieves.append(name);data.sendall(server.files[name])
                if secure_data:data.unwrap().close()
                else:data.close()
                reply('226 complete')
            elif cmd=='SIZE':
                name=cwd.rstrip('/')+'/'+arg
                reply('213 '+str(len(server.files[name])) if name in server.files else '550 missing')
            elif cmd=='RNFR':source=cwd.rstrip('/')+'/'+arg;reply('350 ready')
            elif cmd=='RNTO':
                name=cwd.rstrip('/')+'/'+arg
                if name in server.files:reply('550 already exists')
                else:server.files[name]=server.files.pop(source);reply('250 renamed')
            elif cmd=='DELE':server.files.pop(cwd.rstrip('/')+'/'+arg,None);reply('250 deleted')
            elif cmd=='QUIT':reply('221 bye');return
            else:reply('502 unsupported')
    except (OSError,ValueError):pass
    finally:
        if data_listener:data_listener.close()
        if file:file.close()
        conn.close()

@contextlib.contextmanager
def ftp_server(mode,context=None):
    server=socketserver.ThreadingTCPServer(('127.0.0.1',0),WireFTP);server.daemon_threads=True;server.mode=mode;server.context=context;server.auth=[];server.dirs={'/'};server.files={};server.stores=[];server.retrieves=[]
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:yield server
    finally:server.shutdown();server.server_close();thread.join(timeout=3)

class TransportTests(unittest.TestCase):
 def setUp(self):
    self.local=patch('sunhill_nvr.backup_transport.address',return_value='127.0.0.1');self.local.start();self.addCleanup(self.local.stop)
 def send(self,server,protocol,mode=None):
    d={'host':'localhost','port':server.server_address[1],'protocol':protocol,'username':'user','password':'secret','directory':'/target'}
    if mode:d['tls_mode']=mode
    raw=os.urandom(500000)
    for _ in range(2): # exercise retry when final exists and overwrite is refused
        with backup_transport.connect(d) as client:client.upload('/target/alarm/cam/recording.mp4',backup.Reader(io.BytesIO(raw),lambda:None),len(raw),lambda:None)
        self.assertEqual(server.files['/target/alarm/cam/recording.mp4'],raw)
        self.assertNotIn('/target/alarm/cam/recording.mp4.part',server.files)
    reader=backup.Reader(io.BytesIO(raw),lambda:None);reader.recover_existing=True
    with backup_transport.connect(d) as client:client.upload('/target/alarm/cam/recording.mp4',reader,len(raw),lambda:None)
    self.assertEqual(len(server.stores),2);self.assertEqual(len(server.retrieves),2);self.assertEqual(reader.size,len(raw))
    conflict=backup.Reader(io.BytesIO(b'x'*len(raw)),lambda:None);conflict.recover_existing=True
    with backup_transport.connect(d) as client:
        with self.assertRaises(backup_transport.TransferError):client.upload('/target/alarm/cam/recording.mp4',conflict,len(raw),lambda:None)
    self.assertEqual(len(server.stores),2);self.assertEqual(server.files['/target/alarm/cam/recording.mp4'],raw)
    self.assertEqual(server.auth,['secret','secret','secret','secret'])
 def test_ftp_actual_wire_and_rename_retry(self):
    with ftp_server('plain') as server:self.send(server,'ftp')
 def tls(self,mode):
    with tempfile.TemporaryDirectory() as d:
        cert=Path(d)/'cert.pem';key=Path(d)/'key.pem'
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=localhost','-addext','subjectAltName=DNS:localhost','-keyout',str(key),'-out',str(cert)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        server_context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);server_context.load_cert_chain(cert,key)
        client_context=ssl.create_default_context(cafile=str(cert))
        with ftp_server(mode,server_context) as server:
            with patch('sunhill_nvr.backup_transport.ssl.create_default_context',return_value=client_context):self.send(server,'ftps',mode)
            before=len(server.auth)
            # Untrusted cert must fail before transmitting credentials.
            with self.assertRaises(backup_transport.DestinationUnavailable):
                with backup_transport.connect({'host':'localhost','port':server.server_address[1],'protocol':'ftps','tls_mode':mode,'username':'user','password':'secret','directory':'/target'}):pass
            self.assertEqual(len(server.auth),before)
 def test_ftps_explicit_actual_wire(self):self.tls('explicit')
 def test_ftps_implicit_actual_wire(self):self.tls('implicit')
 def test_sensitive_addresses_rejected(self):
    self.local.stop()
    for addr in ('127.0.0.1','169.254.169.254','0.0.0.0','::1','::ffff:127.0.0.1'):
        with self.subTest(addr=addr),self.assertRaises(backup_transport.TransferError):backup_transport.address(addr,21)

if __name__=='__main__':unittest.main()
