"""Retention orchestration with explicit mount, lock and activity checks."""
from __future__ import annotations
import contextlib
import fcntl
import os
import time
import logging
from dataclasses import dataclass
from pathlib import Path
from itertools import islice
from typing import Callable
from .files import open_confined,try_exclusive
from .activity_rpc import ActivityPathUnavailable
from .rotation import list_recordings,unlink_confined,prune_empty_parents
from .storage import MountIdentity,DirectoryIdentity,matches,space_for
from .timeline import utc_candidates
from zoneinfo import ZoneInfo

class RetentionBusy(RuntimeError):pass

ROTATION_INTERVAL = 15


def rotation_step(minimum: int, buffer: int) -> int:
    """Use a fraction of both configured reserves; no fixed byte/file cap."""
    if minimum<0 or buffer<0:raise ValueError('invalid space threshold')
    if not buffer:return 0
    return max(1,min(minimum or buffer,buffer)//10)


def rotation_trigger(minimum: int, buffer: int) -> int:
    return minimum+buffer-rotation_step(minimum,buffer)


def cycle_target(before: int, minimum: int, buffer: int, emergency: int) -> int:
    """Recover a reserve-sized increment, or restore minimum without delay.

    Emergency recovery keeps its original full target. A zero buffer means
    recovery exactly to the configured minimum, not a zero-size batch.
    """
    target=minimum+buffer
    if before<emergency:return target
    goal=min(target,max(minimum,before+rotation_step(minimum,buffer)))
    # Finish the reserve when this pass would leave us above the trigger.
    # Otherwise the next idle check would intentionally skip the remainder.
    return target if goal>=rotation_trigger(minimum,buffer) else goal


def adaptive_cycle_target(before: int, minimum: int, buffer: int, emergency: int, *, incoming: int = 0) -> int:
    """Catch up faster below the configured reserve, with a measured allowance.

    incoming is an estimate of bytes consumed between polls, not a deletion
    authorization. Actual statvfs values determine when to stop, and the
    configured full target is never exceeded except by the last whole file.
    """
    goal=cycle_target(before,minimum,buffer,emergency)
    if before<minimum:
        goal=max(goal,minimum+max(minimum-before,rotation_step(minimum,buffer)))
    return min(minimum+buffer,goal+max(0,incoming))


@dataclass(frozen=True)
class RetentionResult:
    before: int
    after: int
    selected: tuple[str,...]
    preview: bool
    reached_target: bool
    protected_count: int = 0
    protected_bytes: int = 0
    unknown_time_count: int = 0
    unknown_time_bytes: int = 0
    limited: bool = False
    deferred: bool = False
    unindexed_count: int = 0
    indexed_count: int = 0
    index_failed_count: int = 0
    busy_count: int = 0
    active_count: int = 0
    changed_count: int = 0
    goal: int | None = None

@contextlib.contextmanager
def exclusive_worker_lock(lock_file: Path):
    flags=os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0)
    fd=os.open(lock_file,flags,0o600)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RetentionBusy('another retention worker is running')
        yield
    finally:os.close(fd)

def publication_gate(lock_file: Path) -> Path:
    return lock_file.with_name(lock_file.name+'.publication-waiter')

@contextlib.contextmanager
def rotation_archive_lock(lock_file: Path):
    """Yield to a publisher waiting for the global lock; keep the gate brief."""
    with contextlib.ExitStack() as locks:
        with exclusive_worker_lock(publication_gate(lock_file)):
            locks.enter_context(exclusive_worker_lock(lock_file))
        yield

@contextlib.contextmanager
def shared_archive_lock(lock_file: Path):
    flags=os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0)
    fd=os.open(lock_file,flags,0o600)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:raise RetentionBusy('archive rotation is running')
        yield
    finally:os.close(fd)

@contextlib.contextmanager
def index_mutation_lock(lock_file: Path, *, reconciliation=False):
    """Keep the index stable during metadata planning without blocking MP4 publication.

    Callers acquire the archive lock first. Rotation/storage changes already
    require exclusive archive access or maintenance, respectively.
    """
    path=lock_file.with_name(lock_file.name+'.index-mutations')
    lock=exclusive_worker_lock if reconciliation else shared_archive_lock
    with lock(path):yield


@contextlib.contextmanager
def index_write_guard(lock_file: Path):
    with shared_archive_lock(lock_file),index_mutation_lock(lock_file):yield


@contextlib.contextmanager
def wait_index_write_guard(lock_file: Path, *, should_stop=lambda:False, timeout=20.0,
                           monotonic=time.monotonic, sleep=time.sleep):
    """Retry only acquisition. Never replay a transaction of unknown outcome."""
    deadline=monotonic()+timeout
    delay=0.05
    with contextlib.ExitStack() as stack:
        while True:
            if should_stop():raise RetentionBusy('index wait cancelled')
            try:
                stack.enter_context(index_write_guard(lock_file))
                break
            except RetentionBusy:
                remaining=deadline-monotonic()
                if remaining<=0:raise
                sleep(min(delay,remaining));delay=min(0.5,delay*2)
        yield

@contextlib.contextmanager
def metadata_reconcile_guard(lock_file: Path):
    with shared_archive_lock(lock_file),index_mutation_lock(lock_file,reconciliation=True):yield

def run(root: Path, identity: MountIdentity | DirectoryIdentity, *, minimum: int, target: int, lock_file: Path,
        protected: Callable[[str], bool], active: Callable[[Path], bool], preview: bool = True,
        free: Callable[[Path],int] | None = None, mount_guard: Callable[[],bool] | None = None,
        on_remove: Callable[[str],None] | None = None, timezone_name: str = 'Europe/Warsaw',
        verified_index: Callable[[str,os.stat_result],bool] | None = None,
        cycle_goal: Callable[[int],int] | None = None,
        candidates: Callable[[],object] | None = None,
        before_remove: Callable[[str],None] | None = None,
        stop_at_unindexed_above: int | None = None,
        index_missing: Callable[[str,int,os.stat_result],bool] | None = None,
        min_closed_age: float = 30.0,
        prepare_page=None, prepare_ahead=None, commit_ahead=None,
        suspended=lambda:False, deletion_guard=contextlib.nullcontext) -> RetentionResult:
    """Remove oldest completed recordings, failing closed on uncertain conditions.

    active must detect any process holding a file open and raise on uncertainty.
    File locking protects only cooperating processes. The active detector must run
    with sufficient privileges and the storage must be a local filesystem.
    """
    if minimum<0 or target<minimum:raise ValueError('invalid space threshold')
    mount_guard=mount_guard or (lambda:True)
    if not root.is_absolute() or root.is_symlink() or not matches(root,identity) or not mount_guard():
        raise RuntimeError('archive identity mismatch')
    free=free or (lambda p:space_for(p).free_for_service)
    zone=ZoneInfo(timezone_name)
    # Serialize destructive runs independently of the archive coordination lock.
    # The expensive traversal must not prevent recorder publication or indexing.
    worker_lock=lock_file.with_name(lock_file.name+('.preview-scan' if preview else '.rotation-worker'))
    with exclusive_worker_lock(worker_lock), contextlib.ExitStack() as cleanup:
        if not matches(root,identity) or not mount_guard():raise RuntimeError('archive identity changed')
        before=free(root);remaining=before;selected=[];protected_count=0;protected_bytes=0;unknown_time_count=0;unknown_time_bytes=0
        limited=False;deferred=False;unindexed_seen=False
        unindexed_count=indexed_count=index_failed_count=busy_count=active_count=changed_count=0
        needs_rotation=before<minimum
        goal=target if preview or cycle_goal is None else cycle_goal(before)
        if not 0<=goal<=target:raise ValueError('invalid cycle goal')
        if not needs_rotation and not preview:
            if not matches(root,identity) or not mount_guard():raise RuntimeError('archive identity changed')
            return RetentionResult(before,before,(),preview,True)
        source = candidates() if candidates is not None and not preview else list_recordings(root,timezone_name=timezone_name)
        if prepare_page is not None and not preview:
            def prepared(source):
                nonlocal indexed_count
                iterator=iter(source)
                while page:=list(islice(iterator,16)):
                    indexed_count+=prepare_page(page)
                    yield from page
            if prepare_ahead is None:
                source=prepared(source)
            else:
                # At most one future page. The first page is prepared normally;
                # subsequent pages use a separate, thread-owned DB connection.
                # Do not keep a speculative probe alive after this cycle ends.
                from concurrent.futures import ThreadPoolExecutor
                import threading
                def pipelined(source):
                    nonlocal indexed_count
                    iterator=iter(source)
                    page=list(islice(iterator,16))
                    if not page:return
                    indexed_count+=prepare_page(page)
                    stop=threading.Event()
                    with ThreadPoolExecutor(max_workers=1,thread_name_prefix='rotation-lookahead') as pool:
                        future=None
                        try:
                            while page:
                                following=list(islice(iterator,16))
                                future=pool.submit(prepare_ahead,following,stop.is_set) if following else None
                                yield from page
                                page=following
                                if future is not None:
                                    prepared_page=future.result()
                                    indexed_count+=commit_ahead(prepared_page) if commit_ahead is not None else prepared_page
                        finally:
                            stop.set()
                            if future is not None:future.cancel()
                source=pipelined(source)
            cleanup.callback(source.close)
        for index,recording in enumerate(source):
            if not preview and suspended():
                deferred=True;break
            # A preview inspects the complete archive but does not delete; avoid
            # spawning a mount probe for every file. Actual deletion still
            # rechecks immediately before every unlink below.
            if (not preview or index%128==0) and (not matches(root,identity) or not mount_guard()):raise RuntimeError('archive identity changed')
            relative=str(recording.path.relative_to(root))
            is_protected=protected(relative)
            if is_protected:protected_count+=1;protected_bytes+=recording.size
            if recording.utc_timestamp is None and not utc_candidates(recording.timestamp,zone):
                unknown_time_count+=1;unknown_time_bytes+=recording.size;continue
            if is_protected:continue
            # The preview reports all protected and unresolvable recordings,
            # even after the target is reached or rotation is not necessary.
            if not needs_rotation or remaining>=target:continue
            with contextlib.ExitStack() as locks:
                fd=None
                try:
                    # The authenticated activity RPC excludes this caller's PID.
                    # Keep the exclusive per-file flock during the activity check
                    # and unlink; other processes must remain visible.
                    fd,info=open_confined(root,relative)
                    snapshot=(recording.device,recording.inode,recording.size,recording.mtime_ns,recording.ctime_ns)
                    def current(info):return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
                    if current(info)!=snapshot:changed_count+=1;continue
                    if not try_exclusive(fd):busy_count+=1;deferred=True;continue
                    # A missing identity is not authorization to delete. Probe the
                    # pinned inode without the global archive lock; commit under
                    # the ordinary index guard, then recheck all protections.
                    if verified_index is not None and not verified_index(relative,info):
                        unindexed_count+=1
                        recovered=False
                        if not preview and index_missing is not None:
                            if time.time()-info.st_mtime<min_closed_age:
                                active_count+=1;deferred=True
                            elif active(recording.path):
                                active_count+=1;deferred=True
                            else:
                                try:recovered=index_missing(relative,fd,info)
                                except RetentionBusy:busy_count+=1;deferred=True
                                if recovered:indexed_count+=1
                                else:index_failed_count+=1
                        if not recovered:
                            if not preview and not unindexed_seen:
                                logging.info('Rotation candidate requires verified index: %s',relative)
                                unindexed_seen=True
                            if stop_at_unindexed_above is not None and remaining>=stop_at_unindexed_above and not preview:
                                deferred=True;break
                            continue
                    if not preview:
                        # Give a waiting publisher priority even before the RPC.
                        try:
                            with exclusive_worker_lock(publication_gate(lock_file)):pass
                        except RetentionBusy:busy_count+=1;deferred=True;break
                    if active(recording.path):active_count+=1;deferred=True;continue
                    if not preview:
                        try:locks.enter_context(rotation_archive_lock(lock_file))
                        except RetentionBusy:busy_count+=1;deferred=True;break
                    if protected(relative):
                        protected_count+=1;protected_bytes+=recording.size;continue
                    if not preview and verified_index is not None and not verified_index(relative,info):
                        changed_count+=1;deferred=True
                        if stop_at_unindexed_above is not None and remaining>=stop_at_unindexed_above:break
                        continue
                    if not matches(root,identity) or not mount_guard():raise RuntimeError('archive identity changed')
                    if current(os.fstat(fd))!=snapshot:changed_count+=1;continue
                    if not preview:
                        if before_remove:before_remove(relative)
                        # The intent is replay-safe even if an alarm wins here.
                        # No RPC, probing, scanning or SQL write inside this gate.
                        try:
                            with deletion_guard():
                                if suspended():deferred=True;break
                                if protected(relative):
                                    protected_count+=1;protected_bytes+=recording.size;continue
                                unlink_confined(root,recording.path,expected_device=info.st_dev,expected_inode=info.st_ino,
                                                expected_metadata=(info.st_size,info.st_mtime_ns,info.st_ctime_ns))
                        except RetentionBusy:busy_count+=1;deferred=True;break
                        # An unlinked inode releases its blocks only after its last
                        # handle closes. Measure capacity after closing ours.
                        os.close(fd);fd=None
                        # Publication uses the shared archive lock; we hold exclusive.
                        # Failure to clean a directory never rolls back the unlink.
                        prune_empty_parents(root,recording.path.parent,mount_guard=mount_guard)
                        if on_remove:on_remove(relative)
                        remaining=free(root)
                    else:
                        blocks=getattr(info,'st_blocks',None)
                        estimate=min(info.st_size,blocks*512) if type(blocks) is int and blocks>=0 else info.st_size
                        remaining+=estimate
                    selected.append(relative)
                    if not preview:
                        if remaining>=target:break
                        if cycle_goal is not None:
                            # Concurrent writes can push us back below minimum
                            # or the emergency cutoff. Raise, never lower, the
                            # goal in that case; do not extend routine batches
                            # just because a deletion freed extra bytes.
                            if remaining<before:
                                goal=max(goal,cycle_goal(remaining))
                            if remaining>=goal:
                                limited=True;break
                except (FileNotFoundError,ActivityPathUnavailable):
                    changed_count+=1;deferred=True;continue
                finally:
                    if fd is not None:os.close(fd)
        # Stop any speculative probes before the final space measurement.
        cleanup.close()
        if not matches(root,identity) or not mount_guard():raise RuntimeError('archive identity changed')
        if not preview:
            remaining=free(root)
            if not matches(root,identity) or not mount_guard():raise RuntimeError('archive identity changed')
            limited=limited and remaining>=goal
        return RetentionResult(before,remaining,tuple(selected),preview,not needs_rotation or remaining>=target,protected_count,protected_bytes,unknown_time_count,unknown_time_bytes,limited,deferred,unindexed_count,indexed_count,index_failed_count,busy_count,active_count,changed_count,goal)
