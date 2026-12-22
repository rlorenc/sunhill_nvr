"""Unprivileged index, recorder and retention worker entry points."""
from __future__ import annotations
import contextlib
import json
import os
import logging
import time
from pathlib import Path
from . import alarm_retention,activity_rpc,archive,database,mount,protection,retention,health_service,clock_service,rotation_service,stream_health,service_monitor
from .media import probe
from .files import open_confined,acquire_shared,try_exclusive
from .storage import identify_directory as identify,space_for
from .supervisor import Supervisor,probe_rtsp_codec
from .cameras import SLUG
from . import fd_mount, sql_dialect as sql

class WorkerError(RuntimeError):pass

MAINTENANCE_FLAG=Path('/opt/sunhill-nvr/config/maintenance.flag')

def writes_permitted() -> bool:
    """Fail closed during activation, including an unreadable maintenance flag."""
    try:MAINTENANCE_FLAG.lstat()
    except FileNotFoundError:return True
    except OSError:return False
    return False

def rotation_permitted() -> bool:
    """No irreversible archive deletion while activation can still roll back."""
    return writes_permitted()

def enroll_storage(db,root: Path, *, inspect=mount.inspect, allow_rootfs: bool=False) -> mount.Mount:
    """Remember a mount location, without binding to a particular disk."""
    info=inspect(root)
    if info.target=='/' and not allow_rootfs:raise WorkerError('refusing system root filesystem')
    try:mount.require_local(info)
    except ValueError as exc:raise WorkerError(str(exc)) from exc
    with db:
        sql.settings_set(db,'archive_mountpoint',info.target)
    return info

def expected_mount(db) -> mount.Mount:
    row=db.execute("SELECT value FROM system_settings WHERE `key`='archive_mount'").fetchone()
    if not row:raise WorkerError('archive storage has not been enrolled')
    try:
        value=json.loads(row[0])
        if set(value)!={'target','source','fstype','uuid'}:raise ValueError()
        result=mount.Mount(**value)
        mount.require_local(result)
        return result
    except (TypeError,ValueError):raise WorkerError('invalid archive mount configuration')

def storage_guard(db,root: Path):
    from .storage_paths import guard
    return guard(db,root)

def detector(config,scope):
    root=config.archive if scope=='archive' else config.staging
    def active(file):
        relative=str(file.relative_to(root))
        return activity_rpc.query(config.activity_socket,scope,[relative])[0]
    def batch(files):
        # The helper limits both the number of paths and JSON payload size.
        # Split exceptionally long legacy names without weakening its checks.
        result=[];group=[]
        for file in files:
            relative=str(file.relative_to(root))
            proposed=group+[relative]
            raw=json.dumps({'scope':scope,'paths':proposed},separators=(',',':')).encode()+b'\n'
            if len(proposed)>64 or len(raw)>activity_rpc.MAX_REQUEST:
                result.extend(activity_rpc.query(config.activity_socket,scope,group));group=[]
            group.append(relative)
        if group:result.extend(activity_rpc.query(config.activity_socket,scope,group))
        return result
    active.batch=batch
    return active

def storage_limits(db,config) -> tuple[int,int]:
    values=dict(db.execute("SELECT `key`,value FROM system_settings WHERE `key` IN ('minimum_free','free_buffer')"))
    try:
        minimum=int(values.get('minimum_free',config.minimum_free))
        buffer=int(values.get('free_buffer',config.free_buffer))
    except (ValueError,TypeError):raise WorkerError('invalid storage limits')
    if minimum<0 or buffer<0 or minimum+buffer>2**63-1:raise WorkerError('invalid storage limits')
    return minimum,buffer

def recording_minimum_free(db,config) -> int:
    """One emergency threshold for both recording and its health report."""
    minimum,_=storage_limits(db,config)
    return max(1,min(minimum,10_000_000_000))


def recording_space_available(db,config, *, inspect=space_for) -> bool:
    """A raised rotation reserve must not stop recording before space is reclaimed.

    Retain the former default 10 GB as an upper bound on the emergency cutoff.
    Smaller configured minima remain effective; never write on zero free bytes.
    """
    minimum=recording_minimum_free(db,config)
    free=inspect(config.archive).free_for_service
    if type(free) is not int or free<0:raise WorkerError('invalid free space')
    return free>=minimum

def ensure_camera_directories(db,root: Path,guard) -> None:
    """Create camera roots under the verified archive without following links."""
    if not guard():raise WorkerError('archive mount mismatch')
    flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW
    root_fd=os.open(root,flags)
    try:
        root_mount=fd_mount.identity(root_fd)
        for (slug,) in db.execute('SELECT slug FROM cameras WHERE enabled=1'):
            if not isinstance(slug,str) or not SLUG.fullmatch(slug):raise WorkerError('invalid camera directory')
            if not guard():raise WorkerError('archive mount changed')
            try:os.mkdir(slug,0o750,dir_fd=root_fd)
            except FileExistsError:pass
            child=os.open(slug,flags,dir_fd=root_fd)
            try:
                fd_mount.require_same(root_mount,child)
            finally:os.close(child)
    finally:os.close(root_fd)

def remove_empty_recording(config,db,path,observed,*,guard,active,now):
    """Remove only an old, unprotected, repeatedly verified zero-byte MP4.

    Keep the per-file lock and repeat the activity/protection checks under the
    archive lock. Do not start a DB write transaction while waiting for /proc.
    """
    from .rotation import recording_info,unlink_confined
    from . import export_reservations
    if observed.st_size!=0 or now-observed.st_mtime<86400 or now-observed.st_ctime<300:
        return False
    relative=str(path.relative_to(config.archive))
    if recording_info(config.archive,path) is None:return False
    def signature(info):
        return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_nlink)
    fd=None
    try:
        if protection.is_protected(db,relative) or export_reservations.protected(db,relative):return False
        fd,info=open_confined(config.archive,relative,expected_size=0)
        if signature(info)!=signature(observed) or not try_exclusive(fd):return False
        if active(path):return False
        with retention.rotation_archive_lock(config.archive_lock):
            if not rotation_permitted() or not guard():return False
            with db:
                sql.begin_write(db,'archive')
                if protection.is_protected(db,relative) or export_reservations.protected(db,relative):return False
                if not rotation_permitted() or not guard() or signature(os.fstat(fd))!=signature(observed):return False
                from . import backup
                with alarm_retention.final_check(config.archive_lock,db):
                    if alarm_retention.paused(db) or backup.protected(db,relative):return False
                    unlink_confined(config.archive,path,expected_device=info.st_dev,expected_inode=info.st_ino,
                                     expected_metadata=(0,info.st_mtime_ns,info.st_ctime_ns))
                db.execute('DELETE FROM recording_identity WHERE relative_path=?',(relative,))
                db.execute('DELETE FROM recording_stream_info WHERE relative_path=?',(relative,))
                db.execute('DELETE FROM recordings WHERE relative_path=?',(relative,))
                return True
    except (retention.RetentionBusy,FileNotFoundError):return False
    finally:
        if fd is not None:os.close(fd)


def index_once(config,db, *, full: bool=True, now: float | None=None, camera=None, dates=None, should_stop=lambda:False, progress=None, probe_workers=2) -> archive.ScanReport:
    guard=storage_guard(db,config.archive)
    ensure_camera_directories(db,config.archive,guard)
    from datetime import datetime,timedelta
    from zoneinfo import ZoneInfo
    now=time.time() if now is None else now
    today=datetime.fromtimestamp(now,ZoneInfo(config.timezone)).date()
    if not full and dates is None:dates={today+timedelta(days=offset) for offset in (-2,-1,0,1)}
    import threading
    probed={};verified_streams={};probe_lock=threading.Lock()
    def duration(file):
        # Pass the verified descriptor to FFprobe rather than reopening a
        # mutable path. Reject symlinks, nested mounts and concurrent rotation.
        if not guard():raise WorkerError('archive mount mismatch')
        fd,before=open_confined(config.archive,str(file.relative_to(config.archive)))
        try:
            acquire_shared(fd)
            info=probe(fd)
            after=os.fstat(fd)
            if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                raise WorkerError('recording changed during probe')
        finally:os.close(fd)
        streams=info.get('streams')
        if isinstance(streams,list) and all(isinstance(item,dict) for item in streams):
            with probe_lock:probed[file]=any(item.get('codec_type')=='audio' for item in streams)
        return info
    def verified(file,info):
        verified_streams[str(file.relative_to(config.archive))]=probed.pop(file,None)
    def persist_streams(connection):
        connection.executemany('DELETE FROM recording_stream_info WHERE relative_path=?',
                               ((name,) for name,has_audio in verified_streams.items() if has_audio is None))
        connection.executemany('INSERT INTO recording_stream_info(relative_path,has_audio) VALUES(?,?) ON DUPLICATE KEY UPDATE has_audio=VALUES(has_audio)',
                               ((name,int(has_audio)) for name,has_audio in verified_streams.items() if has_audio is not None))
        verified_streams.clear();probed.clear()
    active=detector(config,'archive')
    from . import metadata_retention
    report=archive.refresh(db,config.archive,config.timezone,inspect_duration=duration,
                           protect_before=now-metadata_retention.PUBLISH_GRACE+30 if full else None,
                           is_open=active,is_open_batch=getattr(active,'batch',None),mount_check=guard,min_age_seconds=30,now=now,dates=dates,on_verified=verified,on_persist=persist_streams,
                           commit_guard=lambda:retention.wait_index_write_guard(config.archive_lock,should_stop=should_stop),camera=camera,should_stop=should_stop,progress=progress,
                           remove_empty=lambda path,info:remove_empty_recording(config,db,path,info,guard=guard,active=active,now=now),probe_workers=probe_workers)
    if report.interrupted:return report
    if full and camera is None and dates is None and not (report.failed or report.skipped or report.empty_deferred):
        try:
            metadata_retention.reconcile_by_camera(db,guard=guard,lock=lambda:retention.metadata_reconcile_guard(config.archive_lock),complete=True,now=now,should_stop=lambda:should_stop() or alarm_retention.paused(db),config=config)
        except (retention.RetentionBusy,RuntimeError,*database.DB_ERRORS) as exc:
            logging.warning('AI archive reconciliation deferred: %s',type(exc).__name__)
    observations={}
    max_mtime=int(now+300)*1_000_000_000
    # Historical work is already scoped by camera/day. Do not query the
    # latest audio status of every other camera on each unit completion.
    camera_query="SELECT cameras.slug FROM cameras JOIN camera_details ON camera_details.camera_id=cameras.id WHERE cameras.enabled=1 AND camera_details.record_mode ='rtsp'"
    camera_params=()
    if camera is not None:camera_query+=' AND cameras.slug=?';camera_params=(camera,)
    for (slug,) in db.execute(camera_query,camera_params):
        latest=db.execute('''SELECT r.mtime_ns,s.has_audio FROM recordings r LEFT JOIN recording_stream_info s ON s.relative_path=r.relative_path
            WHERE r.camera=? AND r.mtime_ns<=? ORDER BY r.mtime_ns DESC,r.id DESC LIMIT 1''',(slug,max_mtime)).fetchone()
        if latest is not None and latest[1] is not None:observations[slug]=(latest[0],bool(latest[1]))
    try:update_recorder_audio(db,observations,now=int(now))
    except (*database.DB_ERRORS,ValueError) as error:logging.error('Sunhill audio health error: %s',type(error).__name__)
    return report

def index_coverage_ready(db,config,marker):
    from .rotation_metadata import storage_token
    row=db.execute("SELECT value FROM system_settings WHERE `key`=?", ("archive_coverage_3_0_9",)).fetchone()
    try:return bool(row and json.loads(row[0])==storage_token(config.archive,marker))
    except (TypeError,ValueError):return False


def mark_index_coverage(db,config,*,ready):
    from .rotation_metadata import storage_token
    with db:
        sql.settings_set(db,'archive_coverage_3_0_9',json.dumps(storage_token(config.archive,identify(config.archive)) if ready else None))


def cleanup_archive_directory(config,db,relative):
    from .rotation import prune_empty_parents
    guard=storage_guard(db,config.archive)
    try:
        with retention.rotation_archive_lock(config.archive_lock):
            if rotation_permitted() and guard() and not alarm_retention.paused(db):
                return prune_empty_parents(config.archive,config.archive/relative,mount_guard=guard)
    except retention.RetentionBusy:pass
    return 0


def finalize_full_index(config,db,*,should_stop):
    """Reconcile absent indexed paths only after all day units completed.

    No MP4 probing or full filesystem traversal a second time. Revalidate
    absence under the archive guard, and keep metadata until coverage exists.
    """
    guard=storage_guard(db,config.archive)
    removed=archive.prune_missing(db,config.archive,mount_check=guard,
        commit_guard=lambda:retention.wait_index_write_guard(config.archive_lock,should_stop=should_stop),should_stop=should_stop)
    if should_stop():return removed
    from . import metadata_retention
    verified=True
    def uncertain():
        nonlocal verified
        verified=False
    metadata_retention.reconcile_by_camera(db,guard=guard,lock=lambda:retention.metadata_reconcile_guard(config.archive_lock),
        complete=True,should_stop=lambda:should_stop() or alarm_retention.paused(db),config=config,uncertain=uncertain)
    if not should_stop():
        if not guard():raise WorkerError('archive changed before index completion')
        mark_index_coverage(db,config,ready=verified and not alarm_retention.paused(db))
    return removed


def retention_once(config,db,*,preview: bool=True,preparation=None) -> retention.RetentionResult:
    removed=[]
    if not preview and not rotation_permitted():raise retention.RetentionBusy('rotation paused during maintenance')
    try:
        storage_check=storage_guard(db,config.archive)
        def guard():
            if not preview and not rotation_permitted():raise retention.RetentionBusy('rotation paused during maintenance')
            return storage_check()
        if not guard():raise WorkerError('archive mount mismatch')
        marker=identify(config.archive)
        from . import backup, pending_index, rotation_metadata, priority_index, export_reservations
        from .rotation import physical_candidates
        alarm_count=0
        def is_protected(relative):
            nonlocal alarm_count
            if backup.protected(db,relative):
                alarm_count+=1
                return True
            return protection.is_protected(db,relative) or export_reservations.protected(db,relative)
        minimum,buffer=storage_limits(db,config)
        # Small reclaim cycles near the target; keep the configured reserve
        # and the emergency recorder cutoff unchanged.
        trigger=retention.rotation_trigger(minimum,buffer)
        emergency=max(1,min(minimum,10_000_000_000))
        activity=detector(config,'archive')
        previous_cycle=rotation_service.last_cycle(db) if not preview else None
        rescue=False
        if not preview and alarm_retention.refresh(db):
            free=space_for(config.archive).free_for_service
            margin=max(1_000_000_000,2*rotation_service.incoming_bytes(previous_cycle,free))
            trigger=min(minimum+buffer,emergency+margin)
            if free>=trigger:
                if db.execute("SELECT 1 FROM system_settings WHERE `key`='rotation:critical'").fetchone():
                    rotation_service.record(db,'rotation_ok',before=free,after=free)
                return retention.RetentionResult(free,free,(),False,False,deferred=True)
            # Do not fill the entire normal reserve during an alarm.
            rescue=True
            minimum,buffer=trigger,min(margin,minimum+buffer-trigger)
            if not previous_cycle or not previous_cycle.get('alarm_rescue'):
                logging.warning('Emergency rotation during alarm free=%d target=%d',free,minimum+buffer)
        def suspended():
            return not rescue and alarm_retention.paused(db)
        def goal(free):
            if rescue:return minimum+buffer
            incoming=rotation_service.incoming_bytes(previous_cycle,free)
            return retention.adaptive_cycle_target(free,minimum,buffer,emergency,incoming=incoming)
        def note_remove(relative):
            removed.append(relative)
            with db:
                db.execute('DELETE FROM recordings WHERE relative_path=?',(relative,))
        def prepare_ahead(page,should_stop):
            if should_stop():return []
            with contextlib.closing(database.open_db(database.target(config))) as separate:
                check=storage_guard(separate,config.archive)
                def lookahead_guard():
                    return rotation_permitted() and check() and identify(config.archive)==marker
                if not rescue:should_stop=alarm_retention.preparation_stop(separate,should_stop)
                if should_stop():return []
                return priority_index.prefetch(config,separate,page,guard=lookahead_guard,
                    activity=detector(config,'archive'),should_stop=should_stop,probe_only=True)
        # Outside the emergency/deficit path, queue speculative indexing and
        # never wait for the probe in this cycle. The next cycle re-enumerates
        # physical candidates and checks committed identities from scratch.
        async_prepare=preparation is not None and not preview and not rescue and space_for(config.archive).free_for_service>=minimum
        if preparation is not None:preparation.poll()
        retry_candidate=[]
        def prepare_page(page):
            if suspended():return 0
            if async_prepare:
                preparation.request(config,marker,page)
                return 0
            stop=alarm_retention.preparation_stop(db,lambda:False) if not rescue else (lambda:False)
            return priority_index.prefetch(config,db,page,guard=guard,activity=activity,should_stop=stop)
        def index_missing(relative,fd,info):
            if async_prepare and space_for(config.archive).free_for_service>=minimum:
                from .rotation import recording_info
                rec=recording_info(config.archive,config.archive/relative,strict=True)
                if rec is not None:retry_candidate[:]=[rec]
                return False
            return priority_index.verify(config,db,relative,fd,info,guard=guard)
        result=retention.run(config.archive,marker,minimum=trigger,
                             target=minimum+buffer,
                             lock_file=config.archive_lock,protected=is_protected,
                             active=activity,preview=preview,mount_guard=guard,timezone_name=config.timezone,
                             on_remove=note_remove if not preview else None,
                             verified_index=(lambda relative,info:pending_index.indexed(db,relative,info)),
                             cycle_goal=goal,suspended=suspended,
                             deletion_guard=lambda:alarm_retention.final_check(config.archive_lock,db),
                             # A partial index cannot establish chronological completeness.
                             # Stream physical date partitions; leave the indexed path
                             # available for a future independently verified release.
                             candidates=lambda:physical_candidates(config.archive,timezone_name=config.timezone),
                             stop_at_unindexed_above=minimum,
                             index_missing=index_missing,
                             prepare_page=prepare_page,
                             prepare_ahead=None if async_prepare else prepare_ahead,
                             commit_ahead=lambda entries:priority_index.commit_prepared(config,db,entries,guard=guard),
                             before_remove=lambda relative:rotation_metadata.remember(db,config.archive,marker,relative))
        # Schedule a missed oldest candidate only after retention.run has
        # released its exclusive file FD. Do not race our own probe lock.
        if retry_candidate and not suspended():preparation.request(config,marker,retry_candidate)
        if not preview and not alarm_retention.paused(db):
            try:
                complete=index_coverage_ready(db,config,marker)
                from . import scoped_coverage
                # Scoped proof requires stable physical directories. Exclusive
                # archive access excludes publication and all index writers;
                # normal fully indexed cleanup keeps the old shared guard.
                lock=(lambda:retention.metadata_reconcile_guard(config.archive_lock)) if complete else (lambda:retention.rotation_archive_lock(config.archive_lock))
                rotation_metadata.drain(db,config.archive,marker,guard=guard,lock=lock,suspended=lambda:alarm_retention.paused(db),
                    allow_metadata=complete,scope_proof=None if complete else
                    lambda slug,spans,stop:scoped_coverage.prove(db,config.archive,slug,spans,guard=guard,timezone_name=config.timezone,should_stop=stop))
            except (retention.RetentionBusy,RuntimeError,*database.DB_ERRORS) as exc:
                logging.warning('AI rotation reconciliation deferred: %s',type(exc).__name__)
                if database.is_transient(exc):raise
        if not preview:
            if not rescue and suspended():return result
            # Report progress independently of the HA health state. A short
            # deferral or a real net gain above the recorder emergency cutoff
            # is not an exhausted rotation. Below that cutoff alert promptly.
            if result.before<trigger:
                cycle=rotation_service.describe_cycle(result,minimum,buffer,emergency,previous=previous_cycle)
                cycle['alarm_protected']=alarm_count
                if rescue:cycle['alarm_rescue']=True
                rotation_service.save_cycle(db,cycle)
                logging.info('Rotation cycle: %s',json.dumps(cycle,separators=(',',':')))
            else:
                cycle=None
                if previous_cycle and previous_cycle.get('status') not in ('complete','idle'):
                    rotation_service.save_cycle(db,{'status':'idle','updated':int(time.time()),'before':result.before,'after':result.after,'minimum':minimum,'target':minimum+buffer})
            if result.deferred and result.after>=minimum and not result.reached_target and not result.selected:
                return result
            state='rotation_ok' if result.reached_target or (result.limited and result.after>=emergency) else 'rotation_blocked'
            if cycle and cycle.get('sustained_depletion') and result.after<minimum:state='rotation_blocked'
            critical=state=='rotation_blocked' and result.after<(trigger if rescue else emergency)
            if not critical and cycle and cycle['status'] in ('progress','deferred') and result.after>=emergency:
                # Preserve the last confirmed HA state; do not generate a
                # failure or recovery for a transient, unfinished operation.
                rotation_service.record(db,'rotation_ok',before=result.before,after=result.after,files=len(removed),
                                        protected_count=result.protected_count,protected_bytes=result.protected_bytes,
                                        history_state='rotation_'+cycle['status'],update_health=False)
                return result
            previous=db.execute("SELECT state FROM system_health WHERE name='rotation'").fetchone()
            if result.before<trigger or (previous and previous[0]!=state):
                rotation_service.record(db,state,before=result.before,after=result.after,files=len(removed),
                                        protected_count=result.protected_count,protected_bytes=result.protected_bytes,critical=critical)
        return result
    except retention.RetentionBusy:raise
    except Exception as error:
        if not preview:
            # Never reuse a session after a database error, nor replay an
            # unlink/commit whose outcome is unknown. The next cycle opens a
            # new session and existing durable intents reconcile the unlink.
            try:
                if isinstance(error,database.DB_ERRORS) or database.is_transient(error):
                    with contextlib.closing(database.open_db(database.target(config))) as fresh:
                        transient=database.is_transient(error)
                        rotation_service.save_cycle(fresh,{'status':'deferred' if transient else 'error','reason':type(error).__name__,
                            'updated':int(time.time()),'files':len(removed)})
                        if not transient:rotation_service.record(fresh,'rotation_error',files=len(removed))
                else:
                    rotation_service.save_cycle(db,{'status':'error','reason':type(error).__name__,'updated':int(time.time()),'files':len(removed)})
                    rotation_service.record(db,'rotation_error',files=len(removed))
            except Exception:
                logging.warning('Cannot record rotation failure; original error retained',exc_info=True)
        raise


def retention_preview_once(config,db) -> None:
    # A separate process-level lock prevents a second worker from declaring a
    # legitimately long scan dead; after a crash the OS releases this lock.
    try:
        with retention.exclusive_worker_lock(config.archive_lock.with_name(config.archive_lock.name+'.preview-worker')):
            rotation_service.run_preview(db,lambda:retention_once(config,db,preview=True),recover_running=True)
    except retention.RetentionBusy:
        return

def recorder_supervisor(config, *, probe_workers=0) -> Supervisor:
    return Supervisor(config.staging,config.archive,timezone=config.timezone,active=detector(config,'staging'),archive_lock=config.archive_lock,codec_probe=probe_rtsp_codec,probe_workers=probe_workers)

def update_recorder_faults(db, corrupt: set[str], *, blocked: set[str] | None=None,
                           staging: set[str] | None=None, process: set[str] | None=None, now: int | None=None, observed_at: int | None=None, notification_blocked: set[str] | None=None) -> None:
    """Persist separate faults for damaged segments, publication and staging."""
    groups=[('recorder_corrupt','recording_corrupt','recording_corrupt_cleared',corrupt)]
    if blocked is not None:groups.append(('recorder_publish','recording_publish_error','recording_publish_cleared',blocked))
    if staging is not None:groups.append(('recorder_staging','recording_staging_error','recording_staging_cleared',staging))
    if process is not None:groups.append(('recorder_process','recording_process_error','recording_process_cleared',process))
    if any(not isinstance(slugs,set) or any(not isinstance(slug,str) or not SLUG.fullmatch(slug) for slug in slugs) for _,_,_,slugs in groups):
        raise ValueError('invalid recorder faults')
    now=int(time.time()) if now is None else now
    def existing(prefix,active):
        return {name.split(':',1)[1] for name,state in db.execute('SELECT name,state FROM system_health WHERE LEFT(name,?)=?',((len(prefix)+1,prefix+':'))) if state==active}
    from . import notification_policy
    # Healthy steady-state requires no write transaction; existing policy
    # state is revisited only when there is a relevant outstanding condition.
    raw={prefix:existing(prefix,active) for prefix,active,_,_ in groups}
    policies={}
    for key,value in db.execute("SELECT `key`,value FROM system_settings WHERE LEFT(`key`,10)='ha-policy:'").fetchall():
        d=json.loads(value)
        if d.get('family') in ('process','publish','staging') and (d.get('state') in notification_policy.RULES[d['family']][0] or d.get('announced') or d.get('recovery_due')):
            policies.setdefault(d['family'],set()).add(d['source'])
    if not policies and all(not slugs and not raw[prefix] for prefix,_,_,slugs in groups):return
    sql.begin_write(db,'authorization')
    try:
        for prefix,active,cleared,slugs in groups:
            old=existing(prefix,active)
            for slug,state in [(slug,active) for slug in sorted(slugs-old)]+[(slug,cleared) for slug in sorted(old-slugs)]:
                key=prefix+':'+slug
                sql.upsert(db,'system_health',('name','state','changed_at'),('name',),('state','changed_at'),(key,state,now))
            # Raw health is unchanged; corrupt is qualified from distinct
            # segment observations, never from this recurring raw snapshot.
            if prefix!='recorder_corrupt':
                name=prefix.removeprefix('recorder_')
                if observed_at is not None and not 0<=now-observed_at<=30:continue
                alarm_slugs=notification_blocked if name=='publish' and notification_blocked is not None else slugs
                relevant=alarm_slugs|old|policies.get(name,set())
                if not relevant:continue
                for cid,slug in db.execute("SELECT c.id,c.slug FROM cameras c JOIN camera_details d ON d.camera_id=c.id WHERE c.enabled=1 AND d.record_mode='rtsp'").fetchall():
                    if slug in relevant:notification_policy.observe(db,name,slug,cid,active if slug in alarm_slugs else cleared,now,sample=now if observed_at is None else observed_at)
        db.commit()
    except BaseException:db.rollback();raise

def update_recorder_audio(db, observations: dict, *, now: int | None=None) -> None:
    """Track whether the most recently observed camera segment has an audio track."""
    if not isinstance(observations,dict):raise ValueError('invalid audio observations')
    for slug,value in observations.items():
        if (not isinstance(slug,str) or not SLUG.fullmatch(slug) or not isinstance(value,tuple) or len(value)!=2
            or type(value[0]) is not int or value[0]<0 or type(value[1]) is not bool):
            raise ValueError('invalid audio observation')
    if not observations:return
    now=int(time.time()) if now is None else now
    if now<0:raise ValueError('invalid observation time')
    maximum=(now+300)*1_000_000_000
    sql.begin_write(db,'authorization')
    try:
        for slug,(mtime,has_audio) in sorted(observations.items()):
            row=db.execute("SELECT cameras.id FROM cameras JOIN camera_details ON camera_details.camera_id=cameras.id WHERE cameras.slug=? AND cameras.enabled=1 AND camera_details.record_mode ='rtsp'",(slug,)).fetchone()
            if not row:continue
            key='recorder_audio_seen:'+slug
            previous=db.execute('SELECT value FROM system_settings WHERE `key`=?',(key,)).fetchone()
            try:last=int(previous[0]) if previous else -1
            except (TypeError,ValueError) as exc:raise ValueError('invalid audio state') from exc
            if last>maximum:last=-1  # A corrected clock must not suppress future observations.
            timestamp=min(mtime,maximum)
            if timestamp<last:continue
            state='recording_audio_ok' if has_audio else 'recording_audio_missing'
            health_key='recorder_audio:'+slug
            sql.settings_set(db,key,str(timestamp))
            sql.system_health_set(db,health_key,state,now)
            # Historical index observations remain diagnostic only. The HA
            # audio policy consumes distinct newly closed live-session files.
        db.commit()
    except BaseException:db.rollback();raise


def update_recorder_notifications(db, observations: dict, *, now: int | None=None) -> None:
    """Consume only current-session observations, in file write order."""
    if not observations:return
    from . import notification_policy, maintenance_notifications
    import hashlib
    now=int(time.time()) if now is None else now
    window=maintenance_notifications.read()
    from .recording_settings import segment_seconds
    freshness=max(300,2*segment_seconds(db)+120)
    sql.begin_write(db,'authorization')
    try:
        cameras=dict(db.execute("SELECT c.slug,c.id FROM cameras c JOIN camera_details d ON d.camera_id=c.id WHERE c.enabled=1 AND d.record_mode='rtsp'"))
        for (slug,path),(mtime,good,audio) in sorted(observations.items(),key=lambda item:(item[1][0],item[0])):
            if slug not in cameras:continue
            # A delayed buffered observation from before or during maintenance
            # is never evidence of a newly failing recording.
            if window and window.get('end') is not None and mtime<=(window['end']+maintenance_notifications.GRACE)*1_000_000_000:continue
            if not (now-freshness)*1_000_000_000<=mtime<=(now+300)*1_000_000_000:continue
            sample=(mtime,hashlib.sha256(path.encode()).hexdigest())
            notification_policy.observe(db,'corrupt',slug,cameras[slug],'recording_corrupt_cleared' if good else 'recording_corrupt',now,sample=sample,freshness=freshness)
            if good and audio is not None:
                notification_policy.observe(db,'audio',slug,cameras[slug],'recording_audio_ok' if audio else 'recording_audio_missing',now,sample=sample,freshness=freshness)
        db.commit()
    except BaseException:db.rollback();raise


def selected_recorders(db) -> set[str]:
    return {row[0] for row in db.execute("SELECT cameras.slug FROM cameras JOIN camera_details ON cameras.id=camera_details.camera_id WHERE cameras.enabled=1 AND camera_details.record_mode='rtsp'")}


def health_once(config,db) -> None:
    from . import archive_compat
    archive_compat.cleanup(config.database.parent/'.archive-hvc1-cache')
    try:stale_after=health_service.stale_threshold(db)
    except ValueError:
        logging.error('Sunhill recording health threshold invalid; using default')
        stale_after=health_service.DEFAULT_STALE_AFTER
    health_service.update(db,stale_after=stale_after)
    service_monitor.check(db)
    try:
        guard=storage_guard(db,config.archive)
        if not guard():raise WorkerError('archive mount mismatch')
        minimum=recording_minimum_free(db,config)
        health_service.update_storage(db,space_for(config.archive).free_for_service,minimum)
    except (OSError,ValueError,RuntimeError):
        health_service.storage_unavailable(db)
    health_service.deliver(db)
    # Optional bounded history maintenance never touches video or backup data.
    from . import history_retention
    try:history_retention.prune(db)
    except (ValueError,RuntimeError,*database.DB_ERRORS) as exc:
        logging.warning('History retention deferred: %s',type(exc).__name__)

def clocks_once(config,db, *, should_stop=lambda:False) -> None:
    """Check ONVIF clocks separately so slow cameras do not delay health checks."""
    clock_service.check(db,should_stop=should_stop)

def streams_once(config,db, *, should_stop=lambda:False) -> None:
    from . import device_diagnosis
    device_diagnosis.refresh_missing(db,should_stop=should_stop)
    if should_stop():return
    stream_health.check(db,should_stop=should_stop)
    if not should_stop() and stream_health.gateway_available():
        from . import camera_statistics
        camera_statistics.refresh(db,should_stop=should_stop)
