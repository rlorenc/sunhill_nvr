"""Upload-only FTP/FTPS/SFTP clients. No shell, credentials in argv, or plaintext logs."""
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


class FTP:
    def __init__(self,client):self.client=client
    def upload(self,path,reader,size,check):
        ftp=self.client;parts=components(path);name=parts.pop()
        if path.startswith('/'):ftp.cwd('/')
        for part in parts:
            try:ftp.cwd(part)
            except ftplib.error_perm as exc:
                if not str(exc).startswith('550'):raise
                try:ftp.mkd(part)
                except ftplib.error_perm:pass
                ftp.cwd(part)
        check()
        if getattr(reader,'recover_existing',False):
            # A prior attempt may have committed the final name just before
            # losing its SQLite transaction. Verify it before another STOR.
            ftp.voidcmd('TYPE I')
            try:existing=ftp.size(name)
            except ftplib.error_perm as exc:
                if not str(exc).startswith('550'):raise
                existing=None
            if existing is not None:
                if existing!=size:raise TransferError('existing remote file differs')
                while reader.read(256*1024):pass
                digest=hashlib.sha256()
                def consume(chunk):check();digest.update(chunk)
                ftp.retrbinary('RETR '+name,consume,blocksize=256*1024)
                if reader.size!=size or not hmac.compare_digest(digest.digest(),reader.digest.digest()):raise TransferError('existing remote file differs')
                check();return
        ftp.storbinary('STOR '+name+'.part',reader,blocksize=256*1024)
        ftp.voidcmd('TYPE I')
        if ftp.size(name+'.part')!=size:raise TransferError('remote size mismatch')
        check()
        try:ftp.rename(name+'.part',name)
        except ftplib.error_perm:
            # Crash after a successful remote rename but before the SQLite
            # commit: accept an existing final only after verifying its bytes.
            if not hasattr(reader,'digest') or ftp.size(name)!=size:raise
            digest=hashlib.sha256()
            def consume(chunk):check();digest.update(chunk)
            ftp.retrbinary('RETR '+name,consume,blocksize=256*1024)
            if not hmac.compare_digest(digest.digest(),reader.digest.digest()):raise TransferError('existing remote file differs')
            try:ftp.delete(name+'.part')
            except ftplib.error_perm:pass
        if ftp.size(name)!=size:raise TransferError('remote size mismatch')


class SFTP:
    def __init__(self,client):self.client=client
    def upload(self,path,reader,size,check):
        client=self.client;parts=components(path);name=parts.pop();root='/' if path.startswith('/') else '.'
        for part in parts:
            root=root.rstrip('/')+'/'+part
            try:client.stat(root)
            except FileNotFoundError:
                try:client.mkdir(root)
                except OSError:client.stat(root)
        final=root.rstrip('/')+'/'+name;partial=final+'.part'
        check()
        if getattr(reader,'recover_existing',False):
            try:existing=client.stat(final).st_size
            except FileNotFoundError:existing=None
            if existing is not None:
                if existing!=size:raise TransferError('existing remote file differs')
                while reader.read(256*1024):pass
                digest=hashlib.sha256()
                with client.open(final,'rb') as previous:
                    while True:
                        check();chunk=previous.read(256*1024)
                        if not chunk:break
                        digest.update(chunk)
                if reader.size!=size or not hmac.compare_digest(digest.digest(),reader.digest.digest()):raise TransferError('existing remote file differs')
                check();return
        client.putfo(reader,partial,file_size=size,confirm=True)
        if client.stat(partial).st_size!=size:raise TransferError('remote size mismatch')
        check()
        try:client.posix_rename(partial,final)
        except OSError:
            # Standard SFTP rename is sufficient when the final name is new.
            try:client.rename(partial,final)
            except OSError:
                if not hasattr(reader,'digest') or client.stat(final).st_size!=size:raise
                digest=hashlib.sha256()
                with client.open(final,'rb') as previous:
                    while True:
                        check();chunk=previous.read(256*1024)
                        if not chunk:break
                        digest.update(chunk)
                if not hmac.compare_digest(digest.digest(),reader.digest.digest()):raise TransferError('existing remote file differs')
                try:client.remove(partial)
                except OSError:pass
        if client.stat(final).st_size!=size:raise TransferError('remote size mismatch')
