"""Durable administrator requests with a single checkpoint coordinator."""
from __future__ import annotations
from datetime import date,timedelta
import json
import logging
import secrets
import time
from . import sql_dialect as sql

KEY='archive_index_status'
RECENT_INTERVAL=300
WIDE_INTERVAL=1800


class RecentDates:
    """Live publication is event driven; scan today's files frequently and
    retain a slower sweep of older recent directories for external imports."""
    def __init__(self):self.next_wide=0.0

    def select(self,zone,*,now=None,monotonic=None):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now=time.time() if now is None else now
        monotonic=time.monotonic() if monotonic is None else monotonic
        today=datetime.fromtimestamp(now,ZoneInfo(zone)).date()
        wide=monotonic>=self.next_wide
        return {today+timedelta(days=n) for n in ((-2,-1,0,1) if wide else (0,1))},wide

    def complete(self,wide,*,monotonic=None):
        if wide:self.next_wide=(time.monotonic() if monotonic is None else monotonic)+WIDE_INTERVAL


def recent_scan(config,db,schedule,*,should_stop):
    from . import workers
    dates,wide=schedule.select(config.timezone)
    result=workers.index_once(config,db,full=False,dates=dates,should_stop=should_stop)
    if not (result.interrupted or result.failed or result.skipped or result.empty_deferred):schedule.complete(wide)
    return result



def read(db):
    row=db.execute('SELECT value FROM system_settings WHERE `key`=?',(KEY,)).fetchone()
    return json.loads(row[0]) if row else {'state':'idle'}


def save(db,value):
    sql.settings_set(db,KEY,json.dumps(value,separators=(',',':')))


def scope(db,camera,start,end):
    if camera is not None and (not isinstance(camera,str) or not db.execute('SELECT 1 FROM cameras WHERE slug=?',(camera,)).fetchone()):raise ValueError('invalid camera')
    if start is None and end is None:return None
    if not isinstance(start,str) or not isinstance(end,str):raise ValueError('invalid dates')
    a,b=date.fromisoformat(start),date.fromisoformat(end)
    if a.isoformat()!=start or b.isoformat()!=end or not 0<=(b-a).days<=3660:raise ValueError('invalid dates')
    return {a+timedelta(days=i) for i in range((b-a).days+1)}


def request(db,camera=None,start=None,end=None):
    scope(db,camera,start,end)
    current=read(db)
    if current['state'] in ('queued','running'):return current
    if current.get('plan_version')==1 and all(current.get(k)==v for k,v in (('camera',camera),('start',start),('end',end))):
        if current['state']=='paused' or (current['state']=='error' and current.get('unit_errors')):
            if current['state']=='error':
                current['pending_units'].extend(item['unit'] for item in current['unit_errors'])
                current['unit_errors']=[]
                for status in current.get('camera_progress',{}).values():status['failed']=0
            current.update(state='queued',updated=int(time.time()));save(db,current);return current
    value={'id':secrets.token_hex(16),'state':'queued','camera':camera,'start':start,'end':end,'updated':int(time.time())}
    save(db,value)
    return value


def pause(db):
    value=read(db)
    if value['state'] in ('queued','running'):
        value.update(state='paused',updated=int(time.time()))
        save(db,value)
    return value


def update(db,job_id,**fields):
    with db:
        sql.begin_write(db,'authorization')
        value=read(db)
        if value.get('id')!=job_id or value['state'] not in ('queued','running'):return False
        value.update(fields,updated=int(time.time()))
        save(db,value)
    return True



class StopPoll:
    """Bound DB status reads; shutdown/maintenance are still checked every time."""
    def __init__(self,read_state,job_id,external_stop,*,monotonic=time.monotonic):
        self.read_state=read_state;self.job_id=job_id;self.external_stop=external_stop
        self.monotonic=monotonic;self.next_poll=float('-inf');self.stopped=False

    def __call__(self,*,force=False):
        if self.stopped or self.external_stop():return True
        now=self.monotonic()
        if force or now>=self.next_poll:
            state=self.read_state()
            self.stopped=state.get('id')!=self.job_id or state['state']!='running'
            self.next_poll=self.monotonic()+0.25
        return self.stopped

COUNTERS=('scanned','accepted','unchanged','failed','skipped','removed','empty_removed','empty_deferred')


def totals(base,report=None):
    return {k:int(base.get(k,0))+(getattr(report,k) if report is not None else 0) for k in COUNTERS}


def select_units(pending, limit, attempted=()):
    """One camera per dispatch, no retry of a deferred unit in this pass."""
    seen=set();attempted=set(attempted);selected=[]
    for unit in pending:
        slug,day=unit
        if slug in seen or tuple(unit) in attempted:continue
        selected.append(list(unit));seen.add(slug)
        if len(selected)>=limit:break
    return selected


def parallel_units(config, units, ident, marker, *, stop, progress):
    """Workers own their connections; only the coordinator writes checkpoint.

    Yield completed units immediately. Cancellation joins all workers; an
    uncheckpointed unit is safely replayed, never presumed complete.
    """
    import contextlib
    import threading
    from concurrent.futures import ThreadPoolExecutor,wait,FIRST_COMPLETED
    from . import database,workers
    from .rotation_metadata import storage_token
    cancelled=threading.Event();lock=threading.Lock();reports={}
    def run_unit(unit):
        slug,day=unit
        with contextlib.closing(database.open_db(database.target(config))) as connection:
            local_stop=StopPoll(lambda:read(connection),ident,lambda:cancelled.is_set() or not workers.writes_permitted())
            if storage_token(config.archive,workers.identify(config.archive))!=marker:
                raise RuntimeError('archive changed before historical unit')
            def report(value):
                with lock:reports[tuple(unit)]=value
            return workers.index_once(config,connection,camera=slug,dates={date.fromisoformat(day)},
                should_stop=local_stop,progress=report,probe_workers=1)
    with ThreadPoolExecutor(max_workers=len(units),thread_name_prefix='historical-index') as pool:
        tasks={pool.submit(run_unit,unit):unit for unit in units}
        try:
            while tasks:
                if stop():cancelled.set();return
                done,_=wait(tasks,timeout=.25,return_when=FIRST_COMPLETED)
                if done:
                    for future in sorted(done,key=lambda f:units.index(tasks[f])):
                        unit=tasks.pop(future)
                        with lock:reports.pop(tuple(unit),None)
                        try:result=future.result();error=None
                        except Exception as exc:result=None;error=exc
                        yield unit,result,error
                with lock:current=dict(reports)
                progress(list(tasks.values()),current)
        finally:
            cancelled.set()
            for future in tasks:future.cancel()


def run(config,db,*,automatic,should_stop):
    from . import workers, retention, database, archive
    from .rotation import archive_directories
    from .rotation_metadata import storage_token
    with db:
        sql.begin_write(db,'authorization')
        job=read(db)
        if job['state'] not in ('queued','running'):
            if not automatic or job['state']=='paused':return None
            job=request(db)
    ident=job['id']
    full=not any(job.get(k) for k in ('camera','start','end'))
    guard=workers.storage_guard(db,config.archive)
    marker=storage_token(config.archive,workers.identify(config.archive))
    dates=scope(db,job.get('camera'),job.get('start'),job.get('end'))
    if job.get('plan_version')!=1 or job.get('storage')!=marker:
        if full:workers.mark_index_coverage(db,config,ready=False)
        workers.ensure_camera_directories(db,config.archive,guard)
        pending,empty=archive_directories(config.archive,camera=job.get('camera'),dates=dates)
        if not guard():raise RuntimeError('archive changed during index planning')
        pending=[list(unit) for unit in pending]
        job.update(plan_version=1,storage=marker,pending_units=pending,completed_units=[],empty_dirs=empty,
                   unit_errors=[],committed_counts=totals({}),camera_progress={},started=int(time.time()))
    pending=list(job['pending_units']);completed=list(job['completed_units']);empty=list(job.get('empty_dirs',[]))
    failures=list(job.get('unit_errors',[]));base=totals(job.get('committed_counts',{}));by_camera=dict(job.get('camera_progress',{}))
    def checkpoint(**fields):
        return update(db,ident,plan_version=1,storage=marker,pending_units=pending,completed_units=completed,
                      empty_dirs=empty,unit_errors=failures,committed_counts=base,camera_progress=by_camera,
                      units_total=len(pending)+len(completed)+len(failures),units_done=len(completed),
                      started=job['started'],**fields)
    if not checkpoint(state='running',error=None,**base):return None
    stop=StopPoll(lambda:read(db),ident,lambda:should_stop() or not workers.writes_permitted())
    next_recent=time.monotonic()+RECENT_INTERVAL;next_progress=0.0
    recent_dates=RecentDates()
    def recent():
        nonlocal next_recent
        if time.monotonic()>=next_recent and not stop(force=True):
            try:recent_scan(config,db,recent_dates,should_stop=stop)
            except retention.RetentionBusy:logging.info('Sunhill recent index deferred by archive contention')
            except Exception as exc:
                if database.is_transient(exc):raise
                logging.exception('Sunhill recent index error')
            next_recent=time.monotonic()+RECENT_INTERVAL
    def progress(report):
        nonlocal next_progress
        if time.monotonic()>=next_progress:
            if not update(db,ident,**totals(base,report)):stop.stopped=True;return
            next_progress=time.monotonic()+1.0
        recent()
    # One date per camera before the next date. Commit each unit independently;
    # the current unit may replay after a crash, but earlier units never do.
    attempted=set();consecutive_busy=0
    from .auxiliary_budget import historical_workers,sample
    native=isinstance(db,database.Connection) and database.is_mariadb_target(getattr(config,'mariadb',None))
    while pending and not stop():
        width=historical_workers(sample()) if native else 1
        if native:
            from .storage import space_for
            minimum,_=workers.storage_limits(db,config)
            if space_for(config.archive).free_for_service<minimum:width=1
        units=select_units(pending,width,attempted)
        if not units:break
        attempted.update(map(tuple,units))
        if not guard():raise RuntimeError('archive changed during index job')
        slug,day=units[0]
        if not update(db,ident,current_camera=slug,current_day=day,current_units=units,worker_count=len(units),error=None):return None
        next_progress=0.0
        def parallel_progress(active,reports):
            nonlocal next_progress
            if time.monotonic()<next_progress:return
            aggregate=dict(base)
            for report in reports.values():aggregate=totals(aggregate,report)
            if not update(db,ident,current_units=active,**aggregate):stop.stopped=True
            next_progress=time.monotonic()+1.0
        def single():
            try:
                extra={'probe_workers':1} if native and width==1 else {}
                result=workers.index_once(config,db,camera=slug,dates={date.fromisoformat(day)},should_stop=stop,progress=progress,**extra)
            except Exception as exc:yield units[0],None,exc
            else:yield units[0],result,None
        import contextlib
        outcomes=parallel_units(config,units,ident,marker,stop=stop,progress=parallel_progress) if len(units)>1 else single()
        with contextlib.closing(outcomes):
            for unit,result,error in outcomes:
                slug,day=unit
                if stop() or (result is not None and result.interrupted):return archive.ScanReport(**base,interrupted=True)
                if isinstance(error,archive.RecentHistory):
                    # Retry only this day on the next pass. Other cameras and
                    # days still make progress, with no spin on a growing file.
                    pending.remove(unit);pending.append(unit)
                    if not checkpoint(**base):return None
                    continue
                if isinstance(error,retention.RetentionBusy):
                    pending.remove(unit);pending.append(unit);consecutive_busy+=1
                    if not checkpoint(error='RetentionBusy',**base):return None
                    continue
                if error is not None:
                    if database.is_transient(error):raise error
                    logging.error('Sunhill historical index unit failed: %s %s (%s)',slug,day,type(error).__name__)
                    failures.append({'unit':unit,'error':type(error).__name__})
                consecutive_busy=0
                if result is not None:
                    if result.failed or result.skipped or result.empty_deferred:
                        failures.append({'unit':unit,'error':'IncompleteScan','counts':totals({},result)})
                    else:
                        base=totals(base,result);completed.append(unit)
                pending.remove(unit)
                status=dict(by_camera.get(slug,{'done':0,'failed':0}))
                field='done' if result is not None and not (result.failed or result.skipped or result.empty_deferred) else 'failed'
                status[field]+=1;by_camera[slug]=status
                if not checkpoint(error=None,**base):return None
                try:workers.cleanup_archive_directory(config,db,slug+'/'+day.replace('-','/'))
                except (OSError,RuntimeError):logging.warning('Historical empty directory cleanup deferred')
        if consecutive_busy>=3:break
        recent()
    if stop():return archive.ScanReport(**base,interrupted=True)
    if pending:
        checkpoint(current_units=[],worker_count=0,**base)
        return archive.ScanReport(**base,interrupted=True)
    # Clean empty year/month directories found during planning, one lock per
    # directory; an interruption preserves the remaining maintenance entries.
    while empty and not stop():
        try:workers.cleanup_archive_directory(config,db,empty[0])
        except (OSError,RuntimeError):logging.warning('Historical empty directory cleanup deferred')
        empty.pop(0)
        if not checkpoint(**base):return None
    if stop():return archive.ScanReport(**base,interrupted=True)
    if failures:
        summary={k:base[k]+sum(item.get('counts',{}).get(k,0) for item in failures) for k in COUNTERS}
        checkpoint(state='error',error='IncompleteScan',finished=int(time.time()),**summary)
        return archive.ScanReport(**summary)
    if full:
        # Catch new date directories created during a long scan before declaring
        # completion. Existing days may still receive new live recordings, which
        # are indexed independently by the deferred publication worker.
        fresh,_=archive_directories(config.archive)
        known={tuple(unit) for unit in completed}
        pending.extend(list(unit) for unit in fresh if tuple(unit) not in known)
        if pending:
            checkpoint(**base);return archive.ScanReport(**base,interrupted=True)
        try:base['removed']+=workers.finalize_full_index(config,db,should_stop=stop)
        except retention.RetentionBusy:
            checkpoint(error='RetentionBusy',**base);return archive.ScanReport(**base,interrupted=True)
        if stop():return archive.ScanReport(**base,interrupted=True)
    checkpoint(state='done',error=None,finished=int(time.time()),current_camera=None,current_day=None,current_units=[],worker_count=0,**base)
    return archive.ScanReport(**base)
