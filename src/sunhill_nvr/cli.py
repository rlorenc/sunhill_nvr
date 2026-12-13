"""Interactive initialization and unprivileged background workers."""
from __future__ import annotations
import argparse
import contextlib
import getpass
import logging
from .config_reconcile import ReconcileError
import os
import signal
import sys
import time
import pwd
from pathlib import Path
from . import archive,database,jobs,security,workers,activity_rpc,controller
from .config import load
from .export_service import run_one,cleanup_stale_temporary

def _initialize(config, credentials: tuple[str,str] | None) -> str | None:
    from . import sql_dialect as sql
    with contextlib.closing(database.open_db(database.target(config))) as db:
        sql.begin_write(db,'authorization')
        try:
            if db.execute('SELECT 1 FROM users LIMIT 1').fetchone() or db.execute('SELECT 1 FROM system_settings LIMIT 1').fetchone():
                raise RuntimeError('database already initialized; refusing to overwrite')
            db.executemany('INSERT INTO system_settings(`key`,value) VALUES (?,?)',[
                ('recording_transport','rtsp-only'),('minimum_free',str(config.minimum_free)),('free_buffer',str(config.free_buffer))])
            db.commit()
        except BaseException:db.rollback();raise
        if credentials is not None:
            security.complete_console_setup(db,*credentials);return None
        return security.issue_setup_token(db)


def initialize(config, username: str, password: str) -> None:
    _initialize(config,(username,password))

def initialize_setup(config) -> str:
    return _initialize(config,None)

def validate_database(config, *, rtsp_only: bool=False) -> None:
    """Validate the existing native database before a same-schema update."""
    # Accept only the native schema revision; never guess a DDL migration.
    from . import mariadb_snapshot
    with contextlib.closing(mariadb_snapshot.open_native(config)) as conn:
        schema=mariadb_snapshot.schema_for(conn)
        from .native_schema import statements
        if set(schema)!={name for name,_ in statements()}:raise RuntimeError('MariaDB schema inventory mismatch')
    with contextlib.closing(database.open_db(database.target(config))) as db:
        from .native_schema import SCHEMA_REVISION
        if db.execute('SELECT id,revision FROM schema_revision').fetchall()!=[(1,SCHEMA_REVISION)]:raise RuntimeError('unsupported MariaDB schema version')
        if db.execute('SELECT name FROM sunhill_runtime_locks ORDER BY name').fetchall()!=[(name,) for name in ('archive','authorization','backup','export')]:raise RuntimeError('invalid MariaDB runtime locks')
        row=db.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1').fetchone()
        if row is None or row[0]<db.execute('SELECT COALESCE(MAX(id),0) FROM recordings').fetchone()[0]:raise RuntimeError('invalid recording sequence')
        database.mark_rtsp(db)
    return

def verify_rtsp_recorders(db, *, probe):
    """Verify enabled recording cameras have video."""
    from concurrent.futures import ThreadPoolExecutor
    rows=db.execute("SELECT c.slug FROM cameras c JOIN camera_details d ON d.camera_id=c.id WHERE c.enabled=1 AND d.record_mode='rtsp' ORDER BY c.slug").fetchall()
    slugs=[row[0] for row in rows]
    with ThreadPoolExecutor(max_workers=4) as pool:
        failed=[slug for slug,ok in zip(slugs,pool.map(probe,slugs)) if not ok]
    if failed:raise RuntimeError('Brak działającego RTSP dla kamer: '+', '.join(failed))
    return len(slugs)

def sleep_interruptibly(interval: float, stopping: list[bool], *, monotonic=time.monotonic, sleep=time.sleep) -> None:
    """Keep timer workers responsive to SIGTERM while waiting between cycles."""
    deadline=monotonic()+interval
    while not stopping[0]:
        remaining=deadline-monotonic()
        if remaining<=0:return
        sleep(min(1.0,remaining))

def export_loop(config, *, interval: float=3.0, once: bool=False) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from . import auxiliary_budget,auxiliary_slots,export_reservations
    from .storage import space_for
    stopping=[False]
    next_cleanup=0.0
    next_reservation_cleanup=0.0
    def stop(signum,frame):stopping[0]=True
    if not once:
        signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)

    def run_slot(limit):
        # Each thread owns its connection, mount verification and job lease.
        with contextlib.closing(database.open_db(database.target(config))) as db:
            if stopping[0] or not workers.writes_permitted():return None
            minimum,_=workers.storage_limits(db,config)
            try:guard=workers.storage_guard(db,config.archive)
            except (OSError,ValueError,RuntimeError):
                if once:raise
                return None
            if not guard():return None
            budget=auxiliary_budget.current(config,db)
            live_limit=min(limit,budget.export)
            if not live_limit:return None
            limits=[minimum,0.0]
            def should_yield():
                if stopping[0] or not workers.writes_permitted():return True
                now=time.monotonic()
                if now>=limits[1]:
                    limits[:]=[workers.storage_limits(db,config)[0],now+2]
                return space_for(config.archive).free_for_service<=limits[0]
            with auxiliary_slots.acquire(config.database.parent,'export',1,auxiliary_slots.capacity(budget)) as admitted:
                if not admitted:return None
                return run_one(db,config.archive,config.exports,archive_lock=config.archive_lock,
                               minimum_free=minimum,mount_guard=guard,max_running=live_limit,
                               should_yield=should_yield,encoder_threads=max(1,min(4,auxiliary_budget.sample().cpus//(2*live_limit))))

    def cleanup(db):
        export_reservations.expire_leases(db)
        export_reservations.cleanup_pending(db)
        cleanup_stale_temporary(db,config.exports,active=lambda path:activity_rpc.query(config.activity_socket,'exports',[str(path.relative_to(config.exports))])[0])

    if once:
        if workers.writes_permitted() and run_slot(1) is None:
            with contextlib.closing(database.open_db(database.target(config))) as db:
                if workers.writes_permitted():cleanup(db)
        return
    # Poll admission while encoders run; a finished slot need not wait for
    # another long export. The persistent DB lock enforces the global cap.
    with ThreadPoolExecutor(max_workers=2,thread_name_prefix='sunhill-export') as pool:
        active=set()
        try:
            while not stopping[0]:
                for task in tuple(active):
                    if not task.done():continue
                    active.remove(task)
                    try:task.result()
                    except Exception as error:
                        # One broken job/session must not stop another encoder.
                        # Uncertain DB outcomes remain for lease reconciliation.
                        logging.warning('Export worker will reconcile on next cycle: %s',type(error).__name__)
                if workers.writes_permitted():
                    try:
                        with contextlib.closing(database.open_db(database.target(config))) as db:
                            limit=auxiliary_budget.current(config,db).export
                            if time.monotonic()>=next_reservation_cleanup:
                                # Expired jobs otherwise remain active while the
                                # low-space policy prevents any new claims.
                                if not active:export_reservations.expire_leases(db)
                                export_reservations.cleanup_pending(db)
                                next_reservation_cleanup=time.monotonic()+60
                            ready=db.execute("SELECT 1 FROM export_jobs WHERE status='queued' OR (status='running' AND lease_until<=?) LIMIT 1",(int(time.time()),)).fetchone()
                            if ready and limit>len(active):
                                for _ in range(limit-len(active)):active.add(pool.submit(run_slot,limit))
                            elif not ready and not active and time.monotonic()>=next_cleanup:
                                cleanup(db);next_cleanup=time.monotonic()+3600
                    except database.DB_ERRORS as error:
                        if not database.is_transient(error):raise
                        logging.warning('Export scheduler database busy; retrying: %s',type(error).__name__)
                    except OSError:
                        logging.warning('Export scheduler storage unavailable; retrying')
                sleep_interruptibly(interval,stopping)
        finally:
            # Even a fatal scheduler exception asks encoders to relinquish
            # their leases before joining the pool.
            stopping[0]=True
            for task in active:
                try:task.result()
                except Exception:logging.warning('Export worker stopped with an error')

def periodic(config, action, interval: float, *, once: bool=False, cancellable: bool=False) -> None:
    stopping=[False]
    def stop(signum,frame):stopping[0]=True
    if not once:
        signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    while not stopping[0]:
        # Do not deliver external notifications, adjust camera clocks or mutate
        # index/preview state before the candidate release is committed.
        if not workers.writes_permitted():
            if once:return
            sleep_interruptibly(1,stopping);continue
        try:
            with contextlib.closing(database.open_db(database.target(config))) as db:
                if cancellable:action(config,db,should_stop=lambda:stopping[0])
                else:action(config,db)
        except workers.retention.RetentionBusy:
            # A competing archive operation is normal; retry on the next tick.
            if once:raise
        except Exception as error:
            logging.exception('Sunhill worker error')
            if once:raise
        if once:return
        sleep_interruptibly(interval,stopping)

def recorder_loop(config, *, once: bool=False) -> None:
    if not once:
        return mariadb_recorder_loop(config)
    worker=workers.recorder_supervisor(config)
    restored_process_faults=False
    from .recording_settings import segment_seconds
    from .deferred_index import DeferredIndex
    duration=300
    snapshot=None
    deferred=None
    stopping=[False]
    def stop(signum,frame):stopping[0]=True
    if not once:
        signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
        deferred=DeferredIndex(config)
    try:
        while not stopping[0]:
            if not workers.writes_permitted():
                snapshot=None
                worker.stop_all()
                if once:return
                sleep_interruptibly(1,stopping);continue
            try:
                with contextlib.closing(database.open_db(database.target(config),250)) as db:
                    # Control/health operations must not wait ten seconds per
                    # write. Immediate indexing runs on its own connection.

                    guard=workers.storage_guard(db,config.archive)
                    if not guard():raise workers.WorkerError('archive unavailable')
                    configured=workers.selected_recorders(db)
                    if not restored_process_faults:
                        try:
                            worker.process_failures.update(name.split(':',1)[1] for (name,) in db.execute("SELECT name FROM system_health WHERE SUBSTR(name,1,17)='recorder_process:' AND state='recording_process_error'") if name.split(':',1)[1] in configured)
                            restored_process_faults=True
                        except database.DB_ERRORS as error:
                            logging.warning('Sunhill recorder health restore error: %s',error)
                    cameras=configured if workers.recording_space_available(db,config) else set()
                    try:duration=segment_seconds(db)
                    except database.DB_ERRORS as error:
                        logging.warning('Sunhill recording settings read error: %s',error)
                    # Cache only validated configuration and mount identity.
                    # Old configuration is never used across maintenance.
                    try:minimum=workers.recording_minimum_free(db,config)
                    except (AttributeError,*database.DB_ERRORS):minimum=None
                    snapshot=(set(configured),duration,guard,minimum)
                    worker.tick(cameras,time.time(),configured_cameras=configured,segment_seconds=duration,mount_check=guard,
                                on_published=deferred.submit if deferred else lambda path,signature,inspection:archive.index_published(db,config.archive,path,config.timezone,signature,inspection,mount_check=guard))
                    try:
                        workers.update_recorder_faults(db,worker.corrupt_cameras,blocked=worker.blocked_cameras,
                                                       staging=worker.preparation_failures,process=worker.process_failures if restored_process_faults else None,notification_blocked=worker.notification_blocked_cameras)
                        workers.update_recorder_audio(db,worker.audio_observations)
                        worker.audio_observations.clear()
                        workers.update_recorder_notifications(db,worker.notification_observations)
                        worker.notification_observations.clear()
                    except (*database.DB_ERRORS,ValueError) as error:
                        logging.warning('Sunhill recorder health error: %s',error)
            except database.DB_ERRORS as error:
                logging.warning('Recorder database unavailable: %s',error)
                if once:raise
                if snapshot is not None:
                    configured,duration,guard,minimum=snapshot
                    try:
                        if not guard():raise workers.WorkerError('archive unavailable')
                        # Recheck real space, not a cached free-space reading.
                        if minimum is None:raise workers.WorkerError('no validated recording limit')
                        free=workers.space_for(config.archive).free_for_service
                        if type(free) is not int or free<0:raise workers.WorkerError('invalid free space')
                        worker.tick(configured if free>=minimum else set(),time.time(),configured_cameras=configured,
                                    segment_seconds=duration,mount_check=guard,on_published=deferred.submit)
                    except Exception:
                        logging.exception('Recorder storage/supervisor failure during database outage')
                        snapshot=None;worker.stop_all()
            except Exception:
                logging.exception('Sunhill recorder error')
                snapshot=None;worker.stop_all()
                if once:raise
            if once:return
            sleep_interruptibly(5,stopping)
    finally:
        try:worker.stop_all()
        finally:
            if deferred:deferred.close()


def mariadb_recorder_loop(config):
    """The supervisor ticks independently of DB connections and DB timeouts."""
    from .recorder_control import RecorderControl
    from .deferred_index import DeferredIndex
    from .storage_paths import guard_for_location
    worker=workers.recorder_supervisor(config,probe_workers=4)
    stopping=[False]
    def stop(signum,frame):stopping[0]=True
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    control=RecorderControl(config);deferred=DeferredIndex(config)
    guard=None;location=None;failed_generation=-1;restored=False
    try:
        while not stopping[0]:
            if not workers.writes_permitted():
                control.pause();worker.stop_all();guard=None;restored=False
                sleep_interruptibly(1,stopping);continue
            control.resume()
            snapshot,generation,faults=control.current()
            if snapshot is None:
                worker.stop_all();guard=None
            else:
                try:
                    # A lost or changed mount invalidates this generation. Do
                    # not enroll a new mount merely because an old cache exists.
                    if generation<=failed_generation:raise workers.WorkerError('waiting for revalidated storage configuration')
                    if guard is None or location!=snapshot.location:
                        location=snapshot.location;guard=guard_for_location(config.archive,location)
                    if not guard():raise workers.WorkerError('archive unavailable')
                    if not restored and faults is not None:
                        worker.process_failures.update(faults);restored=True
                    free=workers.space_for(config.archive).free_for_service
                    if type(free) is not int or free<0:raise workers.WorkerError('invalid free space')
                    configured=set(snapshot.cameras)
                    worker.tick(configured if free>=snapshot.minimum else set(),time.time(),configured_cameras=configured,
                                segment_seconds=snapshot.duration,mount_check=guard,on_published=deferred.submit)
                    control.observations(worker,process_known=restored)
                except Exception:
                    logging.exception('Recorder storage/supervisor failure')
                    failed_generation=generation;guard=None;worker.stop_all()
            sleep_interruptibly(5,stopping)
    finally:
        try:worker.stop_all()
        finally:worker.close();control.close();deferred.close()


def control_rtsp_once(config, service_user: str='sunhill') -> None:
    account=pwd.getpwnam(service_user)

    with contextlib.closing(database.open_readonly(database.target(config))) as db:
        database.require_recording_modes(db)
        from . import web_capacity
        web_capacity.reconcile(db)
        web_capacity.reconcile(db,marker=web_capacity.MEDIA_MARKER,media=True)
        controller.reconcile_gateway(db,config.control_state,account.pw_gid)


def main(argv=None) -> int:
    parser=argparse.ArgumentParser(prog='sunhill-nvr')
    parser.add_argument('--config',default='/opt/sunhill-nvr/config/config.json')
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('init')
    sub.add_parser('init-setup')
    sub.add_parser('complete-setup',help='Finish initial setup on an existing empty database')
    sub.add_parser('renew-setup')
    migration=sub.add_parser('validate-schema');migration.add_argument('--rtsp-only',action='store_true')
    worker=sub.add_parser('export-worker');worker.add_argument('--once',action='store_true')
    backup_worker=sub.add_parser('backup-worker');backup_worker.add_argument('--once',action='store_true')
    index=sub.add_parser('index-worker');index.add_argument('--once',action='store_true')
    health=sub.add_parser('health-worker');health.add_argument('--once',action='store_true')
    clock=sub.add_parser('clock-worker');clock.add_argument('--once',action='store_true')
    stream=sub.add_parser('stream-health-worker');stream.add_argument('--once',action='store_true')
    recorder=sub.add_parser('recorder-worker');recorder.add_argument('--once',action='store_true')
    retention=sub.add_parser('retention-worker');retention.add_argument('--once',action='store_true');retention.add_argument('--apply',action='store_true')
    preview=sub.add_parser('retention-preview-worker');preview.add_argument('--once',action='store_true')
    enroll=sub.add_parser('enroll-storage');enroll.add_argument('--allow-rootfs',action='store_true')
    sub.add_parser('activity-helper')
    sub.add_parser('control-rtsp-once')
    sub.add_parser('verify-rtsp-recorders',help='Decode one actual frame from every enabled recording camera; no configuration changes')
    sub.add_parser('check-storage')
    sub.add_parser('prepare-storage')
    firmware=sub.add_parser('camera-firmware',help='Local administrator: ONVIF firmware upload with explicit vendor identity and SHA-256')
    firmware.add_argument('camera_id',type=int);firmware.add_argument('file',type=Path);firmware.add_argument('--sha256',required=True);firmware.add_argument('--manufacturer',required=True);firmware.add_argument('--model',required=True);firmware.add_argument('--hardware',required=True);firmware.add_argument('--confirm',action='store_true');firmware.add_argument('--expected-version',help='Exact target firmware version for read-only verification after upload')
    args=parser.parse_args(argv)
    config=load(Path(args.config))
    if args.command in ('init','complete-setup'):
        name=input('Nazwa administratora: ').strip()
        password=getpass.getpass(f'Hasło administratora (min. {security.MIN_PASSWORD_LENGTH} znaków): ')
        confirmation=getpass.getpass('Powtórz hasło: ')
        if password!=confirmation:raise security.PasswordValidationError('Hasła nie są identyczne.')
        if args.command=='init':initialize(config,name,password)
        else:

            with contextlib.closing(database.open_db(database.target(config))) as db:security.complete_console_setup(db,name,password)
        return 0
    if args.command=='init-setup':
        print(initialize_setup(config));return 0
    if args.command=='renew-setup':
        with contextlib.closing(database.open_db(database.target(config))) as db:print(security.issue_setup_token(db))
        return 0
    if args.command=='validate-schema':
        try:import cryptography,paramiko
        except ImportError:raise RuntimeError('Install python3-cryptography and python3-paramiko before updating') from None
        validate_database(config,rtsp_only=args.rtsp_only);return 0
    if args.command=='verify-rtsp-recorders':
        from . import stream_health
        with contextlib.closing(database.open_db(database.target(config))) as db:
            verify_rtsp_recorders(db,probe=stream_health.probe)
        return 0
    if args.command=='camera-firmware':
        from . import camera_firmware,limits
        if os.geteuid()!=0 or not args.confirm:raise ValueError('Wymagany lokalny root i --confirm')
        if not workers.writes_permitted():raise ValueError('Trwa konserwacja NVR')
        if args.expected_version is not None and (not 1<=len(args.expected_version)<=256 or any(ord(c)<32 for c in args.expected_version)):raise ValueError("Nieprawidłowa oczekiwana wersja")
        data=camera_firmware.image(args.file,args.sha256)
        expected={'Manufacturer':args.manufacturer,'Model':args.model,'HardwareId':args.hardware}
        with limits.slot(config.archive_lock.parent,'camera-firmware',count=1):
            with contextlib.closing(database.open_db(database.target(config))) as db:
                row=db.execute('SELECT d.main_url,d.onvif_url,d.onvif_username,d.onvif_password,d.onvif_auth FROM camera_details d JOIN cameras c ON c.id=d.camera_id WHERE c.id=? AND c.enabled=1',(args.camera_id,)).fetchone()
                if not row:raise ValueError('Kamera nieaktywna lub nie istnieje')
                with db:db.execute('INSERT INTO audit_log(created_at,user_id,action,object_type,object_id) VALUES(?,NULL,?,?,?)',(int(time.time()),'camera.firmware.request','camera',str(args.camera_id)))
                try:camera_firmware.upload(row,data,expected)
                except camera_firmware.FirmwareError:
                    with db:db.execute('INSERT INTO audit_log(created_at,user_id,action,object_type,object_id) VALUES(?,NULL,?,?,?)',(int(time.time()),'camera.firmware.unconfirmed','camera',str(args.camera_id)))
                    raise
                with db:db.execute('INSERT INTO audit_log(created_at,user_id,action,object_type,object_id) VALUES(?,NULL,?,?,?)',(int(time.time()),'camera.firmware.uploaded','camera',str(args.camera_id)))
                if args.expected_version:
                    verified=camera_firmware.verify_installed(row,expected,args.expected_version)
                    with db:db.execute('INSERT INTO audit_log(created_at,user_id,action,object_type,object_id) VALUES(?,NULL,?,?,?)',(int(time.time()),'camera.firmware.version_verified' if verified else 'camera.firmware.version_unconfirmed','camera',str(args.camera_id)))
                    if not verified:print('Upload potwierdzony; oczekiwana wersja niepotwierdzona. Nie ponawiaj aktualizacji.');return 2
                    print('Potwierdzona wersja firmware: '+verified['FirmwareVersion']);return 0
        print('Kamera potwierdziła upload. Sprawdź wersję firmware po restarcie; nie ponawiaj automatycznie.');return 0
    if args.command=='export-worker':export_loop(config,once=args.once);return 0
    if args.command=='backup-worker':
        from . import backup
        backup.loop(config,once=args.once);return 0
    if args.command=='index-worker':
        next_full=[0.0];next_recent=[0.0]
        from . import index_control
        recent_dates=index_control.RecentDates()
        def index_action(cfg,db,*,should_stop):
            with workers.retention.exclusive_worker_lock(cfg.archive_lock.with_name('index-worker.lock')):
                full=time.monotonic()>=next_full[0]
                state=index_control.read(db)
                if state['state'] in ('queued','running') or (full and state['state']!='paused'):
                    result=index_control.run(cfg,db,automatic=full,should_stop=should_stop)
                    if result is not None and not result.interrupted and full and not any(index_control.read(db).get(k) for k in ('camera','start','end')):
                        next_full[0]=time.monotonic()+(6*3600 if index_control.read(db)['state']=='done' else index_control.RECENT_INTERVAL)
                        next_recent[0]=time.monotonic()+index_control.RECENT_INTERVAL
                elif args.once or time.monotonic()>=next_recent[0]:
                    index_control.recent_scan(cfg,db,recent_dates,should_stop=should_stop)
                    next_recent[0]=time.monotonic()+index_control.RECENT_INTERVAL
        periodic(config,index_action,60,once=args.once,cancellable=True);return 0
    if args.command=='health-worker':
        if args.once:periodic(config,workers.health_once,60,once=True);return 0
        import threading
        from . import camera_events,object_analytics
        stop=threading.Event();threads=[threading.Thread(target=worker.supervise,args=(config,stop),daemon=True) for worker in (camera_events,object_analytics)]
        for thread in threads:thread.start()
        try:periodic(config,workers.health_once,60)
        finally:
            stop.set()
            for thread in threads:thread.join(timeout=6)
        return 0
    if args.command=='clock-worker':periodic(config,workers.clocks_once,900,once=args.once,cancellable=True);return 0
    if args.command=='stream-health-worker':periodic(config,workers.streams_once,300,once=args.once,cancellable=True);return 0
    if args.command=='recorder-worker':recorder_loop(config,once=args.once);return 0
    if args.command=='retention-worker':
        if args.apply and not args.once:
            from .rotation_preparation import RotationPreparation
            with RotationPreparation() as preparation:
                periodic(config,lambda c,d:workers.retention_once(c,d,preview=False,preparation=preparation),workers.retention.ROTATION_INTERVAL)
        else:periodic(config,lambda c,d:workers.retention_once(c,d,preview=not args.apply),workers.retention.ROTATION_INTERVAL if args.apply else 60,once=args.once)
        return 0
    if args.command=='retention-preview-worker':periodic(config,workers.retention_preview_once,10,once=args.once);return 0
    if args.command=='enroll-storage':
        from .storage_paths import remember_location
        with contextlib.closing(database.open_db(database.target(config))) as db:remember_location(db,config.archive,allow_rootfs=args.allow_rootfs)
        return 0
    if args.command=='activity-helper':
        account=pwd.getpwnam('sunhill')
        activity_rpc.serve(config.activity_socket,allowed_uid=account.pw_uid,socket_gid=account.pw_gid,archive=config.archive,staging=config.staging,exports=config.exports)
        return 0
    if args.command=='prepare-storage':
        from .storage_paths import prepare
        account=pwd.getpwnam('sunhill')
        if os.geteuid()!=0:raise ValueError('storage preparation requires root')
        try:
            with contextlib.closing(database.open_readonly(database.target(config))) as db:
                prepare(db,config,account.pw_uid,account.pw_gid)
        except (OSError,ValueError,RuntimeError,*database.DB_ERRORS) as exc:
            logging.warning('Storage preparation unavailable: %s',exc)
        return 0
    if args.command=='control-rtsp-once':control_rtsp_once(config);return 0
    if args.command=='check-storage':

        with contextlib.closing(database.open_readonly(database.target(config))) as db:
            if not workers.storage_guard(db,config.archive)():raise workers.WorkerError('archive storage unavailable')
            if not workers.recording_space_available(db,config):raise workers.WorkerError('recording reserve reached')
        return 0
    return 2

if __name__=='__main__':
    try:raise SystemExit(main())
    except (ValueError,OSError,RuntimeError) as error:
        logging.error('Sunhill command failed: %s',type(error).__name__)
        if isinstance(error,security.PasswordValidationError):
            logging.error('%s',error)
        elif isinstance(error,(controller.ControllerError,ReconcileError)):
            logging.error('Controller: %s',error)
        raise SystemExit(1)
