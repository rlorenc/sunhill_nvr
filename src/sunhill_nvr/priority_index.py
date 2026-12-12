"""Verified, on-demand indexing of a closed rotation candidate.

The caller pins and exclusively locks the inode. Never probe under the global
archive lock or a write transaction. Commit with the same archive contract as
ordinary publication; the caller must freshly check protection and identity
before unlink. A failed probe is never permission to delete.
"""
import logging
import os
import time
import threading
from collections import OrderedDict
from . import archive, database, pending_index, retention
from .media import probe, MediaError


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# Per-process cache only. A changed inode/signature is immediately eligible;
# transient database/lock failures are never cached as bad media.
_failed = OrderedDict()
_failed_lock = threading.Lock()


def failed_until(key):
    with _failed_lock:
        return _failed.get(key, 0)


def remember_failure(key, expires):
    with _failed_lock:
        _failed[key] = expires
        _failed.move_to_end(key)
        while len(_failed) > 4096:
            _failed.popitem(last=False)


def verify(cfg, db, relative, fd, info, *, guard, inspect=probe, now=time.monotonic):
    identity = signature(info)
    key = (str(cfg.archive), relative, identity)
    if not guard():
        raise RuntimeError('archive changed before priority index')
    if pending_index.indexed(db, relative, info):
        return True
    if failed_until(key) > now():
        return False
    try:
        inspection = inspect(fd, timeout=10)
        if signature(os.fstat(fd)) != identity:
            return False
        with retention.wait_index_write_guard(cfg.archive_lock, timeout=0.5):
            if not guard() or signature(os.fstat(fd)) != identity:
                raise RuntimeError('archive changed before priority index commit')
            if not pending_index.indexed(db, relative, info):
                archive.index_published(db, cfg.archive, cfg.archive / relative,
                    cfg.timezone, identity[:4], inspection, mount_check=guard,
                    expected_ctime_ns=identity[4])
        return pending_index.indexed(db, relative, info)
    except (MediaError, ValueError, TypeError, KeyError) as error:
        # MariaDB driver errors must escape to the cycle boundary; no replay
        # of a write whose result may be unknown.
        if isinstance(error, database.DB_ERRORS):
            raise
        remember_failure(key, now() + 300)
        logging.warning('Priority index could not verify %s: %s', relative, type(error).__name__)
        return False


def prefetch(cfg,db,recordings,*,guard,activity,inspect=probe,should_stop=lambda:False,probe_only=False):
    """Probe a small physical page without the archive lock, then commit once.

    This is look-ahead only, never permission to unlink. Each candidate is
    still checked by retention after this function returns. No DB connection
    is shared with the probe threads. Failed media are cached by fingerprint.
    """
    empty=[] if probe_only else 0
    import contextlib
    from concurrent.futures import ThreadPoolExecutor
    from .files import open_confined,try_exclusive
    from .activity_rpc import ActivityPathUnavailable
    if not 1<=len(recordings)<=64:raise ValueError('invalid priority page')
    if not guard():raise RuntimeError('archive changed before priority page')
    with contextlib.ExitStack() as handles:
        stats={};paths={};opened=set()
        def close_fd(fd):
            if fd in opened:
                opened.remove(fd);os.close(fd)
        for rec in recordings:
            if should_stop():return empty
            relative=str(rec.path.relative_to(cfg.archive))
            try:fd,info=open_confined(cfg.archive,relative)
            except (OSError,ValueError):continue
            try:
                expected=(rec.device,rec.inode,rec.size,rec.mtime_ns,rec.ctime_ns)
                if signature(info)!=expected or time.time()-info.st_mtime<30:continue
                stats[relative]=info;paths[relative]=(rec.path,expected)
            finally:os.close(fd)
        # Never keep an FD for an already indexed file across a SQL query or
        # a long speculative probe. Otherwise unlink cannot reclaim its blocks.
        known=pending_index.indexed_many(db,stats)
        missing=[]
        for relative,(path,identity) in paths.items():
            if should_stop():return empty
            if relative in known or failed_until((str(cfg.archive),relative,identity))>time.monotonic():continue
            try:fd,info=open_confined(cfg.archive,relative)
            except (OSError,ValueError):continue
            opened.add(fd);handles.callback(close_fd,fd)
            if signature(info)==identity and try_exclusive(fd):missing.append((relative,path,fd,identity))
            else:close_fd(fd)
        if not missing or should_stop():return empty
        batch=getattr(activity,'batch',None)
        try:states=batch([item[1] for item in missing]) if batch else [activity(item[1]) for item in missing]
        except ActivityPathUnavailable:
            states=[]
            for item in missing:
                try:states.append(activity(item[1]))
                except ActivityPathUnavailable:states.append(True)
        if len(states)!=len(missing) or any(type(x) is not bool for x in states):raise RuntimeError('invalid priority activity response')
        ready=[item for item,state in zip(missing,states) if not state]
        for item,state in zip(missing,states):
            if state:close_fd(item[2])
        if not ready or should_stop():return empty
        def probe_one(item):
            if should_stop():return None
            relative,path,fd,identity=item
            try:
                inspection=inspect(fd,timeout=10)
                if signature(os.fstat(fd))==identity:return (path,identity[:4],inspection,identity[4])
            except (MediaError,ValueError,TypeError,KeyError,OSError) as exc:
                return exc
            return None
        prepared=[]
        with ThreadPoolExecutor(max_workers=min(2,len(ready))) as pool:
            for item,outcome in zip(ready,pool.map(probe_one,ready)):
                if isinstance(outcome,Exception):
                    relative,_,_,identity=item
                    key=(str(cfg.archive),relative,identity);remember_failure(key,time.monotonic()+300)
                    logging.warning('Priority page could not verify %s: %s',relative,type(outcome).__name__)
                elif outcome is not None:prepared.append(outcome)
        if not prepared or should_stop():return empty
        if probe_only:return prepared
        try:
            with retention.wait_index_write_guard(cfg.archive_lock,timeout=0.5,should_stop=should_stop):
                if should_stop():return empty
                if not guard():raise RuntimeError('archive changed before priority page commit')
                return len(archive.index_published_batch(db,cfg.archive,cfg.timezone,prepared,mount_check=guard))
        except retention.RetentionBusy:
            # Keep the physical page; individual candidates may be retried.
            return empty


def commit_prepared(cfg, db, entries, *, guard):
    """The lookahead releases its FDs; re-open and verify every fingerprint
    under the ordinary index guard before committing in the rotation thread.
    No unlinked or changed file can be resurrected by the stale probe.
    """
    if not entries:return 0
    try:
        with retention.wait_index_write_guard(cfg.archive_lock,timeout=0.5):
            if not guard():raise RuntimeError('archive changed before lookahead commit')
            return len(archive.index_published_batch(db,cfg.archive,cfg.timezone,entries,mount_check=guard))
    except retention.RetentionBusy:
        return 0
