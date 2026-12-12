"""Durable hints for published recordings during a database outage.

MP4 is authoritative; hints accelerate recovery beyond the recent scan
window. A crash before creating a hint is covered by the existing full scan.
No hint may authorize deletion of video. The worker verifies physical file
identity again and only acknowledges a successful index commit.
"""
from __future__ import annotations
import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from . import archive, backup_queue, database, retention, workers
from .files import open_confined
from .rotation import CAMERA, VIDEO

MAX_ENTRY = 16384
NAME = re.compile(r'[a-f0-9]{64}\.json\Z')


def relative_path(value):
    if not isinstance(value,str):raise ValueError('invalid pending index path')
    p=Path(value)
    if (not isinstance(value,str) or str(p)!=value or p.is_absolute() or len(p.parts)!=5
        or not CAMERA.fullmatch(p.parts[0]) or not all(re.fullmatch(r'\d{4}' if i==0 else r'\d{2}',v) for i,v in enumerate(p.parts[1:4]))
        or not VIDEO.fullmatch(p.name)):raise ValueError('invalid pending index path')
    return value


def key(relative):return hashlib.sha256(relative.encode()).hexdigest()+'.json'


def sync_directory(root):
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)


def spool(cfg):
    root=cfg.database.parent/'pending-index'
    root.mkdir(mode=0o700,exist_ok=True)
    info=root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.geteuid() or info.st_mode&0o077:raise ValueError('unsafe pending index directory')
    return root


@contextlib.contextmanager
def marker_lock(root):
    fd=os.open(root/'.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX)
        yield
    finally:os.close(fd)


def remember(cfg,path,signature,inspection):
    relative=relative_path(str(path.relative_to(cfg.archive)))
    if len(signature)!=4 or any(type(x) is not int or x<0 for x in signature):raise ValueError('invalid pending signature')
    # Only fields used by index_duration/index_published. Avoid persisting
    # arbitrary codec metadata, remote URLs, or large FFprobe payloads.
    fields=('codec_type','start_time','duration')
    info={'format':{k:inspection['format'][k] for k in ('start_time','duration') if k in inspection['format']},
          'streams':[{k:s[k] for k in fields if k in s} for s in inspection['streams']]}
    raw=json.dumps({'path':relative,'signature':list(signature),'inspection':info},separators=(',',':'),allow_nan=False).encode()
    if len(raw)>MAX_ENTRY:raise ValueError('pending index hint too large')
    root=spool(cfg);target=root/key(relative)
    fd,name=tempfile.mkstemp(prefix='.pending-',dir=root);temp=Path(name)
    try:
        with os.fdopen(fd,'wb') as out:out.write(raw);out.flush();os.fsync(out.fileno())
        with marker_lock(root):
            os.replace(temp,target);sync_directory(root)
    finally:temp.unlink(missing_ok=True)
    return target


def read(entry):
    fd=os.open(entry,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as f:
        info=os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077 or info.st_size>MAX_ENTRY:raise ValueError('unsafe pending index entry')
        data=json.loads(f.read(MAX_ENTRY+1))
    if not isinstance(data,dict) or set(data)!={'path','signature','inspection'}:raise ValueError('invalid pending index entry')
    relative=relative_path(data['path'])
    if entry.name!=key(relative) or len(data['signature'])!=4 or any(type(x) is not int or x<0 for x in data['signature']):raise ValueError('invalid pending index entry')
    return relative,tuple(data['signature']),data['inspection'],(info.st_dev,info.st_ino)


def ack(entry,identity):
    # A subsequent publication of the same relative path may have replaced
    # this marker while it was being processed. Leave that newer hint intact.
    with marker_lock(entry.parent):
        try:info=entry.lstat()
        except FileNotFoundError:return
        if (info.st_dev,info.st_ino)==identity:
            entry.unlink();sync_directory(entry.parent)


def indexed(db,relative,info):
    row=db.execute('''SELECT r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns FROM recordings r
        JOIN recording_identity i ON r.relative_path=i.relative_path WHERE r.relative_path=?''',(relative,)).fetchone()
    return row is not None and tuple(row)==(info.st_size,info.st_mtime_ns,str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns))


def indexed_many(db,files):
    """One read for a page of physical identities; never authorize unlink."""
    if not files:return set()
    if len(files)>64:raise ValueError('index lookup page too large')
    rows=db.execute('SELECT r.relative_path,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns FROM recordings r JOIN recording_identity i ON r.relative_path=i.relative_path WHERE r.relative_path IN ('+','.join('?' for _ in files)+')',list(files))
    matches=set()
    for path,*row in rows:
        info=files[path]
        if tuple(row)==(info.st_size,info.st_mtime_ns,str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns)):matches.add(path)
    return matches


def replay_batch(cfg,db,entries):
    """Replay independent durable hints in one bounded transaction.

    Invalid/missing hints remain for reconciliation. A replaced marker is
    never acknowledged. The caller owns its DB session and retry boundary.
    """
    if not 1<=len(entries)<=64:raise ValueError('invalid hint page')
    import logging
    hints=[]
    for entry in entries:
        try:hints.append((entry,*read(entry)))
        except (OSError,ValueError,TypeError,KeyError) as error:
            logging.debug('Pending index hint not replayed: %s (%s)',entry.name,type(error).__name__)
    if not hints:return 0
    guard=workers.storage_guard(db,cfg.archive)
    ready=[];acknowledgements=[];published=set()
    with retention.wait_index_write_guard(cfg.archive_lock,timeout=0.5):
        if not workers.writes_permitted() or not guard():return 0
        stats={};usable=[]
        for entry,relative,signature,inspection,identity in hints:
            try:
                fd,info=open_confined(cfg.archive,relative);os.close(fd)
            except (OSError,ValueError):continue
            stats[relative]=info;usable.append((entry,relative,signature,inspection,identity,info))
        known=indexed_many(db,stats)
        for entry,relative,signature,inspection,identity,info in usable:
            if relative in known:
                acknowledgements.append((entry,identity));published.add(relative);continue
            if (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)!=signature:continue
            ready.append((cfg.archive/relative,signature,inspection,info.st_ctime_ns))
        committed=archive.index_published_batch(db,cfg.archive,cfg.timezone,ready,mount_check=guard) if ready else set()
        for entry,relative,signature,inspection,identity,info in usable:
            if relative in committed:acknowledgements.append((entry,identity));published.add(relative)
    # The marker inode comparison protects a newer publication even after
    # releasing the archive guard. No filesystem sync inside a SQL lock.
    # A DB outage here keeps the durable markers. Replaying a committed
    # index is idempotent and only then acknowledges the backup hints.
    if published:backup_queue.publish_indexed(db,published)
    for entry,identity in acknowledgements:ack(entry,identity)
    return len(acknowledgements)


def replay(cfg,db,entry):
    relative,signature,inspection,identity=read(entry)
    guard=workers.storage_guard(db,cfg.archive)
    with retention.index_write_guard(cfg.archive_lock):
        if not workers.writes_permitted() or not guard():return False
        try:fd,info=open_confined(cfg.archive,relative)
        except FileNotFoundError:
            # External removal is possible; the hint is retained for diagnosis.
            return False
        try:
            already=indexed(db,relative,info)
            if not already and (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)!=signature:
                # Normal scan must verify the replacement. Do not trust stale
                # probe metadata for a different file under the same name.
                return False
        finally:os.close(fd)
        if not already:archive.index_published(db,cfg.archive,cfg.archive/relative,cfg.timezone,signature,inspection,mount_check=guard)
    backup_queue.publish_indexed(db,[relative])
    ack(entry,identity);return True


def entries(cfg):
    root=spool(cfg)
    # Snapshot names in deterministic order; no in-memory media payloads.
    return sorted((p for p in root.iterdir() if NAME.fullmatch(p.name)),key=lambda p:p.name)
