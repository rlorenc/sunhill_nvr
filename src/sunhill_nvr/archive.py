"""Index finished camera recordings without changing their paths or contents."""
from __future__ import annotations
from .mariadb_runtime import Connection
import math
import hashlib
import logging
import os
import stat
import time
import contextlib
from dataclasses import dataclass
from datetime import timedelta,timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo
from .rotation import iter_recordings,recording_info
from itertools import islice
from concurrent.futures import ThreadPoolExecutor
from .files import open_confined
from .timeline import utc_candidates
from .archive_time import index_duration
from . import sql_dialect as sql

def store_recording(db, rid, values, exists, *, advance_sequence=True):
    """Called under archive write serialization; never overwrite another ID.

    Update by both ID and relative path. Avoid MySQL's ambiguous conflict
    selection when both the primary key and relative path are unique.
    """
    if exists:
        changed=db.execute("UPDATE recordings SET camera=?,local_time=?,utc_first=?,utc_second=?,duration=?,file_size=?,mtime_ns=?,generation=? WHERE id=? AND relative_path=?",(*values[1:],rid,values[0])).rowcount
        if changed!=1:raise RuntimeError('recording identity changed')
    else:
        db.execute("INSERT INTO recordings(id,relative_path,camera,local_time,utc_first,utc_second,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?,?,?)",(rid,*values))
        # the high-water mark is persisted transactionally. Keep the same
        # monotonic invariant in the MariaDB transaction without a trigger.
        if advance_sequence and db.execute('UPDATE archive_recording_sequence SET highwater=GREATEST(highwater,?) WHERE id=1',(rid,)).rowcount!=1:
            raise RuntimeError('recording sequence missing')


# The durable highwater is part of schema revision 1 and its backup/restore
# contract. Reserve only the necessary IDs in a separate short transaction;
# if a later commit fails, unused IDs remain burned, never reassigned.
MAX_RECORDING_ID=9_999_999_999_999


def reserve_publication_ids(db,count):
    if type(count) is not int or not 1<=count<=64 or db.in_transaction:
        raise ValueError('invalid recording ID reservation')
    with db:
        db.begin();db.lock_shared('archive')
        row=db.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1 FOR UPDATE').fetchone()
        if row is None:raise RuntimeError('recording sequence missing')
        maximum=db.execute('SELECT COALESCE(MAX(id),0) FROM recordings').fetchone()[0]
        start=max(row[0],maximum)
        if start<0 or start+count>MAX_RECORDING_ID:raise RuntimeError('recording identity limit reached')
        if db.execute('UPDATE archive_recording_sequence SET highwater=? WHERE id=1',(start+count,)).rowcount!=1:
            raise RuntimeError('recording sequence missing')
    # Do not expose IDs before commit; unknown commit burns a possible range.
    return range(start+1,start+count+1)


def publication_camera_lock(db, cameras):
    """Sorted per-camera InnoDB rows, including deleted/historical cameras.

    Use an internal settings namespace so schema and rollback stay compatible.
    Never take authorization or an exclusive archive lock after these rows.
    """
    keys=sorted({'archive-publish-lock:'+hashlib.sha256(camera.encode()).hexdigest() for camera in cameras})
    if not db.in_transaction:raise RuntimeError('publication transaction required')
    for key in keys:
        # UPDATE of an existing row (even unchanged) acquires its X lock.
        sql.settings_set(db,key,'1')


def insert_recording_rows(db, rows):
    """One parameterized SQL statement per bounded batch, including BIGINT,
    DOUBLE and nullable UTC fields; Connector/C executemany may fall back to
    scalar calls for these types. Never use an ambiguous duplicate upsert.
    """
    if not rows:return
    if not 1<=len(rows)<=64 or any(len(row)!=10 for row in rows):raise ValueError('invalid recording insert batch')
    query='INSERT INTO recordings(id,relative_path,camera,local_time,utc_first,utc_second,duration,file_size,mtime_ns,generation) VALUES '
    query+=','.join('(?,?,?,?,?,?,?,?,?,?)' for _ in rows)
    if db.execute(query,tuple(value for row in rows for value in row)).rowcount!=len(rows):
        raise RuntimeError('incomplete recording insert')


@dataclass(frozen=True)
class ScanReport:
    accepted: int
    failed: int
    removed: int
    scanned: int = 0
    unchanged: int = 0
    skipped: int = 0
    interrupted: bool = False
    empty_removed: int = 0
    empty_deferred: int = 0

class RecentHistory(RuntimeError):
    """Retry the day after a restored historical recording settles."""


def refresh(db: Connection, root: Path, timezone_name: str, *,
            inspect_duration: Callable[[Path], float | dict], is_open: Callable[[Path], bool],
            mount_check: Callable[[], bool], min_age_seconds: int = 900,
            now: float | None = None, dates: set | None = None,
            on_verified: Callable[[Path,os.stat_result],None] | None = None,
            on_persist: Callable[[Connection],None] | None = None,
            commit_guard=None, is_open_batch=None, should_stop=lambda:False,
            progress=None, camera=None, batch_size: int=64, remove_empty=None, probe_workers: int=1, protect_before=None) -> ScanReport:
    """Stream bounded batches; commit verified records before traversing more.

    Full reconciliation only follows a complete scan. Cancellation preserves
    prior commits and never prunes. File identity and the archive lock remain
    mandatory for every transaction.
    """
    if root.is_symlink() or not root.is_dir() or not mount_check():
        raise RuntimeError('archive mount unavailable')
    zone=ZoneInfo(timezone_name)
    now=time.time() if now is None else now
    if min_age_seconds < 0 or not math.isfinite(now) or not 1<=batch_size<=64 or type(probe_workers) is not int or not 1<=probe_workers<=4:
        raise ValueError('invalid scan parameters')
    accepted=failed=removed=scanned=unchanged_count=skipped=empty_removed=empty_deferred=0
    def invalid(path):
        nonlocal failed,scanned
        failed+=1;scanned+=1
        if failed<=10:logging.warning('Archive MP4 not indexable: %s',path.relative_to(root))
    def recent(path,info):
        # A current segment is protected by publication grace. A restored file
        # can have the same mtime but refer to hours-old, deletable history.
        rec=recording_info(root,path,strict=True)
        if rec is not None:
            times=(rec.utc_timestamp,) if rec.utc_timestamp else utc_candidates(rec.timestamp,zone)
            if times and all(t.timestamp()>=protect_before for t in times):return
        if info.st_mtime>now+300:
            invalid(path)
            return
        raise RecentHistory()
    recordings=iter_recordings(root,min_age_seconds=min_age_seconds,now=now,dates=dates,timezone_name=timezone_name,camera=camera,on_invalid=invalid,
                               on_recent=recent if protect_before is not None else None)
    gen=None
    complete_scan=dates is None and camera is None
    def report(interrupted=False):
        return ScanReport(accepted,failed,removed,scanned,unchanged_count,skipped,interrupted,empty_removed,empty_deferred)
    def known_rows(items):
        paths=[item[0] for item in items]
        return {r[0]:r[1:] for r in db.execute('SELECT r.relative_path,r.id,r.camera,r.local_time,r.utc_first,r.utc_second,r.duration,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns FROM recordings r LEFT JOIN recording_identity i ON i.relative_path=r.relative_path WHERE r.relative_path IN ('+','.join('?' for _ in paths)+')',paths)} if paths else {}
    def verify_file(item):
        info=(root/item[0]).lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or
                (info.st_size,info.st_mtime_ns,str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns))!=item[6:11]):
            raise ValueError('recording changed before index commit')
        return info
    def commit(items):
        nonlocal gen,accepted,failed,unchanged_count
        if not mount_check():raise RuntimeError('archive mount changed during scan')
        # Recent/scoped scans never prune. If all records and identities are
        # exactly unchanged, there is nothing to write or serialize globally.
        # Do not use this shortcut for fresh probes (stream info may change).
        if not complete_scan and all(not item[11] for item in items):
            known=known_rows(items)
            if all(item[0] in known and tuple(known[item[0]][1:])==item[1:11] for item in items):
                try:
                    for item in items:verify_file(item)
                except (OSError,ValueError):pass
                else:
                    if not mount_check():raise RuntimeError('archive mount changed during scan')
                    accepted+=len(items);unchanged_count+=len(items)
                    if progress is not None:progress(report())
                    return
        started=time.monotonic()
        with (commit_guard() if commit_guard is not None else contextlib.nullcontext()):
            # Scoped historical scans never prune or change generation. Use
            # the same lock order and durable ID reservation as publication.
            scoped=camera is not None and not complete_scan and isinstance(db,Connection)
            reserved=iter(())
            if scoped:
                if any(item[1]!=camera for item in items):raise RuntimeError('mixed historical camera batch')
                missing=len(items)-len(known_rows(items))
                if missing:reserved=iter(reserve_publication_ids(db,missing))
                db.begin()
            else:sql.begin_write(db,'archive')
            try:
                if scoped:
                    db.lock_shared('archive');publication_camera_lock(db,[camera])
                if not mount_check():raise RuntimeError('archive mount changed during reconciliation')
                if gen is None:
                    gen=db.execute('SELECT generation FROM archive_scan_state WHERE id=1').fetchone()[0]
                    if complete_scan:
                        gen+=1
                        db.execute('UPDATE archive_scan_state SET generation=? WHERE id=1',(gen,))
                highwater=None
                # Read identities once under the same archive domain lock;
                # no stale pre-probe cache is trusted for allocation.
                known=known_rows(items)
                initial_highwater=None
                identities=[];generation_only=[];inserts=[]
                for item in items:
                    try:
                        verified_info=verify_file(item)
                    except (OSError,ValueError):
                        failed+=1;continue
                    existing=known.get(item[0])
                    existing_id=existing[0] if existing is not None else None
                    if existing is not None and tuple(existing[1:])==item[1:11]:
                        # Identical record and identity: refresh the scan marker
                        # in one set operation instead of rewriting metadata.
                        if complete_scan:generation_only.append(existing_id)
                        if on_verified is not None and item[11]:on_verified(root/item[0],verified_info)
                        accepted+=1
                        if not item[11]:unchanged_count+=1
                        continue
                    if existing_id is None and scoped:
                        rid=next(reserved,None)
                        if rid is None:raise RuntimeError('historical allocation changed; retry unit')
                        inserts.append((rid,*item[:8],gen))
                    elif existing_id is None:
                        if highwater is None:
                            highwater=db.execute('SELECT GREATEST(highwater,(SELECT COALESCE(MAX(id),0) FROM recordings)) FROM archive_recording_sequence WHERE id=1').fetchone()[0]
                            initial_highwater=highwater
                        if highwater>=9_999_999_999_999:raise RuntimeError('recording identity limit reached')
                        highwater+=1
                    if not scoped or existing_id is not None:
                        rid=existing_id if existing_id is not None else highwater
                        store_recording(db,rid,(*item[:8],gen),existing_id is not None,advance_sequence=False)
                    identities.append((item[0],item[8],item[9],item[10]))
                    if on_verified is not None and item[11]:on_verified(root/item[0],verified_info)
                    accepted+=1
                    if not item[11]:unchanged_count+=1
                if inserts:insert_recording_rows(db,inserts)
                if generation_only:
                    marks=','.join('?' for _ in generation_only)
                    if db.execute('UPDATE recordings SET generation=? WHERE id IN ('+marks+')',(gen,*generation_only)).rowcount!=len(generation_only):
                        raise RuntimeError('recording identity changed')
                if highwater is not None and highwater!=initial_highwater and db.execute('UPDATE archive_recording_sequence SET highwater=GREATEST(highwater,?) WHERE id=1',(highwater,)).rowcount!=1:
                    raise RuntimeError('recording sequence missing')
                if identities:
                    db.executemany('INSERT INTO recording_identity(relative_path,device,inode,ctime_ns) VALUES(?,?,?,?) ON DUPLICATE KEY UPDATE device=VALUES(device),inode=VALUES(inode),ctime_ns=VALUES(ctime_ns)',identities)
                if on_persist is not None:on_persist(db)
                if not mount_check():raise RuntimeError('archive mount changed during reconciliation')
                db.commit()
            except BaseException:
                db.rollback();raise
        elapsed=time.monotonic()-started
        if elapsed>=1.0:
            logging.warning('Archive index batch slow: items=%d unchanged=%d writes=%d lock_and_commit=%.3fs',len(items),len(generation_only),len(identities),elapsed)
        if progress is not None:progress(report())
    while not should_stop():
        group=list(islice(recordings,batch_size))
        if not group:break
        names=[str(r.path.relative_to(root)) for r in group]
        marks=','.join('?' for _ in names)
        rows=db.execute('SELECT r.relative_path,r.file_size,r.mtime_ns,r.duration,i.device,i.inode,i.ctime_ns FROM recordings r LEFT JOIN recording_identity i ON i.relative_path=r.relative_path WHERE r.relative_path IN ('+marks+')',names)
        existing={r[0]:r[1:] for r in rows}
        candidates=[];changed=[]
        for r,relative in zip(group,names):
            try:
                info=r.path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise ValueError('invalid file')
                cached=existing.get(relative)
                unchanged=bool(info.st_size>0 and cached and cached[0]==info.st_size and cached[1]==info.st_mtime_ns
                               and cached[3]==str(info.st_dev) and cached[4]==str(info.st_ino)
                               and cached[5]==str(info.st_ctime_ns))
                candidates.append((r,relative,info,cached,unchanged))
                if not unchanged:changed.append(r.path)
            except (OSError,ValueError):failed+=1;scanned+=1
        if should_stop():return report(True)
        active={}
        if changed and is_open_batch is not None:
            # A failed batch is not permission to probe a potentially open file.
            # Surface the RPC failure and retry on the next worker pass.
            states=is_open_batch(changed)
            if len(states)!=len(changed) or any(type(x) is not bool for x in states):raise RuntimeError('invalid activity response')
            active=dict(zip(changed,states))
        items=[];ready=[]
        for r,relative,info,cached,unchanged in candidates:
            if should_stop():break
            scanned+=1
            try:
                if not unchanged and (active[r.path] if is_open_batch is not None else is_open(r.path)):
                    skipped+=1;continue
                if info.st_size==0 and remove_empty is not None:
                    if remove_empty(r.path,info):empty_removed+=1
                    else:empty_deferred+=1
                    continue
                ready.append((r,relative,info,cached,unchanged))
            except (OSError,RuntimeError,ValueError,TypeError,KeyError):failed+=1
        def prepare(candidate, inspection=None):
            r,relative,info,cached,unchanged=candidate
            times=(r.utc_timestamp,) if r.utc_timestamp is not None else utc_candidates(r.timestamp,zone)
            duration=float(cached[2]) if unchanged else index_duration(relative,times[0].isoformat() if times else None,times[1].isoformat() if len(times)>1 else None,info.st_mtime_ns,inspection)
            if not math.isfinite(duration) or duration<=0 or duration>86400:raise ValueError('invalid duration')
            after=r.path.lstat()
            if (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):raise RuntimeError('file changed')
            local_time=r.utc_timestamp.astimezone(zone).replace(tzinfo=None) if r.utc_timestamp is not None else r.timestamp
            return (relative,r.path.relative_to(root).parts[0],local_time.isoformat(),times[0].isoformat() if times else None,
                    times[1].isoformat() if len(times)>1 else None,duration,info.st_size,info.st_mtime_ns,
                    str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns),not unchanged)
        # Only the read-only inspection callback crosses threads. DB, callbacks,
        # deletion, generation and commit all remain on the owning thread.
        with contextlib.ExitStack() as stack:
            pool=stack.enter_context(ThreadPoolExecutor(max_workers=probe_workers)) if probe_workers>1 and sum(not row[4] for row in ready)>1 else None
            for offset in range(0,len(ready),probe_workers):
                if should_stop():break
                chunk=ready[offset:offset+probe_workers]
                futures=[pool.submit(inspect_duration,row[0].path) if pool and not row[4] else None for row in chunk]
                for row,future in zip(chunk,futures):
                    try:
                        result=None if row[4] else future.result() if future else inspect_duration(row[0].path)
                        items.append(prepare(row,result))
                    except (OSError,RuntimeError,ValueError,TypeError,KeyError) as exc:
                        failed+=1
                        if failed<=10:logging.warning('Archive probe failed: %s (%s)',row[1],type(exc).__name__)
        commit(items)
    if should_stop():return report(True)
    if gen is None and complete_scan:commit([])
    # Only an exhaustive traversal may reconcile missing paths. Use keyset
    # batches; never remove a row merely because a probe failed or was skipped.
    if complete_scan:
        last=0
        while not should_stop():
            with (commit_guard() if commit_guard is not None else contextlib.nullcontext()):
                sql.begin_write(db,'archive')
                try:
                    if not mount_check():raise RuntimeError('archive mount changed during reconciliation')
                    stale=db.execute('SELECT id,relative_path FROM recordings WHERE generation<>? AND id>? ORDER BY id LIMIT ?',(gen,last,batch_size)).fetchall()
                    for row_id,relative in stale:
                        last=row_id
                        try:(root/relative).lstat()
                        except FileNotFoundError:
                            db.execute('DELETE FROM recording_identity WHERE relative_path=?',(relative,))
                            db.execute('DELETE FROM recording_stream_info WHERE relative_path=?',(relative,))
                            db.execute('DELETE FROM recordings WHERE id=?',(row_id,));removed+=1
                        except OSError:continue
                    if not mount_check():raise RuntimeError('archive mount changed during reconciliation')
                    db.commit()
                except BaseException:db.rollback();raise
            if not stale:break
    return report(should_stop())


def index_published_batch(db: Connection, root: Path, timezone_name: str, entries, *, mount_check, strict=False):
    """Commit pre-probed files with shared archive and sorted camera locks.

    Legacy scans/protection still hold the exclusive archive domain. Reserve
    missing IDs in a short committed transaction, so disjoint camera commits
    no longer hold a global sequence lock throughout file validation/writes.
    Re-read existing rows under camera locks; duplicate allocations may be
    burned, not reused. Callers still hold the filesystem index guard.
    """
    entries=list(entries)
    if not 1<=len(entries)<=64:raise ValueError('invalid published batch size')
    if not mount_check():raise RuntimeError('archive mount unavailable')
    zone=ZoneInfo(timezone_name)
    prepared=[];seen=set()
    def fingerprint(info):
        return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_nlink)
    with contextlib.ExitStack() as handles:
        for path,signature,inspection,expected_ctime_ns in entries:
            try:
                relative=str(path.relative_to(root))
                if relative in seen:raise ValueError('duplicate published path')
                seen.add(relative)
                streams=inspection.get('streams')
                if not isinstance(streams,list) or not all(isinstance(x,dict) for x in streams) or not any(x.get('codec_type')=='video' for x in streams):raise ValueError('invalid streams')
                fd,info=open_confined(root,relative);handles.callback(os.close,fd)
                expected=fingerprint(info)
                if expected[:4]!=signature or (expected_ctime_ns is not None and expected[4]!=expected_ctime_ns):raise ValueError('published file changed')
                recording=recording_info(root,path,strict=True)
                if recording is None or (recording.device,recording.inode,recording.size,recording.mtime_ns,recording.ctime_ns)!=expected[:5]:raise ValueError('invalid published recording')
                times=(recording.utc_timestamp,) if recording.utc_timestamp is not None else utc_candidates(recording.timestamp,zone)
                first=times[0].isoformat() if times else None
                second=times[1].isoformat() if len(times)>1 else None
                duration=index_duration(relative,first,second,info.st_mtime_ns,inspection)
                local=recording.utc_timestamp.astimezone(zone).replace(tzinfo=None) if recording.utc_timestamp is not None else recording.timestamp
                values=(relative,path.relative_to(root).parts[0],local.isoformat(),first,second,duration,info.st_size,info.st_mtime_ns)
                prepared.append((path,fd,expected,values,int(any(x.get('codec_type')=='audio' for x in streams))))
            except (OSError,ValueError,TypeError,KeyError) as error:
                if strict:raise
                logging.info('Published index candidate invalidated: %s (%s)',path.name,type(error).__name__)
        if not prepared:return set()
        names=[item[3][0] for item in prepared]
        if db.in_transaction:raise RuntimeError('publication requires idle connection')
        def existing_rows():
            return dict(db.execute('SELECT relative_path,id FROM recordings WHERE relative_path IN ('+','.join('?' for _ in names)+')',names))
        # Read before reserving; all paths are physically pinned. Concurrent
        # insertion can reduce the needed count, but never consume another
        # transaction's IDs. Unexpected absence defers rather than acquiring
        # the sequence lock while holding camera locks.
        predicted=existing_rows()
        count=len(names)-len(predicted)
        reserved=iter(reserve_publication_ids(db,count) if count else ())
        db.begin()
        try:
            db.lock_shared('archive')
            publication_camera_lock(db,[item[3][1] for item in prepared])
            if not mount_check():raise RuntimeError('archive mount changed')
            gen=db.execute('SELECT generation FROM archive_scan_state WHERE id=1').fetchone()[0]
            existing=existing_rows()
            identities=[];audio=[];committed=set();inserts=[]
            for path,fd,expected,values,has_audio in prepared:
                try:
                    if fingerprint(os.fstat(fd))!=expected or fingerprint(path.lstat())!=expected or expected[-1]!=1:
                        raise ValueError('published recording changed')
                except (OSError,ValueError):
                    if strict:raise
                    continue
                relative=values[0];rid=existing.get(relative)
                if rid is None:
                    rid=next(reserved,None)
                    if rid is None:raise RuntimeError('recording allocation changed; retry on new batch')
                    inserts.append((rid,*values,gen))
                else:
                    store_recording(db,rid,(*values,gen),True,advance_sequence=False)
                identities.append((relative,str(expected[0]),str(expected[1]),str(expected[4])))
                audio.append((relative,has_audio));committed.add(relative)
            insert_recording_rows(db,inserts)
            if identities:
                db.executemany('INSERT INTO recording_identity(relative_path,device,inode,ctime_ns) VALUES(?,?,?,?) ON DUPLICATE KEY UPDATE device=VALUES(device),inode=VALUES(inode),ctime_ns=VALUES(ctime_ns)',identities)
                db.executemany('INSERT INTO recording_stream_info(relative_path,has_audio) VALUES(?,?) ON DUPLICATE KEY UPDATE has_audio=VALUES(has_audio)',audio)
            if not mount_check():raise RuntimeError('archive mount changed')
            db.commit()
            return committed
        except BaseException:
            with contextlib.suppress(Exception):db.rollback()
            raise


def index_published(db: Connection, root: Path, path: Path, timezone_name: str,
                    signature: tuple[int,int,int,int], inspection: dict, *, mount_check, expected_ctime_ns=None) -> None:
    """Single verified publication; retain its strict error contract."""
    index_published_batch(db,root,timezone_name,[(path,signature,inspection,expected_ctime_ns)],mount_check=mount_check,strict=True)


def prune_missing(db,root,*,mount_check,commit_guard,should_stop=lambda:False,batch_size=64):
    """After a complete scoped traversal, remove only physically absent rows.

    Bounded keyset batches; no generation rewrite or deletion of media.
    Files re-published between the read and the transaction are preserved.
    """
    last=0;removed=0
    while not should_stop():
        rows=db.execute('SELECT id,relative_path FROM recordings WHERE id>? ORDER BY id LIMIT ?',(last,batch_size)).fetchall()
        if not rows:return removed
        absent=[]
        for rid,relative in rows:
            try:
                (root/relative).lstat()
            except FileNotFoundError:absent.append((rid,relative))
            except (OSError,ValueError,RuntimeError):continue
        if absent:
            with commit_guard():
                sql.begin_write(db,'archive')
                try:
                    if not mount_check():raise RuntimeError('archive mount changed')
                    for rid,relative in absent:
                        try:
                            fd,_=open_confined(root,relative);os.close(fd)
                        except FileNotFoundError:
                            removed+=db.execute('DELETE FROM recordings WHERE id=? AND relative_path=?',(rid,relative)).rowcount
                        except (OSError,ValueError,RuntimeError):continue
                    if not mount_check():raise RuntimeError('archive mount changed')
                    db.commit()
                except BaseException:db.rollback();raise
        last=rows[-1][0]
    return removed
