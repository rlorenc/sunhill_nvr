"""FTP/FTPS/SFTP backup clients with safe publication and read-back verification."""
from __future__ import annotations
import base64
import contextlib
import ftplib
import hashlib
import hmac
import logging
import ipaddress
import re
import socket
import ssl


class TransferError(RuntimeError):
    pass

class DestinationUnavailable(TransferError):
    pass


def address(host, port):
    """Resolve once, reject sensitive local destinations; private LAN is allowed."""
    for family, _, _, _, sockaddr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip=ipaddress.ip_address(sockaddr[0].split('%')[0]);ip=getattr(ip,'ipv4_mapped',None) or ip
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
            continue
        return sockaddr[0]
    raise TransferError('destination address not allowed')


def fingerprint(key):
    return 'SHA256:'+base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')


class ImplicitFTP(ftplib.FTP_TLS):
    def connect_tls(self, ip, host, port):
        self.host=host;self.port=port
        raw=socket.create_connection((ip,port),self.timeout)
        try:self.sock=self.context.wrap_socket(raw,server_hostname=host)
        except BaseException:raw.close();raise
        self.af=self.sock.family
        self.file=self.sock.makefile('r',encoding=self.encoding)
        self.welcome=self.getresp()
        return self.welcome


@contextlib.contextmanager
def connect(destination):
    d=destination;host=d['host'];port=d['port']
    try:ip=address(host,port)
    except (OSError,ValueError,TransferError):raise DestinationUnavailable('destination unavailable') from None
    if d['protocol']=='sftp':
        import paramiko
        # Never pass remote library messages (including server-controlled text)
        # to the application's journal.
        logging.getLogger('paramiko').setLevel(logging.CRITICAL)
        try:sock=socket.create_connection((ip,port),timeout=15)
        except OSError:raise DestinationUnavailable('destination unavailable') from None
        transport=None;client=None;ready=False
        try:
            transport=paramiko.Transport(sock)
            transport.banner_timeout=15;transport.auth_timeout=15;transport.channel_timeout=15
            transport.start_client(timeout=15)
            if not hmac.compare_digest(fingerprint(transport.get_remote_server_key()),d['host_key_fingerprint']):
                raise TransferError('SSH host key mismatch')
            transport.auth_password(d['username'],d['password'],fallback=False)
            client=paramiko.SFTPClient.from_transport(transport)
            client.get_channel().settimeout(30)
            ready=True;yield SFTP(client)
        except Exception:
            if not ready:raise DestinationUnavailable('destination unavailable or SSH verification failed') from None
            raise
        finally:
            if client is not None:client.close()
            if transport is not None:transport.close()
            sock.close()
    else:
        tls=d['protocol']=='ftps'
        if tls:
            cls=ImplicitFTP if d.get('tls_mode')=='implicit' else ftplib.FTP_TLS
            ftp=cls(context=ssl.create_default_context(),timeout=30,encoding='utf-8')
        else:ftp=ftplib.FTP(timeout=30,encoding='utf-8')
        ready=False
        try:
            if isinstance(ftp,ImplicitFTP):ftp.connect_tls(ip,host,port)
            else:
                ftp.connect(ip,port);ftp.host=host
                if tls:ftp.auth()
            ftp.login(d['username'],d['password'])
            if tls:ftp.prot_p()
            ftp.set_pasv(True)
            # Never follow an address provided in a PASV response.
            ftp.trust_server_pasv_ipv4_address=False
            ready=True;yield FTP(ftp)
        except Exception:
            if not ready:raise DestinationUnavailable('destination unavailable or authentication failed') from None
            raise
        finally:ftp.close()


def components(path):
    parts=path.strip('/').split('/') if path.strip('/') else []
    if any(not re.fullmatch(r'[A-Za-z0-9._+ -]{1,180}',p) or p in ('.','..') for p in parts):
        raise ValueError('invalid remote path')
    return parts


def _before_publish(reader):
    callback=getattr(reader,'before_publish',None)
    if callback:callback()


def _verify_existing(client,path,reader,size,check):
    if client.inspect(path,check)!=size:raise TransferError('existing remote file differs')
    while reader.read(256*1024):pass
    if reader.size!=size or not hmac.compare_digest(client.inspect(path,check,digest=True),reader.digest.hexdigest()):
        raise TransferError('existing remote file differs')
    reader.reused_remote=True
    _before_publish(reader)
    check()


class FTP:
    def __init__(self,client):self.client=client;self.home=None
    def _enter(self,path):
        ftp=self.client;parts=components(path);name=parts.pop()
        if self.home is None:self.home=ftp.pwd()
        ftp.cwd('/' if path.startswith('/') else self.home)
        for part in parts:
            try:ftp.cwd(part)
            except ftplib.error_perm as exc:
                if not str(exc).startswith('550'):raise
                try:ftp.mkd(part)
                except ftplib.error_perm:pass
                ftp.cwd(part)
        return name
    def _size(self,name):
        ftp=self.client;ftp.voidcmd('TYPE I')
        try:
            size=ftp.size(name)
            if not isinstance(size,int) or size<0:raise TransferError('invalid remote size')
            return size
        except ftplib.error_perm as exc:
            if not str(exc).startswith('550'):raise
            # 550 also means access denied. Only a successful directory
            # listing with the name absent can establish nonexistence.
            try:names=[n for n,_ in ftp.mlsd()]
            except ftplib.error_perm:
                try:names=ftp.nlst()
                except ftplib.error_perm:raise TransferError('cannot verify remote path') from None
            if any(n.rstrip('/').rsplit('/',1)[-1].casefold()==name.casefold() for n in names):
                raise TransferError('cannot inspect existing remote file')
            return None
    def inspect(self,path,check,*,digest=False):
        name=self._enter(path);check();size=self._size(name)
        if not digest or size is None:return size
        sha=hashlib.sha256();count=0
        def consume(chunk):
            nonlocal count
            check();sha.update(chunk);count+=len(chunk)
        self.client.retrbinary('RETR '+name,consume,blocksize=256*1024)
        if count!=size:raise TransferError('remote file changed')
        return sha.hexdigest()
    def upload(self,path,reader,size,check):
        ftp=self.client;name=self._enter(path);check();mp4=name.lower().endswith('.mp4')
        if mp4 and self._size(name) is not None:
            _verify_existing(self,path,reader,size,check);return
        ftp.storbinary('STOR '+name+'.part',reader,blocksize=256*1024)
        ftp.voidcmd('TYPE I')
        if ftp.size(name+'.part')!=size:raise TransferError('remote size mismatch')
        _before_publish(reader);check()
        if mp4 and self._size(name) is not None:
            # Never overwrite, even on an FTP server where RNTO replaces.
            # The singleton worker and collision-family lock cover our writers;
            # FTP cannot atomically exclude unrelated external writers.
            raise TransferError('remote file appeared during transfer')
        try:ftp.rename(name+'.part',name)
        except ftplib.error_perm:
            if not hasattr(reader,'digest') or ftp.size(name)!=size:raise
            if not hmac.compare_digest(self.inspect(path,check,digest=True),reader.digest.hexdigest()):raise TransferError('existing remote file differs')
            try:ftp.delete(name+'.part')
            except ftplib.error_perm:pass
        if ftp.size(name)!=size:raise TransferError('remote size mismatch')


class SFTP:
    def __init__(self,client):self.client=client
    def _enter(self,path):
        client=self.client;parts=components(path);name=parts.pop();root='/' if path.startswith('/') else '.'
        for part in parts:
            root=root.rstrip('/')+'/'+part
            try:client.stat(root)
            except FileNotFoundError:
                try:client.mkdir(root)
                except OSError:client.stat(root)
        return root.rstrip('/')+'/'+name
    def inspect(self,path,check,*,digest=False):
        final=self._enter(path);check()
        try:size=self.client.stat(final).st_size
        except FileNotFoundError:return None
        if not digest:return size
        sha=hashlib.sha256();count=0
        with self.client.open(final,'rb') as previous:
            while True:
                check();chunk=previous.read(256*1024)
                if not chunk:break
                sha.update(chunk);count+=len(chunk)
        if count!=size:raise TransferError('remote file changed')
        return sha.hexdigest()
    def upload(self,path,reader,size,check):
        client=self.client;final=self._enter(path);partial=final+'.part';check();mp4=final.lower().endswith('.mp4')
        if mp4 and self.inspect(path,check) is not None:
            _verify_existing(self,path,reader,size,check);return
        client.putfo(reader,partial,file_size=size,confirm=True)
        if client.stat(partial).st_size!=size:raise TransferError('remote size mismatch')
        _before_publish(reader);check()
        if mp4 and self.inspect(path,check) is not None:raise TransferError('remote file appeared during transfer')
        try:
            if mp4:client.rename(partial,final) # standard SFTP: no replacement
            else:
                try:client.posix_rename(partial,final)
                except OSError:client.rename(partial,final)
        except OSError:
            if not hasattr(reader,'digest') or client.stat(final).st_size!=size:raise
            if not hmac.compare_digest(self.inspect(path,check,digest=True),reader.digest.hexdigest()):raise TransferError('existing remote file differs')
            try:client.remove(partial)
            except OSError:pass
        if client.stat(final).st_size!=size:raise TransferError('remote size mismatch')


class SessionPool:
    """Exclusive, bounded leases across transfer batches of one backup process.

    Never replay an operation after a network error or unknown publication.
    Discard a failed session; normal durable retry opens a new connection.
    Sessions are scoped to the complete destination including credentials and
    TLS/pin options. No network operations while holding the pool mutex.
    """
    def __init__(self, *, connect=connect, maximum=4, idle_seconds=30, monotonic=None):
        import threading,time
        if not 1<=maximum<=4 or idle_seconds<=0:raise ValueError('invalid session pool')
        self._connect=connect;self._max=maximum;self._idle_seconds=idle_seconds
        self._clock=monotonic or time.monotonic
        self._lock=threading.Lock();self._idle=[];self._leased=0;self._closed=False

    @staticmethod
    def _close(entry):
        # Closing is best effort, and must not hide an upload exception.
        with contextlib.suppress(Exception):entry[1].__exit__(None,None,None)

    @contextlib.contextmanager
    def connect(self,destination):
        import json
        # The lookup key is a fingerprint; no credentials are persisted.
        key=hashlib.sha256(json.dumps(destination,sort_keys=True,separators=(',',':')).encode()).digest()
        entry=None;discard=[]
        with self._lock:
            if self._closed:raise RuntimeError('backup session pool closed')
            if self._leased>=self._max:raise RuntimeError('backup session capacity exceeded')
            now=self._clock()
            retained=[]
            for candidate in self._idle:
                if now-candidate[3]>=self._idle_seconds:discard.append(candidate)
                elif entry is None and candidate[0]==key:entry=candidate
                else:retained.append(candidate)
            self._idle=retained
            if entry is None and len(self._idle)+self._leased>=self._max and self._idle:
                discard.append(self._idle.pop(0))
            self._leased+=1
        for candidate in discard:self._close(candidate)
        healthy=False
        try:
            if entry is None:
                cm=self._connect(destination)
                client=cm.__enter__()
                entry=(key,cm,client,self._clock())
            yield entry[2]
            healthy=True
        finally:
            with self._lock:
                self._leased-=1
                keep=entry is not None and healthy and not self._closed
                if keep:self._idle.append((*entry[:3],self._clock()))
            if entry is not None and not keep:self._close(entry)

    def expire(self):
        with self._lock:
            now=self._clock();expired=[e for e in self._idle if now-e[3]>=self._idle_seconds]
            self._idle=[e for e in self._idle if now-e[3]<self._idle_seconds]
        for entry in expired:self._close(entry)

    def close(self):
        with self._lock:
            self._closed=True;entries=self._idle;self._idle=[]
        for entry in entries:self._close(entry)

    def __enter__(self):return self
    def __exit__(self,*_):self.close()
