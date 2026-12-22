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
            elif cmd=='PWD':reply('257 "'+cwd+'"')
            elif cmd=='CWD':
                target=arg if arg.startswith('/') else cwd.rstrip('/')+'/'+arg
                if target not in server.dirs:reply('550 missing')
                else:cwd=target;reply('250 OK')
            elif cmd=='MKD':
                target=cwd.rstrip('/')+'/'+arg;server.dirs.add(target);reply('257 directory created')
            elif cmd in ('PASV','EPSV'):
                if data_listener:data_listener.close()
                data_listener=socket.socket();data_listener.bind(('127.0.0.1',0));data_listener.listen();data_listener.settimeout(4);port=data_listener.getsockname()[1]
                reply('229 Entering Extended Passive Mode (|||'+str(port)+'|)' if cmd=='EPSV' else f'227 Entering Passive Mode (127,0,0,1,{port//256},{port%256})')
            elif cmd in ('STOR','RETR','NLST'):
                reply('150 ready');data,_=data_listener.accept();data_listener.close();data_listener=None
                data.settimeout(4)
                if secure_data:data=server.context.wrap_socket(data,server_side=True)
                name=cwd.rstrip('/')+'/'+arg
                if cmd=='STOR':
                    chunks=[]
                    while chunk:=data.recv(65536):chunks.append(chunk)
                    server.files[name]=b''.join(chunks);server.stores.append(name)
                elif cmd=='RETR':server.retrieves.append(name);data.sendall(server.files[name])
                else:data.sendall(''.join(p.rsplit('/',1)[-1]+'\r\n' for p in server.files if p.rsplit('/',1)[0]==cwd).encode())
                if secure_data:data.unwrap().close()
                else:data.close()
                reply('226 complete')
            elif cmd=='SIZE':
                name=cwd.rstrip('/')+'/'+arg
                reply('213 '+str(len(server.files[name])) if name in server.files and name not in server.deny_size else '550 missing or permission denied')
            elif cmd=='RNFR':source=cwd.rstrip('/')+'/'+arg;reply('350 ready')
            elif cmd=='RNTO':
                name=cwd.rstrip('/')+'/'+arg
                if name in server.files and not server.overwrite:reply('550 already exists')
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
    server=socketserver.ThreadingTCPServer(('127.0.0.1',0),WireFTP);server.daemon_threads=True;server.mode=mode;server.context=context;server.auth=[];server.dirs={'/'};server.files={};server.stores=[];server.retrieves=[];server.overwrite=False;server.deny_size=set()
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
    self.assertEqual(len(server.stores),1);self.assertEqual(len(server.retrieves),2);self.assertEqual(reader.size,len(raw))
    conflict=backup.Reader(io.BytesIO(b'x'*len(raw)),lambda:None);conflict.recover_existing=True
    with backup_transport.connect(d) as client:
        with self.assertRaises(backup_transport.TransferError):client.upload('/target/alarm/cam/recording.mp4',conflict,len(raw),lambda:None)
    self.assertEqual(len(server.stores),1);self.assertEqual(server.files['/target/alarm/cam/recording.mp4'],raw)
    self.assertEqual(server.auth,['secret','secret','secret','secret'])
    self.assertEqual(server.files['/target/alarm/cam/recording.mp4'],raw)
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
 def test_ftp_overwriting_server_and_relative_paths(self):
    with ftp_server('plain') as server:
        server.overwrite=True
        d={'host':'localhost','port':server.server_address[1],'protocol':'ftp','username':'user','password':'secret','directory':'target'}
        path='target/incident/01_Brama/recording.mp4';remote='/'+path;raw=b'original'
        with backup_transport.connect(d) as client:
            self.assertIsNone(client.inspect(path,lambda:None))
            client.upload(path,backup.Reader(io.BytesIO(raw),lambda:None),len(raw),lambda:None)
            self.assertEqual(client.inspect(path,lambda:None,digest=True),hashlib.sha256(raw).hexdigest())
            with self.assertRaises(backup_transport.TransferError):client.upload(path,backup.Reader(io.BytesIO(b'replaced'),lambda:None),len(raw),lambda:None)
        self.assertEqual(server.files[remote],raw);self.assertEqual(len(server.stores),1)
 def test_ftp_file_appears_before_rename(self):
    with ftp_server('plain') as server:
        server.overwrite=True
        d={'host':'localhost','port':server.server_address[1],'protocol':'ftp','username':'user','password':'secret','directory':'/target'}
        path='/target/incident/01_Brama/recording.mp4';raw=b'original';reader=backup.Reader(io.BytesIO(raw),lambda:None)
        reader.before_publish=lambda:server.files.update({path:b'conflict'})
        with backup_transport.connect(d) as client:
            with self.assertRaises(backup_transport.TransferError):client.upload(path,reader,len(raw),lambda:None)
        self.assertEqual(server.files[path],b'conflict');self.assertEqual(server.files[path+'.part'],raw)
 def test_ftp_550_permission_denied_is_not_absence(self):
    with ftp_server('plain') as server:
        server.overwrite=True;d={'host':'localhost','port':server.server_address[1],'protocol':'ftp','username':'user','password':'secret','directory':'/target'}
        path='/target/incident/01_Brama/test.mp4';raw=b'original'
        with backup_transport.connect(d) as client:client.upload(path,backup.Reader(io.BytesIO(raw),lambda:None),len(raw),lambda:None)
        server.deny_size.add(path)
        with backup_transport.connect(d) as client:
            with self.assertRaises(backup_transport.TransferError):client.upload(path,backup.Reader(io.BytesIO(b'replaced'),lambda:None),len(raw),lambda:None)
        self.assertEqual(server.files[path],raw);self.assertEqual(len(server.stores),1)
 def test_sensitive_addresses_rejected(self):
    self.local.stop()
    for addr in ('127.0.0.1','169.254.169.254','0.0.0.0','::1','::ffff:127.0.0.1'):
        with self.subTest(addr=addr),self.assertRaises(backup_transport.TransferError):backup_transport.address(addr,21)

 def test_sftp_transport_with_local_filesystem_double(self):
    # The double deliberately supports an overwriting posix_rename, to prove
    # that MP4 publication never invokes it. No SSH handshake is claimed here.
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory);calls=[]
        class Local:
            def path(self,p):return root/p.lstrip('/').removeprefix('./')
            def stat(self,p):return self.path(p).stat()
            def mkdir(self,p):self.path(p).mkdir()
            def open(self,p,mode):return self.path(p).open(mode)
            def putfo(self,reader,p,**kwargs):
                calls.append('putfo')
                with self.open(p,'wb') as f:
                    while chunk:=reader.read(4):f.write(chunk)
            def rename(self,a,b):
                calls.append('rename')
                if self.path(b).exists():raise FileExistsError(b)
                self.path(a).rename(self.path(b))
            def posix_rename(self,a,b):calls.append('posix_rename');self.path(a).replace(self.path(b))
            def remove(self,p):self.path(p).unlink()
        client=backup_transport.SFTP(Local());path='/target/incident/01_Brama/test.mp4';raw=b'original'
        for _ in range(2):client.upload(path,backup.Reader(io.BytesIO(raw),lambda:None),len(raw),lambda:None)
        self.assertEqual(calls,['putfo','rename']);self.assertEqual(client.inspect(path,lambda:None,digest=True),hashlib.sha256(raw).hexdigest())
        with self.assertRaises(backup_transport.TransferError):client.upload(path,backup.Reader(io.BytesIO(b'replaced'),lambda:None),len(raw),lambda:None)
        self.assertEqual(client.client.path(path).read_bytes(),raw)
        conflict=path.replace('test.mp4','other.mp4');reader=backup.Reader(io.BytesIO(raw),lambda:None);reader.before_publish=lambda:client.client.path(conflict).write_bytes(b'conflict')
        with self.assertRaises(backup_transport.TransferError):client.upload(conflict,reader,len(raw),lambda:None)
        self.assertEqual(client.client.path(conflict).read_bytes(),b'conflict');self.assertNotIn('posix_rename',calls)
 def test_sftp_real_wire_when_paramiko_available(self):
    try:import paramiko
    except ImportError:self.skipTest('Paramiko unavailable: real SFTP wire test requires Ubuntu dependency')
    import time
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory);hostkey=paramiko.RSAKey.generate(2048);renames=[];auth=[];stores=[]
        class Auth(paramiko.ServerInterface):
            def check_auth_password(self,username,password):
                auth.append((username,password));return paramiko.AUTH_SUCCESSFUL if (username,password)==('user','secret') else paramiko.AUTH_FAILED
            def get_allowed_auths(self,username):return 'password'
            def check_channel_request(self,kind,chanid):return paramiko.OPEN_SUCCEEDED if kind=='session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED
        class FS(paramiko.SFTPServerInterface):
            def path(self,p):
                path=(root/p.lstrip('/')).resolve()
                if not path.is_relative_to(root):raise PermissionError(p)
                return path
            def stat(self,p):
                try:return paramiko.SFTPAttributes.from_stat(self.path(p).stat())
                except OSError as exc:return paramiko.SFTPServer.convert_errno(exc.errno)
            lstat=stat
            def mkdir(self,p,attr):
                try:self.path(p).mkdir();return paramiko.SFTP_OK
                except OSError as exc:return paramiko.SFTPServer.convert_errno(exc.errno)
            def open(self,p,flags,attr):
                try:
                    fd=os.open(self.path(p),flags,0o600);mode='r+b' if flags&os.O_RDWR else 'wb' if flags&os.O_WRONLY else 'rb';stream=os.fdopen(fd,mode)
                    handle=paramiko.SFTPHandle(flags);handle.readfile=stream;handle.writefile=stream
                    if flags&(os.O_WRONLY|os.O_RDWR):stores.append(p)
                    return handle
                except OSError as exc:return paramiko.SFTPServer.convert_errno(exc.errno)
            def rename(self,a,b):
                renames.append('rename')
                if self.path(b).exists():return paramiko.SFTP_FAILURE
                try:self.path(a).rename(self.path(b));return paramiko.SFTP_OK
                except OSError as exc:return paramiko.SFTPServer.convert_errno(exc.errno)
            def posix_rename(self,a,b):
                renames.append('posix_rename')
                try:self.path(a).replace(self.path(b));return paramiko.SFTP_OK
                except OSError as exc:return paramiko.SFTPServer.convert_errno(exc.errno)
        class WireSSH(socketserver.BaseRequestHandler):
            def handle(self):
                transport=paramiko.Transport(self.request);transport.add_server_key(hostkey);transport.set_subsystem_handler('sftp',paramiko.SFTPServer,FS)
                try:
                    transport.start_server(server=Auth());channel=transport.accept(5)
                    if channel is not None:
                        while transport.is_active():time.sleep(.02)
                except (OSError,EOFError,paramiko.SSHException):pass
                finally:transport.close()
        server=socketserver.ThreadingTCPServer(('127.0.0.1',0),WireSSH);server.daemon_threads=True;thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            d={'host':'localhost','port':server.server_address[1],'protocol':'sftp','username':'user','password':'secret','directory':'/target','host_key_fingerprint':backup_transport.fingerprint(hostkey)};path='/target/incident/01_Brama/test.mp4';raw=os.urandom(500000)
            for _ in range(2):
                with backup_transport.connect(d) as client:client.upload(path,backup.Reader(io.BytesIO(raw),lambda:None),len(raw),lambda:None)
            with backup_transport.connect(d) as client:
                self.assertEqual(client.inspect(path,lambda:None,digest=True),hashlib.sha256(raw).hexdigest())
                with self.assertRaises(backup_transport.TransferError):client.upload(path,backup.Reader(io.BytesIO(b'x'*len(raw)),lambda:None),len(raw),lambda:None)
            self.assertEqual((root/path.lstrip('/')).read_bytes(),raw);self.assertEqual(renames,['rename']);self.assertEqual(stores,[path+'.part'])
            before=len(auth)
            with self.assertRaises(backup_transport.DestinationUnavailable):
                with backup_transport.connect({**d,'host_key_fingerprint':'SHA256:'+'A'*43}):pass
            self.assertEqual(len(auth),before)
        finally:server.shutdown();server.server_close();thread.join(timeout=3)

if __name__=='__main__':unittest.main()
