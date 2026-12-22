"""Durable, asynchronous upload of original closed recording segments."""
from __future__ import annotations
import base64
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import threading
import time
import unicodedata
import weakref
from . import alarm_retention,archive_time,database,export_service,recording_settings,security,workers,backup_transport,backup_queue,sql_dialect as sql
from .files import acquire_shared,open_confined,recorded_identity
from .retention import shared_archive_lock,exclusive_worker_lock,RetentionBusy

_STOP=threading.Event()
_PATH_LOCKS=weakref.WeakValueDictionary()
_PATH_LOCKS_GUARD=threading.Lock()

ACTIVE=('queued','running','retrying','waiting')
TERMINAL=('completed','incomplete','failed','cancelled')
MAX_JOBS=64
MAX_TRANSFERS=4  # concurrency, not a bandwidth limit
RETRY_SECONDS=86400
BACKUP_GAP_TOLERANCE_SECONDS=3
BACKUP_TOTAL_GAP_TOLERANCE_PERCENT=1
EVENT=re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,95}\Z')
TOKEN_KEY='backup_token_hash'

class Conflict(ValueError):pass
class Interrupted(RuntimeError):pass
class StoragePressure(RuntimeError):pass
class SegmentBusy(RuntimeError):pass


def dumps(data):return json.dumps(data,sort_keys=True,separators=(',',':'),ensure_ascii=False)


def key_file(db_path, *, create=False):
    """Private key outside the database. Atomic creation; never silently replace a lost key."""
    from cryptography.fernet import Fernet
    path=db_path.parent/'backup-credentials.key'
    try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except FileNotFoundError:
        if not create:raise
        fd,name=tempfile.mkstemp(prefix='.backup-key-',dir=path.parent)
        try:
            with os.fdopen(fd,'wb') as f:f.write(Fernet.generate_key());f.flush();os.fsync(f.fileno())
            from .atomic_publish import publish_new_file
            try:publish_new_file(Path(name),path)
            except FileExistsError:pass
        finally:Path(name).unlink(missing_ok=True)
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as f:
        info=os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode&0o077 or info.st_uid!=os.geteuid():raise ValueError('invalid key file')
        key=f.read(45)
        if len(key)!=44:raise ValueError('invalid key file')
        return Fernet(key),base64.urlsafe_b64decode(key)


def token_valid(db,authorization):
    row=db.execute('SELECT value FROM system_settings WHERE `key`=?',(TOKEN_KEY,)).fetchone()
    if not isinstance(authorization,str) or not re.fullmatch(r'Bearer [A-Za-z0-9_-]{43}',authorization):return False
    return bool(row and hmac.compare_digest(security.token_hash(authorization[7:]),row[0]))


def destination(value):
    if not isinstance(value,dict):raise ValueError('invalid destination')
    required={'protocol','host','username','password','directory'}
    if not required<=set(value) or set(value)-required-{'port','tls_mode','host_key_fingerprint'}:raise ValueError('invalid destination')
    d=dict(value);protocol=d['protocol']
    if protocol not in ('ftp','ftps','sftp'):raise ValueError('invalid protocol')
    for field,maximum in [('host',253),('username',256),('password',4096),('directory',1024)]:
        v=d[field]
        if not isinstance(v,str) or not 1<=len(v)<=maximum or any(ord(c)<32 or ord(c)==127 for c in v):raise ValueError('invalid destination')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}|[0-9A-Fa-f:]{2,45}',d['host']):raise ValueError('invalid host')
    d['directory']=d['directory'].rstrip('/') or '/'
    backup_transport.components(d['directory'])
    if protocol=='ftps':
        d.setdefault('tls_mode','explicit')
        if d['tls_mode'] not in ('explicit','implicit'):raise ValueError('invalid TLS mode')
    elif 'tls_mode' in d:raise ValueError('unexpected TLS mode')
    if protocol=='sftp':
        pin=d.get('host_key_fingerprint')
        if not isinstance(pin,str) or not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}',pin):raise ValueError('SSH host key fingerprint required')
        if len(base64.b64decode(pin[7:]+'=',validate=True))!=32:raise ValueError('invalid host key')
    elif 'host_key_fingerprint' in d:raise ValueError('unexpected SSH host key')
    d.setdefault('port',22 if protocol=='sftp' else 990 if d.get('tls_mode')=='implicit' else 21)
    if type(d['port']) is not int or not 1<=d['port']<=65535:raise ValueError('invalid port')
    return d


def validate(data,now):
    required={'event_id','cameras','start','end','destination'}
    if not isinstance(data,dict) or not required<=set(data) or set(data)-required-{'incident_id'}:raise ValueError('invalid request')
    eid=data['event_id']
    if not isinstance(eid,str) or not EVENT.fullmatch(eid):raise ValueError('invalid event id')
    incident=data.get('incident_id',eid)
    if not isinstance(incident,str) or not EVENT.fullmatch(incident):raise ValueError('invalid incident id')
    start,end=map(export_service.parse_instant,(data['start'],data['end']))
    if not 1970<=start.year<=2099 or not 1970<=end.year<=2099 or not timedelta(0)<end-start<=timedelta(days=1) or end.timestamp()>now+86400:raise ValueError('invalid range')
    cameras=data['cameras']
    if cameras!='all' and (not isinstance(cameras,list) or not 1<=len(cameras)<=256 or any(type(c) is not int or not 1<=c<=2147483647 for c in cameras) or len(set(cameras))!=len(cameras)):raise ValueError('invalid cameras')
    return eid,incident,start.isoformat(),end.isoformat(),sorted(cameras) if cameras!='all' else 'all',destination(data['destination'])


def notification(db,jid,state,now):
    if db.execute("SELECT 1 FROM system_settings WHERE `key`='ha_enabled' AND value='1'").fetchone():
        data=status(db,jid,include_manifest=False)
        db.execute('INSERT INTO pending_notifications(camera_id,source,state,created_at,details_json) VALUES(NULL,?,?,?,?)',('backup:'+jid,state,now,dumps(data)))


def status(db,jid, *, include_manifest=True):
    row=db.execute('SELECT id,event_id,`start`,`end`,created,updated,status,protocol,attempts,error,manifest_json,incident_id FROM backup_jobs WHERE id=?',(jid,)).fetchone()
    if not row:return None
    keys=('job_id','event_id','start','end','created','updated','status','protocol','attempts','error','manifest_json','incident_id')
    result=dict(zip(keys,row));raw=result.pop('manifest_json')
    if include_manifest:result['manifest']=json.loads(raw or 'null')
    result['cameras']=[r[0] for r in db.execute('SELECT camera_id FROM backup_cameras WHERE job_id=? ORDER BY camera_id',(jid,))]
    result['files'],result['bytes']=db.execute('SELECT count(*),coalesce(sum(size),0) FROM backup_files WHERE job_id=?',(jid,)).fetchone()
    result['reused_files'],result['reused_bytes']=db.execute('SELECT count(*),coalesce(sum(size),0) FROM backup_files WHERE job_id=? AND reused=1',(jid,)).fetchone()
    result['in_flight_bytes'],result['read_bps'],result['active_transfers']=db.execute('SELECT coalesce(sum(bytes_read),0),coalesce(sum(read_bps),0),count(*) FROM backup_progress WHERE job_id=? AND updated>=?',(jid,int(time.time())-10)).fetchone() if result['status'] in ACTIVE else (0,0,0)
    return result




def enqueue(db,db_path,authorization,data, *, now=None,archive_lock=None):
    now=int(time.time()) if now is None else int(now)
    eid,incident,start,end,cameras,d=validate(data,now)
    # Enter the short handoff only after validation. The outer stack is
    # released *after* COMMIT, including on an exception or a lost session.
    lock=archive_lock or Path(db_path).with_name('archive.lock')
    with contextlib.ExitStack() as locks, db:
        sql.begin_write(db,'authorization');sql.lock_existing(db,'backup')
        if not token_valid(db,authorization):raise PermissionError('revoked token')
        cipher,key=key_file(db_path,create=not db.execute('SELECT 1 FROM backup_jobs LIMIT 1').fetchone())
        # Preserve the old request hash for omitted/default incident IDs.
        fields=[eid,start,end,cameras,d] if incident==eid else [eid,incident,start,end,cameras,d]
        digest=hmac.new(key,dumps(fields).encode(),hashlib.sha256).hexdigest()
        scope=destination_key(d)
        old=db.execute('SELECT id,request_hash FROM backup_jobs WHERE event_id=?',(eid,)).fetchone()
        if old:
            if not hmac.compare_digest(old[1],digest):raise Conflict('event id already used')
            return status(db,old[0])
        if db.execute("SELECT count(*) FROM backup_jobs WHERE status IN ('queued','running','retrying','waiting')").fetchone()[0]>=MAX_JOBS:raise Conflict('queue full')
        if cameras=='all':
            selected=db.execute("SELECT c.id,c.slug,c.name FROM cameras c JOIN camera_details d ON d.camera_id=c.id WHERE c.enabled=1 AND d.record_mode='rtsp' ORDER BY c.id").fetchall()
        else:
            selected=db.execute('SELECT id,slug,name FROM cameras WHERE id IN ('+','.join('?'*len(cameras))+') ORDER BY id',cameras).fetchall()
            if len(selected)!=len(cameras):raise ValueError('unknown cameras')
        if not selected or len(selected)>256:raise ValueError('no cameras')
        wait_ms=locks.enter_context(alarm_retention.admission(lock))
        sql.insert_once(db,'backup_incidents',('incident_id','layout_version','created'),('incident_id',),(incident,2,now))
        if layout(db,incident)==2:
            for cid,slug,name in selected:
                sql.insert_once(db,'backup_incident_cameras',('incident_id','camera_id','directory_name'),('incident_id','camera_id'),(incident,cid,camera_directory(cid,name)))
        jid=secrets.token_hex(16);expires=int(max(now,export_service.parse_instant(end).timestamp())+RETRY_SECONDS)
        db.execute('INSERT INTO backup_jobs(id,event_id,request_hash,`start`,`end`,created,updated,expires,next_attempt,status,credentials,protocol,incident_id,destination_key) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (jid,eid,digest,start,end,now,now,expires,now,'queued',cipher.encrypt(dumps(d).encode()),d['protocol'],incident,scope))
        db.executemany('INSERT INTO backup_cameras VALUES(?,?,?)',[(jid,cid,slug) for cid,slug,name in selected])
        result=status(db,jid)
        change,until=alarm_retention.extend(db)
    logging.info('Alarm retention %s job=%s wait_ms=%s resume_epoch=%.3f',change,jid,wait_ms,until)
    return result


def cancel(db,jid, *, now=None,transaction=False):
    now=int(time.time()) if now is None else int(now)
    with contextlib.nullcontext() if transaction else db:
        # Match enqueue and HA settings changes: authorization before backup.
        if not transaction:sql.begin_write(db,'authorization')
        else:sql.lock_existing(db,'authorization')
        sql.lock_existing(db,'backup')
        if db.execute("UPDATE backup_jobs SET status='cancelled',credentials=NULL,updated=?,error=NULL WHERE id=? AND status IN ('queued','running','retrying','waiting')",(now,jid)).rowcount:
            notification(db,jid,'backup_cancelled',now)
        return status(db,jid)


def overlaps(first,second,duration,start,end):
    try:
        lo=export_service.parse_instant(start);hi=export_service.parse_instant(end)
        if duration<=0 or not first:return True
        length=timedelta(seconds=duration)
        for stamp in (first,second):
            if stamp is None:continue
            instant=export_service.parse_instant(stamp)
            if instant<hi and instant+length>lo:return True
        return False
    except (ValueError,TypeError,OverflowError):
        return True  # Never rotate an outstanding candidate with unknown time.


def hold_key(jid,sid):
    return 'backup-release:'+jid+':'+sid


def holds(db,relative):
    """Retry deadlines never revoke evidence. Check each job and file version."""
    rows=db.execute("""SELECT j.id,c.camera_id,c.slug,r.id,r.file_size,r.mtime_ns,
        i.device,i.inode,i.ctime_ns,r.utc_first,r.utc_second,r.duration,
        j.`start`,j.`end`,f.segment_id,j.incident_id,j.event_id,j.status,j.protocol
      FROM recordings r JOIN backup_cameras c ON c.slug=r.camera
      JOIN backup_jobs j ON j.id=c.job_id
      LEFT JOIN recording_identity i ON i.relative_path=r.relative_path
      LEFT JOIN backup_files f ON f.job_id=j.id AND f.relative_path=r.relative_path
      WHERE r.relative_path=? AND j.status IN ('queued','running','retrying','waiting','failed','incomplete')""",(relative,)).fetchall()
    for jid,cid,slug,rid,size,mtime,dev,ino,ctime,first,second,duration,start,end,uploaded,incident,event,state,protocol in rows:
        if not overlaps(first,second,duration,start,end):continue
        sid=segment_key((cid,relative,None,None,size,mtime,recorded_identity(dev,ino,ctime),rid,slug,None,None))
        if uploaded==sid:continue
        if db.execute('SELECT 1 FROM system_settings WHERE `key`=?',(hold_key(jid,sid),)).fetchone():continue
        yield dict(kind='backup',job_id=jid,segment_id=sid,incident=incident,event=event,
                   status=state,protocol=protocol,start=start,end=end)


def protected(db,relative, *, now=None):
    return next(holds(db,relative),None) is not None


def gaps_for(start,end,intervals):
    cursor=start;gaps=[]
    for a,b in sorted(intervals):
        a=max(start,a);b=min(end,b)
        if b<=a or b<=cursor:continue
        if a>cursor:gaps.append({'start':cursor.isoformat(),'end':a.isoformat()})
        cursor=max(cursor,b)
    if cursor<end:gaps.append({'start':cursor.isoformat(),'end':end.isoformat()})
    return gaps


def duration_us(delta):
    """Exact integer microseconds; never round a gap before classification."""
    return (delta.days*86400+delta.seconds)*1_000_000+delta.microseconds


def coverage_for(start,end,intervals):
    """Return all gaps and temporal coverage for one requested camera.

    Tolerance is exclusively a final classification policy. It must not be
    used to alter candidate selection, wait for publication or raw gaps.
    Inputs are UTC instants (as normalized by parse_instant).
    """
    requested=duration_us(end-start)
    if requested<=0:raise ValueError('invalid coverage range')
    gaps=gaps_for(start,end,intervals)
    bounds=[(export_service.parse_instant(g['start']),export_service.parse_instant(g['end'])) for g in gaps]
    lengths=[duration_us(b-a) for a,b in bounds]
    total=sum(lengths);largest=max(lengths,default=0)
    leading=lengths[0] if bounds and bounds[0][0]==start else 0
    trailing=lengths[-1] if bounds and bounds[-1][1]==end else 0
    covered=requested-total
    within=(covered>0 and not leading and not trailing
            and largest<=BACKUP_GAP_TOLERANCE_SECONDS*1_000_000
            and total*100<=requested*BACKUP_TOTAL_GAP_TOLERANCE_PERCENT)
    return gaps,{
        'requested_seconds':requested/1_000_000,
        'covered_seconds':covered/1_000_000,
        'coverage_percent':covered*100/requested,
        'gap_count':len(gaps),
        'total_gap_seconds':total/1_000_000,
        'max_gap_seconds':largest/1_000_000,
        'gap_tolerance_seconds':BACKUP_GAP_TOLERANCE_SECONDS,
        'total_gap_tolerance_percent':BACKUP_TOTAL_GAP_TOLERANCE_PERCENT,
        'total_gap_tolerance_seconds':requested*BACKUP_TOTAL_GAP_TOLERANCE_PERCENT/100_000_000,
        'leading_gap_seconds':leading/1_000_000,
        'trailing_gap_seconds':trailing/1_000_000,
        'within_tolerance':within,
        'complete':within,
    }


def unresolved_transfers(db,jid):
    # Retry rows survive restarts and may outlive local discovery. An already
    # attached, successfully published file resolves its retry row (including
    # deduplication/recovery by another job). Preserve the existing per-job
    # relative_path identity used by both backup_attempts and backup_files.
    return [row[0] for row in db.execute("""SELECT a.relative_path FROM backup_attempts a
        WHERE a.job_id=? AND NOT EXISTS(SELECT 1 FROM backup_files f
        WHERE f.job_id=a.job_id AND f.relative_path=a.relative_path)
        ORDER BY a.relative_path""",(jid,))]


def _candidate(row,start,end,as_of):
    cid,slug,path,first,second,duration,size,mtime,device,inode,ctime_ns,rid=row
    try:
        if second:return None
        instant=export_service.parse_instant(first)
        seconds=archive_time.coverage_duration(path,first,second,duration,mtime,as_of)
        if seconds<=0:return None
        a=max(instant,start);b=min(instant+timedelta(seconds=seconds),end)
        if b<=a:return None
        identity=recorded_identity(device,inode,ctime_ns)
        backup_transport.components(path)
        return (cid,path,a.isoformat(),b.isoformat(),size,mtime,identity,rid,slug,instant.isoformat(),(instant+timedelta(seconds=seconds)).isoformat())
    except (TypeError,ValueError,OverflowError):return None


def discover(db,jid,start,end, *, queued=False, now=None, limit=64):
    """Full historical reconciliation or bounded concrete-path queue lookup.

    Never use a queue row as evidence of file identity or coverage. Both
    paths use current recordings and the same UTC/duration validation.
    """
    files=[];seen=set();as_of=archive_time.now()
    def collect(rows):
        for row in rows:
            item=_candidate(row,start,end,as_of)
            if item is not None and item[1] not in seen:
                files.append(item);seen.add(item[1])
    if queued:
        for paths in backup_queue.ready_paths(db,jid,now):
            rows=db.execute('''SELECT c.camera_id,c.slug,r.relative_path,r.utc_first,r.utc_second,r.duration,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns,r.id
              FROM recordings r JOIN backup_cameras c ON c.job_id=? AND c.slug=r.camera
              JOIN cameras current_camera ON current_camera.id=c.camera_id AND current_camera.slug=c.slug
              LEFT JOIN recording_identity i ON i.relative_path=r.relative_path
              WHERE r.relative_path IN ('''+','.join('?' for _ in paths)+')',(jid,*paths))
            collect(rows)
            if len(files)>=limit:break
    else:
        lower=(start-timedelta(days=1,seconds=1)).isoformat();upper=(end+timedelta(seconds=1)).isoformat()
        for cid,slug in db.execute('SELECT camera_id,slug FROM backup_cameras WHERE job_id=? ORDER BY camera_id',(jid,)):
            if db.execute('SELECT slug FROM cameras WHERE id=?',(cid,)).fetchone()!=(slug,):continue
            rows=db.execute('''SELECT ?,?,r.relative_path,r.utc_first,r.utc_second,r.duration,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns,r.id
                FROM recordings r LEFT JOIN recording_identity i ON i.relative_path=r.relative_path
                WHERE r.camera=? AND r.utc_first>=? AND r.utc_first<=? AND r.utc_second IS NULL
                AND NOT EXISTS(SELECT 1 FROM backup_files f WHERE f.job_id=? AND f.relative_path=r.relative_path)''',(cid,slug,slug,lower,upper,jid))
            collect(rows)
    ordered=sorted(files,key=lambda r:(r[2],r[0]),reverse=True)
    return ordered[:limit] if queued else ordered


class Reader:
    def __init__(self,stream,check,progress=None):self.stream=stream;self.check=check;self.progress=progress;self.digest=hashlib.sha256();self.size=0
    def read(self,n=-1):
        self.check();data=self.stream.read(n);self.digest.update(data);self.size+=len(data)
        if self.progress:self.progress(self.size)
        return data


def remote_path(d,jid,eid,relative):
    return d['directory'].rstrip('/')+'/'+eid+'-'+jid+'/'+relative


def destination_key(d):
    # Account/root and verified endpoint identify the namespace, not a password.
    fields={k:v for k,v in d.items() if k!='password'}
    fields['host']=fields['host'].lower()
    return hashlib.sha256(dumps(fields).encode()).hexdigest()


def segment_key(item):
    cid,path,_,_,size,mtime,identity,rid,slug,_,_=item
    # Recording IDs are never reassigned by the production index. Include
    # path/version so a replacement at the same path is not a cache hit.
    return hashlib.sha256(dumps([cid,slug,rid,path,size,mtime,identity]).encode()).hexdigest()


def job_scope(db,jid):
    return db.execute('SELECT incident_id,destination_key FROM backup_jobs WHERE id=?',(jid,)).fetchone()


def shared_path(d,incident,scope,sid,path):
    return d['directory'].rstrip('/')+'/'+incident+'/segments/'+scope+'/'+sid+'/'+path


def layout(db,incident):
    row=db.execute('SELECT layout_version FROM backup_incidents WHERE incident_id=?',(incident,)).fetchone()
    return row[0] if row else 1


def camera_directory(cid,name):
    name=unicodedata.normalize('NFKD',name.translate(str.maketrans('łŁ','lL'))).encode('ascii','ignore').decode()
    name=re.sub(r'[^A-Za-z0-9]+','_',name).strip('_') or 'Kamera'
    prefix=f'{cid:02d}_'
    return prefix+name[:180-len(prefix)].rstrip('_')


def flat_path(db,d,incident,cid,filename):
    folder=db.execute('SELECT directory_name FROM backup_incident_cameras WHERE incident_id=? AND camera_id=?',(incident,cid)).fetchone()[0]
    path=d['directory'].rstrip('/')+'/'+incident+'/'+folder+'/'+filename
    backup_transport.components(path)
    return path


def path_lock(incident,cid,filename):
    # Lock only a collision family, including names already ending with a
    # generated suffix. Distinct timestamps can still use all four workers.
    # Do not infer remote filesystem identity from DNS, account or protocol.
    stem=Path(filename).stem.casefold()
    while True:
        shorter=re.sub(r'_(?:[0-9a-f]{8}|[0-9a-f]{16}|[0-9a-f]{32}|[0-9a-f]{64})$', '', stem)
        if shorter==stem:break
        stem=shorter
    with _PATH_LOCKS_GUARD:
        key=(incident,cid,stem,Path(filename).suffix.casefold())
        lock=_PATH_LOCKS.get(key)
        if lock is None:lock=threading.Lock();_PATH_LOCKS[key]=lock
        return lock


def choose_path(db,d,key,owner,item,client,reader,check):
    incident,scope,sid=key;cid,path,_,_,size,*_=item
    remote,finalized=db.execute('SELECT remote_path,path_finalized FROM backup_segments WHERE incident_id=? AND destination_key=? AND segment_id=?',key).fetchone()
    if finalized:return remote
    base=Path(path).name;stem=Path(base).stem;ext=Path(base).suffix
    if ext.lower()!='.mp4':raise ValueError('not an MP4')
    # A completed alias may already have a collision suffix; try it only
    # when the actual remote bytes match. Do not use a suffix on a new server
    # simply because another server needed one.
    aliases=db.execute("SELECT DISTINCT remote_path,coalesce(sha256,expected_sha256) FROM backup_segments WHERE incident_id=? AND segment_id=? AND destination_key<>? AND path_finalized=1 AND coalesce(sha256,expected_sha256) IS NOT NULL ORDER BY remote_path",(incident,sid,scope)).fetchall()
    known_sha=None
    def matches(candidate,expected=None):
        nonlocal known_sha
        existing=client.inspect(candidate,check)
        if existing is None:return None
        if existing!=size:return False
        if known_sha is None:
            digest=hashlib.sha256()
            while True:
                check();chunk=reader.stream.read(256*1024)
                if not chunk:break
                digest.update(chunk)
            reader.stream.seek(0);known_sha=digest.hexdigest()
        if expected is not None and not hmac.compare_digest(expected,known_sha):return False
        return hmac.compare_digest(client.inspect(candidate,check,digest=True),known_sha)
    def occupied(candidate):
        return db.execute('SELECT 1 FROM backup_segments WHERE incident_id=? AND destination_key=? AND remote_path=? AND segment_id<>? AND path_finalized=1 LIMIT 1',(incident,scope,candidate,sid)).fetchone() is not None
    candidates=[base]+[stem+'_'+sid[:n]+ext for n in (8,16,32,64) if len(stem)+n+1+len(ext)<=180]
    chosen=None
    char_length="CHAR_LENGTH"
    for other,sha in aliases:
        candidate=flat_path(db,d,incident,cid,Path(other).name)
        if not occupied(candidate) and matches(candidate,sha) is True:chosen=candidate;break
    if chosen is None:
        for name in candidates:
            candidate=flat_path(db,d,incident,cid,name)
            if occupied(candidate):continue
            match=matches(candidate)
            if match is False:continue
            # A different segment already known at this physical filename is
            # a collision even when both originals happen to have equal bytes.
            if match is True and db.execute(f"""SELECT 1 FROM backup_segments WHERE incident_id=? AND camera_id=? AND destination_key<>? AND segment_id<>? AND state='completed' AND sha256=? AND substr(remote_path,-{char_length}(?))=? LIMIT 1""",(incident,cid,scope,sid,known_sha,'/'+name,'/'+name)).fetchone():continue
            if match is None:
                # A pending final reservation in another target may be an
                # alias. If a partial exists, do not overwrite its staging
                # bytes; if absent, defer a potentially conflicting active
                # reservation until its owner resolves it.
                pending=db.execute(f"""SELECT 1 FROM backup_segments s WHERE s.incident_id=? AND s.camera_id=? AND s.destination_key<>? AND s.segment_id<>? AND s.path_finalized=1 AND s.state<>'completed' AND substr(s.remote_path,-{char_length}(?))=? AND EXISTS(SELECT 1 FROM backup_jobs j WHERE j.incident_id=s.incident_id AND j.destination_key=s.destination_key AND j.status IN ('queued','running','retrying','waiting') AND j.expires>?) LIMIT 1""",(incident,cid,scope,sid,'/'+name,'/'+name,int(time.time()))).fetchone()
                if pending:
                    if client.inspect(candidate+'.part',check) is not None:continue
                    raise SegmentBusy()
            chosen=candidate;break
    if chosen is None:raise backup_transport.TransferError('no safe remote path')
    with db:
        sql.begin_write(db,'backup')
        if occupied(chosen):raise SegmentBusy()
        if db.execute("UPDATE backup_segments SET remote_path=?,path_finalized=1 WHERE incident_id=? AND destination_key=? AND segment_id=? AND owner=? AND path_finalized=0",(chosen,*key,owner)).rowcount!=1:raise Interrupted()
    return chosen


def manifest_path(d,jid,eid,incident,scope):
    if scope is None:return remote_path(d,jid,eid,'manifest.json')
    return d['directory'].rstrip('/')+'/'+incident+'/events/'+eid+'-'+jid+'/manifest.json'


def link_segment(db,jid,segment,reused):
    # Called inside a write transaction. Store the *event's* clipped coverage,
    # not another event's range. The remote object remains the whole MP4.
    sid,cid,slug,path,first,last,size,sha,remote=segment
    row=db.execute("SELECT j.`start`,j.`end` FROM backup_jobs j JOIN backup_cameras c ON c.job_id=j.id WHERE j.id=? AND c.camera_id=? AND c.slug=? AND j.status IN ('queued','running','retrying','waiting')",(jid,cid,slug)).fetchone()
    if not row:return
    start,end=map(export_service.parse_instant,row)
    a=max(start,export_service.parse_instant(first));b=min(end,export_service.parse_instant(last))
    if b<=a:return
    sql.insert_once(db,'backup_files',('job_id','camera_id','relative_path','start','end','size','sha256','remote_path','segment_id','reused'),('job_id','relative_path'),(jid,cid,path,a.isoformat(),b.isoformat(),size,sha,remote,sid,int(reused)))


def identity_match(db):
    fields=('device','inode','ctime_ns')
    expression=lambda n: f"JSON_UNQUOTE(JSON_EXTRACT(s.identity,'$[{n}]'))"
    return '(s.identity IS NULL OR ('+' AND '.join(f'i.{field}={expression(n)}' for n,field in enumerate(fields))+'))'


def attach_completed(db,jid,start,end):
    # Durable remote objects can satisfy later events even after local rotation.
    incident,scope=job_scope(db,jid)
    if scope is None:return
    last_start=last_id=""
    while True:
        with db:
            sql.begin_write(db,'backup')
            active=db.execute("SELECT status FROM backup_jobs WHERE id=?",(jid,)).fetchone()
            if not active or active[0] not in ACTIVE:return
            rows=db.execute(f"""SELECT s.segment_id,s.camera_id,s.slug,s.relative_path,s.`start`,s.`end`,s.size,s.sha256,s.remote_path
              FROM backup_segments s JOIN backup_cameras c ON c.job_id=? AND c.camera_id=s.camera_id AND c.slug=s.slug
              LEFT JOIN recordings r ON r.relative_path=s.relative_path
              LEFT JOIN recording_identity i ON i.relative_path=r.relative_path
              WHERE s.incident_id=? AND s.destination_key=? AND s.state='completed'
              AND s.`start`<? AND s.`end`>? AND (s.`start`>? OR (s.`start`=? AND s.segment_id>?))
              AND NOT EXISTS(SELECT 1 FROM backup_files f WHERE f.job_id=c.job_id AND f.relative_path=s.relative_path)
              AND (r.id IS NULL OR (r.id=s.recording_id AND r.camera=s.slug AND r.file_size=s.size AND r.mtime_ns=s.mtime_ns
                 AND {identity_match(db)}))
              ORDER BY s.`start`,s.segment_id LIMIT 64""",(jid,incident,scope,end.isoformat(),start.isoformat(),last_start,last_start,last_id)).fetchall()
            for row in rows:link_segment(db,jid,row,True)
        if len(rows)<64:return
        last_start,last_id=rows[-1][4],rows[-1][0]


def recover_remote_segments(config,db,jid,d,start,end,connect):
    """Recover confirmed aliases or an interrupted publication after local rotation.

    Never infer a common remote filesystem from configuration. A different
    target can reuse a registered segment only after verifying its bytes there.
    Normal local transfers and same-target completed reuse remain unchanged.
    """
    incident,scope=job_scope(db,jid)
    if scope is None or layout(db,incident)!=2:return set()
    recovered=set()
    rows=db.execute(f"""SELECT s.segment_id,s.camera_id,s.slug,s.relative_path,s.`start`,s.`end`,s.size,
       coalesce(s.sha256,s.expected_sha256),s.remote_path,s.destination_key,s.recording_id,s.mtime_ns,s.identity
       FROM backup_segments s JOIN backup_cameras c ON c.job_id=? AND c.camera_id=s.camera_id AND c.slug=s.slug
       LEFT JOIN recordings r ON r.relative_path=s.relative_path
       LEFT JOIN recording_identity i ON i.relative_path=r.relative_path
       WHERE s.incident_id=? AND s.`start`<? AND s.`end`>?
       AND ((s.destination_key<>? AND s.path_finalized=1 AND coalesce(s.sha256,s.expected_sha256) IS NOT NULL) OR (s.destination_key=? AND s.state='pending' AND s.path_finalized=1 AND s.expected_sha256 IS NOT NULL))
       AND NOT EXISTS(SELECT 1 FROM backup_files f WHERE f.job_id=c.job_id AND f.relative_path=s.relative_path)
       AND (r.id IS NULL OR (r.id=s.recording_id AND r.camera=s.slug AND r.file_size=s.size AND r.mtime_ns=s.mtime_ns
           AND {identity_match(db)}))
       ORDER BY s.destination_key<>?,s.`start`,s.segment_id""",(jid,incident,end.isoformat(),start.isoformat(),scope,scope,scope)).fetchall()
    def check():
        active=db.execute('SELECT status,expires FROM backup_jobs WHERE id=?',(jid,)).fetchone()
        if _STOP.is_set() or not workers.writes_permitted() or not active or active[0] not in ACTIVE or active[1]<=time.time():raise Interrupted()

    for sid,cid,slug,path,first,last,size,sha,old_remote,old_scope,rid,mtime,identity in rows:
        backup_transport.components(path)
        # If the source is still available, the ordinary upload path handles
        # verification, collision allocation and progress under the source lock.
        if (config.archive/path).is_file() and db.execute('SELECT 1 FROM recordings WHERE relative_path=?',(path,)).fetchone():continue
        key=(incident,scope,sid)
        with path_lock(incident,cid,Path(path).name):
            if db.execute('SELECT 1 FROM backup_files WHERE job_id=? AND relative_path=?',(jid,path)).fetchone():continue
            current=db.execute('SELECT state,remote_path,path_finalized,expected_sha256 FROM backup_segments WHERE incident_id=? AND destination_key=? AND segment_id=?',key).fetchone()
            if current and (current[0]!='pending' or (current[3] is not None and current[3]!=sha)):continue
            remote=current[1] if current and current[2] else flat_path(db,d,incident,cid,Path(old_remote).name)
            if db.execute('SELECT 1 FROM backup_segments WHERE incident_id=? AND destination_key=? AND remote_path=? AND segment_id<>? AND path_finalized=1', (incident,scope,remote,sid)).fetchone():continue
            check()
            with connect(d) as client:
                if client.inspect(remote,check)!=size or not hmac.compare_digest(client.inspect(remote,check,digest=True),sha):continue
            check()
            with db:
                sql.begin_write(db,'backup')
                sql.insert_once(db,'backup_segments',('incident_id','destination_key','segment_id','camera_id','slug','recording_id','relative_path','start','end','size','mtime_ns','identity','remote_path','state','sha256','expected_sha256','path_finalized'),('incident_id','destination_key','segment_id'),(*key,cid,slug,rid,path,first,last,size,mtime,identity,remote,'completed',sha,sha,1))
                db.execute("UPDATE backup_segments SET remote_path=?,path_finalized=1,state='completed',sha256=?,expected_sha256=? WHERE incident_id=? AND destination_key=? AND segment_id=? AND state='pending' AND (path_finalized=0 OR remote_path=?)",(remote,sha,sha,*key,remote))
                stored=db.execute("SELECT 1 FROM backup_segments WHERE incident_id=? AND destination_key=? AND segment_id=? AND state='completed' AND remote_path=? AND sha256=?",(*key,remote,sha)).fetchone()
                if stored:
                    link_segment(db,jid,(sid,cid,slug,path,first,last,size,sha,remote),old_scope!=scope)
                    recovered.add(path)
    return recovered


def reserve(db,jid,d,item):
    """One atomic claim across all jobs and worker threads. No lease stealing.

    The singleton worker lock permits orphan recovery only after process exit.
    """
    incident,scope=job_scope(db,jid)
    if scope is None:return None,None,False
    cid,path,_,_,size,mtime,identity,rid,slug,first,last=item
    sid=segment_key(item);owner=secrets.token_hex(16)
    key=(incident,scope,sid)
    with db:
        sql.begin_write(db,'backup')
        active=db.execute('SELECT status,expires FROM backup_jobs WHERE id=?',(jid,)).fetchone()
        if not active or active[0] not in ACTIVE or active[1]<=time.time():raise Interrupted()
        flat=layout(db,incident)==2
        remote=flat_path(db,d,incident,cid,Path(path).name) if flat else shared_path(d,incident,scope,sid,path)
        sql.insert_once(db,'backup_segments',('incident_id','destination_key','segment_id','camera_id','slug','recording_id','relative_path','start','end','size','mtime_ns','identity','remote_path','state','path_finalized'),('incident_id','destination_key','segment_id'),(*key,cid,slug,rid,path,first,last,size,mtime,dumps(identity) if identity else None,remote,'pending',int(not flat)))
        state,attempts,sha,remote,first,last=db.execute('SELECT state,attempts,sha256,remote_path,`start`,`end` FROM backup_segments WHERE incident_id=? AND destination_key=? AND segment_id=?',key).fetchone()
        if state=='completed':
            link_segment(db,jid,(sid,cid,slug,path,first,last,size,sha,remote),True)
            return key,None,False
        if state=='uploading':raise SegmentBusy()
        db.execute("UPDATE backup_segments SET state='uploading',owner=?,attempts=attempts+1 WHERE incident_id=? AND destination_key=? AND segment_id=? AND state='pending'",(owner,*key))
    return key,owner,bool(attempts)


def interested(db,key,item):
    cid,path,_,_,_,_,_,_,slug,first,last=item
    return db.execute("""SELECT 1 FROM backup_jobs j JOIN backup_cameras c ON c.job_id=j.id
      WHERE j.incident_id=? AND j.destination_key=? AND j.status IN ('queued','running','retrying','waiting')
      AND j.expires>? AND c.camera_id=? AND c.slug=? AND j.`start`<? AND j.`end`>?
      AND NOT EXISTS(SELECT 1 FROM backup_files f WHERE f.job_id=j.id AND f.relative_path=?) LIMIT 1""",
      (key[0],key[1],int(time.time()),cid,slug,last,first,path)).fetchone() is not None


def release_claim(db,key,owner):
    if key is not None and owner is not None:
        # Atomic owner-checked row transition; no global backup lock is
        # needed. Never acquire a domain lock after locking this row.
        with db:
            db.execute("UPDATE backup_segments SET state='pending',owner=NULL WHERE incident_id=? AND destination_key=? AND segment_id=? AND owner=? AND state='uploading'",(*key,owner))


def recover_claims(db):
    # Only call while holding the exclusive backup-worker process lock.
    with db:
        sql.begin_write(db,'backup')
        db.execute('DELETE FROM backup_progress')
        db.execute("UPDATE backup_segments SET state='pending',owner=NULL WHERE state='uploading'")


def upload_file(config,jid,eid,d,item, *, connect=backup_transport.connect,guard_factory=workers.storage_guard,open_connection=None):
    cid,path,start,end,size,mtime,identity,rid,slug,first,last=item
    with contextlib.closing((open_connection or database.open_db)(database.target(config))) as db:
        key,owner,recovery=reserve(db,jid,d,item)
        if key is not None and owner is None:return
        try:
            guard=guard_factory(db,config.archive);last_check=[0.0]
            def check(force=False):
                if not force and time.monotonic()-last_check[0]<0.5:return
                last_check[0]=time.monotonic()
                row=db.execute('SELECT status,expires FROM backup_jobs WHERE id=?',(jid,)).fetchone()
                active=interested(db,key,item) if key is not None else bool(row and row[0] in ACTIVE and row[1]>time.time())
                if _STOP.is_set() or not workers.writes_permitted() or not active:raise Interrupted()
                if not guard():raise StoragePressure()

            check(True)
            with shared_archive_lock(config.archive_lock):
                fd,info=open_confined(config.archive,path,expected_size=size,expected_mtime_ns=mtime,expected_identity=identity)
                try:acquire_shared(fd)
                except BaseException:os.close(fd);raise
            with os.fdopen(fd,'rb') as stream:
                rate=[time.monotonic(),0]
                def progress(count,force=False):
                    now=time.monotonic();elapsed=now-rate[0]
                    if not force and elapsed<1:return
                    with db:sql.upsert(db,'backup_progress',('job_id','relative_path','bytes_read','total','read_bps','updated'),('job_id','relative_path'),('bytes_read','read_bps','updated'),(jid,path,count,size,int((count-rate[1])/max(.001,elapsed)),int(time.time())))
                    rate[:]=[now,count]
                try:
                    progress(0,True);reader=Reader(stream,check,progress)
                    reader.recover_existing=recovery
                    prior_sha=db.execute('SELECT expected_sha256 FROM backup_segments WHERE incident_id=? AND destination_key=? AND segment_id=?',key).fetchone()[0] if key is not None else None
                    published=[False]
                    def before_publish():
                        if published[0]:return
                        if reader.size!=size or os.fstat(stream.fileno()).st_mtime_ns!=info.st_mtime_ns or os.fstat(stream.fileno()).st_ctime_ns!=info.st_ctime_ns:raise backup_transport.TransferError('source changed')
                        if prior_sha is not None and not hmac.compare_digest(prior_sha,reader.digest.hexdigest()):raise backup_transport.TransferError('source digest changed')
                        if key is not None:
                            with db:
                                if db.execute('UPDATE backup_segments SET expected_sha256=? WHERE incident_id=? AND destination_key=? AND segment_id=? AND owner=?',(reader.digest.hexdigest(),*key,owner)).rowcount!=1:raise Interrupted()
                        published[0]=True
                    reader.before_publish=before_publish
                    flat=key is not None and layout(db,key[0])==2
                    # Hold the same collision-family lock from probe through rename
                    # and the completed the database commit, even for target aliases.
                    lock=path_lock(key[0],cid,Path(path).name) if flat else contextlib.nullcontext()
                    with lock:
                        check(True)
                        with connect(d) as client:
                            remote=choose_path(db,d,key,owner,item,client,reader,lambda:check(True)) if flat else db.execute('SELECT remote_path FROM backup_segments WHERE incident_id=? AND destination_key=? AND segment_id=?',key).fetchone()[0] if key is not None else remote_path(d,jid,eid,path)
                            client.upload(remote,reader,size,lambda:check(True))
                        before_publish()
                        if reader.size!=size or os.fstat(stream.fileno()).st_mtime_ns!=info.st_mtime_ns or os.fstat(stream.fileno()).st_ctime_ns!=info.st_ctime_ns:raise backup_transport.TransferError('source changed')
                        sha=reader.digest.hexdigest()
                        with db:
                            sql.begin_write(db,'backup')
                            if key is not None:
                                changed=db.execute("UPDATE backup_segments SET state='completed',owner=NULL,sha256=? WHERE incident_id=? AND destination_key=? AND segment_id=? AND state='uploading' AND owner=?",(sha,*key,owner)).rowcount
                                if changed!=1:raise Interrupted()
                                link_segment(db,jid,(key[2],cid,slug,path,first,last,size,sha,remote),bool(flat and not prior_sha and getattr(reader,'reused_remote',False)))
                            else:
                                if db.execute('SELECT status FROM backup_jobs WHERE id=?',(jid,)).fetchone()[0] not in ACTIVE:raise Interrupted()
                                sql.insert_once(db,'backup_files',('job_id','camera_id','relative_path','start','end','size','sha256','remote_path','segment_id'),('job_id','relative_path'),(jid,cid,path,start,end,size,sha,remote,segment_key(item)))
                finally:
                    with db:db.execute('DELETE FROM backup_progress WHERE job_id=? AND relative_path=?',(jid,path))
        finally:release_claim(db,key,owner)


def manifest(db,jid):
    job=status(db,jid);start,end=map(export_service.parse_instant,(job['start'],job['end']))
    files=[dict(zip(('camera_id','path','start','end','bytes','sha256','remote_path','segment_id','reused'),row)) for row in db.execute('SELECT camera_id,relative_path,`start`,`end`,size,sha256,remote_path,segment_id,reused FROM backup_files WHERE job_id=? ORDER BY `start`,camera_id',(jid,))]
    for f in files:f['reused']=bool(f['reused'])
    gaps=[];coverage=[];unresolved=unresolved_transfers(db,jid)
    slugs=dict(db.execute('SELECT camera_id,slug FROM backup_cameras WHERE job_id=?',(jid,)))
    for cid in job['cameras']:
        intervals=[(export_service.parse_instant(f['start']),export_service.parse_instant(f['end'])) for f in files if f['camera_id']==cid]
        camera_gaps,stats=coverage_for(start,end,intervals)
        gaps.extend({'camera_id':cid,**g} for g in camera_gaps)
        pending=sum(path.split('/',1)[0]==slugs[cid] for path in unresolved)
        stats['unresolved_transfer_count']=pending
        stats['complete']=stats['within_tolerance'] and pending==0
        coverage.append({'camera_id':cid,**stats})
    return {'job_id':jid,'event_id':job['event_id'],'incident_id':job['incident_id'],'start':job['start'],'end':job['end'],'cameras':job['cameras'],'files':files,'gaps':gaps,'coverage':coverage,'unresolved_transfers':unresolved,'integrity':'local_sha256_and_remote_size'}


def set_state(db,jid,state, *, error=None,next_attempt=None,report=None,now=None):
    now=int(time.time()) if now is None else now
    with db:
        # Serialize reading HA settings and inserting the notification with
        # changes to the integration. No network I/O under either domain lock.
        sql.begin_write(db,'authorization');sql.lock_existing(db,'backup')
        row=db.execute('SELECT status FROM backup_jobs WHERE id=?',(jid,)).fetchone()
        if not row or row[0] in TERMINAL:return
        terminal=state in TERMINAL
        db.execute('''UPDATE backup_jobs SET status=?,updated=?,error=?,next_attempt=?,
                   attempts=attempts+?,credentials=CASE WHEN ? THEN NULL ELSE credentials END,
                   manifest_json=COALESCE(?,manifest_json) WHERE id=?''',
                   (state,now,error,next_attempt if next_attempt is not None else now,int(state=='retrying'),terminal,dumps(report) if report is not None else None,jid))
        notices={'running':'backup_started','retrying':'backup_retrying','completed':'backup_completed','failed':'backup_failed','incomplete':'backup_incomplete'}
        if state in notices and (state!='running' or row[0]=='queued') and (state!='retrying' or row[0]!='retrying'):
            notification(db,jid,notices[state],now)
            if state=='retrying' and error=='destination unavailable':notification(db,jid,'backup_destination_unavailable',now)


def process(config,db,jid, *, connect=backup_transport.connect,send_file=upload_file,now=None,transfer_limit=MAX_TRANSFERS):
    if type(transfer_limit) is not int or not 1<=transfer_limit<=MAX_TRANSFERS:raise ValueError('invalid transfer limit')
    now=int(time.time()) if now is None else now
    row=db.execute('SELECT event_id,`start`,`end`,expires,credentials,attempts,status FROM backup_jobs WHERE id=?',(jid,)).fetchone()
    if not row or row[6] not in ACTIVE:return
    eid,start,end,expires,encrypted,attempts,_=row
    start,end=map(export_service.parse_instant,(start,end))
    if now>=expires:
        report=manifest(db,jid);set_state(db,jid,'failed',error='retry deadline exceeded',report=report,now=now);return
    try:
        cipher,_=key_file(config.database);d=destination(json.loads(cipher.decrypt(encrypted)))
    except Exception:
        set_state(db,jid,'failed',error='credentials unavailable',now=now);return
    if row[6]=='queued':set_state(db,jid,'running',now=now)
    try:
        # Queue is a durable acceleration hint. A periodic and final full
        # discovery retains support for old recordings and late publications.
        ready=[] if backup_queue.due(db,jid,now) else discover(db,jid,start,end,queued=True,now=now,limit=transfer_limit)
        if not ready:
            attach_completed(db,jid,start,end)
            candidates=discover(db,jid,start,end)
            backup_queue.refresh(db,jid,candidates,now)
        else:candidates=ready
        retry_rows={p:(t,n) for p,t,n in db.execute('SELECT relative_path,next_attempt,attempts FROM backup_attempts WHERE job_id=?',(jid,))}
        delayed={p:t for p,(t,_) in retry_rows.items()}
        ready=[item for item in candidates if delayed.get(item[1],0)<=now]
        errors=[];deferred=[]
        if ready:
            with ThreadPoolExecutor(max_workers=transfer_limit) as pool:
                tasks=[(item,pool.submit(send_file,config,jid,eid,d,item,connect=connect)) for item in ready[:transfer_limit]]
                for item,task in tasks:
                    try:
                        task.result()
                        with db:db.execute('DELETE FROM backup_attempts WHERE job_id=? AND relative_path=?',(jid,item[1]))
                        if len(item)>=3:backup_queue.acknowledge(db,jid,item[1],item[2])
                    except (SegmentBusy,StoragePressure,RetentionBusy):
                        # Capacity/lock deferral is not a failed transfer. Preserve
                        # any prior failure count and delay retry.
                        previous=retry_rows.get(item[1],(0,0))[1]
                        deferred.append(int(time.time())+2)
                        with db:sql.upsert(db,'backup_attempts',('job_id','relative_path','next_attempt','attempts'),('job_id','relative_path'),('next_attempt','attempts'),(jid,item[1],deferred[-1],previous))
                    except Exception as exc:
                        if database.is_transient(exc):raise
                        errors.append(type(exc).__name__)
                        with db:
                            previous=db.execute('SELECT attempts FROM backup_attempts WHERE job_id=? AND relative_path=?',(jid,item[1])).fetchone()
                            count=(previous[0] if previous else 0)+1
                            sql.upsert(db,'backup_attempts',('job_id','relative_path','next_attempt','attempts'),('job_id','relative_path'),('next_attempt','attempts'),(jid,item[1],int(time.time())+min(300,2**min(count,8)),count))
            if errors:
                if len(errors)==len(tasks) and all(e=='DestinationUnavailable' for e in errors):raise backup_transport.DestinationUnavailable('destination unavailable')
                if len(errors)==len(tasks) and any(e not in ('FileNotFoundError','ValueError','RetentionBusy') for e in errors):
                    raise backup_transport.TransferError('file upload failed')
                set_state(db,jid,'retrying',error='one or more source files unavailable',next_attempt=int(time.time()));return
            if len(deferred)==len(tasks):
                set_state(db,jid,'waiting',next_attempt=min(deferred));return
            set_state(db,jid,'running',next_attempt=int(time.time()));return
        # Prioritize actual source uploads; remote recovery is only needed
        # once no local transfer is ready. It must not delay recent footage.
        recovered=recover_remote_segments(config,db,jid,d,start,end,connect)
        if recovered:candidates=[item for item in candidates if item[1] not in recovered]
        if candidates:
            waiting_only=all(retry_rows[item[1]][1]==0 for item in candidates)
            set_state(db,jid,'waiting' if waiting_only else 'retrying',error=None if waiting_only else 'waiting for source retry',next_attempt=min(delayed[item[1]] for item in candidates));return
        report=manifest(db,jid)
        if report['gaps'] and now<end.timestamp()+max(120,2*recording_settings.segment_seconds(db)+60):
            set_state(db,jid,'waiting',next_attempt=now+2);return
        if now<end.timestamp():set_state(db,jid,'waiting',next_attempt=now+2);return
        if report['unresolved_transfers']:
            # Missing sources must not become successful simply because their
            # uncovered interval happens to fit the tolerance. Keep trying
            # existing discovery/recovery until the original retry deadline.
            set_state(db,jid,'retrying',error='waiting for source retry',next_attempt=now+min(300,2**min(attempts+1,8)),now=now);return
        raw=dumps(report).encode()
        def check():
            current=db.execute('SELECT status,expires FROM backup_jobs WHERE id=?',(jid,)).fetchone()
            if _STOP.is_set() or not workers.writes_permitted() or not current or current[0] not in ACTIVE or current[1]<=time.time():raise Interrupted()
        check()
        incident,scope=job_scope(db,jid)
        with connect(d) as client:client.upload(manifest_path(d,jid,eid,incident,scope),Reader(io.BytesIO(raw),check),len(raw),check)
        check();set_state(db,jid,'completed' if report['coverage'] and all(c['complete'] for c in report['coverage']) else 'incomplete',report=report)
    except (StoragePressure,RetentionBusy,SegmentBusy):
        set_state(db,jid,'waiting',next_attempt=int(time.time())+2)
    except Exception as exc:
        # Do not misclassify a database outage as missing camera/FTP data.
        if database.is_transient(exc):raise
        # Never log or return library exception strings, which may contain secrets.
        error='destination unavailable' if isinstance(exc,backup_transport.DestinationUnavailable) else 'transfer or archive unavailable'
        delay=min(300,2**min(attempts+1,8));set_state(db,jid,'retrying',error=error,next_attempt=int(time.time())+delay)


def ready_incidents(db, now, limit=2):
    """Select at most one ready job per incident (NULL is one legacy group).

    Use a second indexed ready query rather than fetching all jobs of a large
    incident. The singleton scheduler is the only claimant of job waves.
    """
    if limit not in (1,2):raise ValueError('invalid incident limit')
    query="SELECT id,incident_id FROM backup_jobs WHERE status IN ('queued','running','retrying','waiting') AND (next_attempt<=? OR expires<=?)"
    order=' ORDER BY next_attempt,updated,created,id LIMIT 1'
    row=db.execute(query+order,(now,now)).fetchone()
    if not row:return []
    selected=[row[0]]
    if limit>1:
        other=db.execute(query+' AND NOT (incident_id <=> ?)'+order,(now,now,row[1])).fetchone()
        if other:selected.append(other[0])
    return selected


def incident_allocations(jobs, slots):
    """Never exceed the cross-process admission, including manifest sessions."""
    if not 0<=slots<=MAX_TRANSFERS:raise ValueError('invalid incident slots')
    jobs=list(jobs)[:min(2,slots)]
    if not jobs:return []
    base,extra=divmod(slots,len(jobs))
    return [(job,base+(i<extra)) for i,job in enumerate(jobs)]


def process_incidents(config, jobs, slots, connect, *, run=process):
    allocations=incident_allocations(jobs,slots)
    def work(jid,limit):
        if _STOP.is_set() or not workers.writes_permitted():return
        with contextlib.closing(database.open_db(database.target(config))) as connection:
            run(config,connection,jid,transfer_limit=limit,connect=connect)
    # Join the entire wave before recovery of any uncertain transfer claim.
    # Do not let a failure of one incident cancel the other.
    if not allocations:return
    with ThreadPoolExecutor(max_workers=len(allocations),thread_name_prefix='backup-incident') as pool:
        tasks=[pool.submit(work,jid,limit) for jid,limit in allocations]
        errors=[]
        for task in tasks:
            try:task.result()
            except Exception as exc:errors.append(exc)
    if errors:raise next((exc for exc in errors if database.is_transient(exc)),errors[0])


def loop(config, *, once=False):
    import signal
    import cryptography,paramiko  # fail service startup if runtime dependencies are missing
    stop=_STOP;stop.clear()
    for sig in (signal.SIGINT,signal.SIGTERM):signal.signal(sig,lambda *_:stop.set())
    # A singleton independent of the archive lock prevents duplicate workers.
    with exclusive_worker_lock(config.database.parent/'backup-worker.lock'), backup_transport.SessionPool(connect=backup_transport.connect,maximum=MAX_TRANSFERS) as sessions:
        needs_recovery=True;next_cleanup=0.0
        while not stop.is_set():
            try:
                sessions.expire()
                if workers.writes_permitted():
                    with contextlib.closing(database.open_db(database.target(config))) as db:
                        if needs_recovery:
                            recover_claims(db);needs_recovery=False
                        if time.monotonic()>=next_cleanup:
                            backup_queue.clean_terminal(db);next_cleanup=time.monotonic()+30
                        from .auxiliary_budget import current
                        from . import auxiliary_slots
                        budget=current(config,db)
                        ready=ready_incidents(db,int(time.time()),limit=1 if once or budget.backup<2 else 2)
                        if ready:
                            with auxiliary_slots.acquire(config.database.parent,'backup',budget.backup,auxiliary_slots.capacity(budget)) as admitted:
                                if admitted:process_incidents(config,ready,admitted,sessions.connect)
                                elif not once:stop.wait(1)
                        elif not once:stop.wait(1)
                elif not once:stop.wait(1)
            except Exception as exc:
                # Worker pool has already joined before process() exits.
                # Reconcile durable claims after an unknown DB outcome.
                if database.is_transient(exc):needs_recovery=True
                logging.error('Sunhill backup worker error: %s',type(exc).__name__)
                if not once:stop.wait(2)
            if once:return
