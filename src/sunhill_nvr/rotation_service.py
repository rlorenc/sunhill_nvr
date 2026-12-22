"""Rotation history and asynchronous, non-destructive preview requests."""
from __future__ import annotations
from .mariadb_runtime import Connection

import json
import time

from . import health_service,retention,sql_dialect as sql


def record(db: Connection, state: str, *, before: int | None=None, after: int | None=None,
           files: int=0, protected_count: int=0, protected_bytes: int=0, now: int | None=None,
           history_state=None, update_health=True, critical=False) -> None:
    if state not in ('rotation_ok','rotation_blocked','rotation_error') or min(files,protected_count,protected_bytes)<0:
        raise ValueError('invalid rotation record')
    history_state=state if history_state is None else history_state
    if history_state not in (state,'rotation_progress','rotation_deferred'):raise ValueError('invalid history state')
    now=int(time.time()) if now is None else now
    with db:
        sql.begin_write(db,'authorization')
        last=db.execute('SELECT created,state,files_count,protected_count FROM rotation_history ORDER BY id DESC LIMIT 1').fetchone()
        # Repeated failures with no deletions get a periodic entry, not one per minute.
        if not last or files or (history_state,protected_count)!=(last[1],last[3]) or now<last[0] or now-last[0]>=900:
            db.execute('INSERT INTO rotation_history(created,state,before_bytes,after_bytes,files_count,protected_count,protected_bytes) VALUES(?,?,?,?,?,?,?)',
                       (now,history_state,before,after,files,protected_count,protected_bytes))
            cutoff=db.execute('SELECT id FROM rotation_history ORDER BY id DESC LIMIT 1 OFFSET 9999').fetchone()
            if cutoff:db.execute('DELETE FROM rotation_history WHERE id<?',(cutoff[0],))
        if update_health:health_service.rotation_state(db,state,now=now,critical_free=after if critical else None)


CYCLE_KEY='rotation_last_cycle_3_0_10'


def last_cycle(db):
    row=db.execute('SELECT value FROM system_settings WHERE `key`=?',(CYCLE_KEY,)).fetchone()
    try:
        data=json.loads(row[0]) if row else None
        return data if isinstance(data,dict) else None
    except (ValueError,TypeError,IndexError):return None


def incoming_bytes(previous, free, *, now=None):
    """Infer the net consumption since the previous completed cycle.

    Do not extrapolate stale or invalid measurements. This is a conservative
    reserve allowance for one poll, not a per-file deletion limit.
    """
    now=time.time() if now is None else now
    try:
        elapsed=now-previous['updated'];after=previous['after']
        if type(after) is not int or after<0 or not 1<=elapsed<=900:return 0
        observed=int(max(0,after-free)*min(1,retention.ROTATION_INTERVAL/elapsed))
        rate=previous.get('net_free_bps')
        if previous.get('sustained_depletion') and type(rate) is int and rate<0:
            observed=max(observed,-rate*retention.ROTATION_INTERVAL)
        return observed
    except (TypeError,KeyError,ValueError,OverflowError):return 0


def free_space_trend(previous, free, minimum, buffer, *, now):
    """Use actual free space across cycles, not the sum of unlink estimates.

    Reset on reserve changes, clock jumps or stale samples. Only flag sustained
    depletion below the configured reserve, with at least four observations.
    The estimated time is to the configured emergency cutoff, not a promise.
    """
    samples=[]
    if previous and previous.get('minimum')==minimum and previous.get('target')==minimum+buffer:
        old=previous.get('trend_samples',[])
        if isinstance(old,list):
            for point in old[-32:]:
                if (isinstance(point,list) and len(point)==2 and all(type(v) is int for v in point)
                    and 0<=point[1] and 0<now-point[0]<=600 and (not samples or point[0]>samples[-1][0])):
                    samples.append(point)
    samples.append([now,free]);samples=samples[-33:]
    elapsed=now-samples[0][0]
    net_bps=round((free-samples[0][1])/elapsed) if elapsed else None
    # Compare both halves of a window so a single early drop or a brief
    # concurrent writer does not turn positive recovery into an alarm.
    middle=samples[len(samples)//2]
    falling=(len(samples)>=4 and elapsed>=120 and free<minimum and
             free<samples[0][1] and free<middle[1] and middle[1]<samples[0][1])
    return samples,net_bps,falling


def describe_cycle(result,minimum,buffer,emergency,*,previous=None,now=None):
    now=int(time.time()) if now is None else int(now)
    net=result.after-result.before
    since=now
    if previous and previous.get('status') in ('deferred','blocked'):
        stamp=previous.get('deferred_since')
        if type(stamp) is int and 0<=stamp<=now:since=stamp
    samples,rate,falling=free_space_trend(previous,result.after,minimum,buffer,now=now)
    # Short contention above the emergency cutoff is not exhaustion. If
    # stalled below the configured reserve, escalate after four nominal polls.
    # A true shortage with no eligible candidates is immediately blocked.
    if result.reached_target:status='complete'
    elif net>0 and result.selected and result.after>=emergency:status='progress'
    elif (result.deferred and result.after>=emergency and
          (result.after>=minimum or (result.busy_count>0 and now-since<4*retention.ROTATION_INTERVAL))):status='deferred'
    else:status='blocked'
    if falling and status in ('progress','deferred'):status='blocked'
    return {'status':status,'trend_samples':samples,'net_free_bps':rate,'sustained_depletion':falling,
            'seconds_to_emergency':int(max(0,result.after-emergency)/-rate) if rate is not None and rate<0 and now-samples[0][0]>=120 else None,'updated':now,'deferred_since':since if status in ('deferred','blocked') and result.deferred else None,'before':result.before,'after':result.after,
            'minimum':minimum,'target':minimum+buffer,'goal':result.goal,'net':net,
            'files':len(result.selected),'protected':result.protected_count,'unknown_time':result.unknown_time_count,
            'unindexed':result.unindexed_count,'priority_indexed':result.indexed_count,'index_failed':result.index_failed_count,
            'busy':result.busy_count,'active':result.active_count,'changed':result.changed_count}


def save_cycle(db,cycle):
    with db:
        sql.settings_set(db,CYCLE_KEY,json.dumps(cycle,separators=(',',':'),allow_nan=False))


def enqueue_preview(db: Connection,user_id: int, *, now: int | None=None, authorize=None, on_enqueue=None) -> int:
    if type(user_id) is not int or user_id<=0:raise ValueError('invalid user')
    now=int(time.time()) if now is None else now
    sql.begin_write(db,'authorization')
    try:
        if authorize is not None:authorize()
        if db.execute("SELECT 1 FROM rotation_preview_jobs WHERE status IN ('queued','running') LIMIT 1").fetchone():
            raise RuntimeError('rotation preview already running')
        cutoff=db.execute('SELECT id FROM rotation_preview_jobs ORDER BY id DESC LIMIT 1 OFFSET 999').fetchone()
        if cutoff:db.execute("DELETE FROM rotation_preview_jobs WHERE status IN ('done','failed') AND id<?",(cutoff[0],))
        result=db.execute("INSERT INTO rotation_preview_jobs(user_id,status,created,updated) VALUES(?,'queued',?,?)",(user_id,now,now))
        if on_enqueue is not None:on_enqueue()
        db.commit();return int(result.lastrowid)
    except BaseException:
        db.rollback();raise


def run_preview(db: Connection, preview, *, now: int | None=None, recover_running: bool=False) -> int | None:
    """Run one queued preview. The callable must not delete files."""
    now=int(time.time()) if now is None else now
    sql.begin_write(db,'authorization')
    try:
        if recover_running:
            # Only the caller holding the separate preview worker lock may use
            # this mode: any previous worker has already released that lock.
            db.execute("UPDATE rotation_preview_jobs SET status='failed',error='Podgląd został przerwany',updated=? WHERE status='running'",(now,))
        else:
            db.execute("UPDATE rotation_preview_jobs SET status='failed',error='Podgląd został przerwany',updated=? WHERE status='running' AND updated<?",(now,now-3600))
        if db.execute("SELECT 1 FROM rotation_preview_jobs WHERE status='running' LIMIT 1").fetchone():
            db.commit();return None
        row=db.execute("SELECT id FROM rotation_preview_jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if not row:db.commit();return None
        jid=row[0];db.execute("UPDATE rotation_preview_jobs SET status='running',updated=? WHERE id=?",(now,jid));db.commit()
    except BaseException:
        db.rollback();raise
    try:
        result=preview()
        if not result.preview:raise RuntimeError('preview unexpectedly allowed deletion')
        data={'before':result.before,'after':result.after,'files_count':len(result.selected),
              'files':list(result.selected[:500]),'truncated':len(result.selected)>500,
              'protected_count':result.protected_count,'protected_bytes':result.protected_bytes,
              'unknown_time_count':result.unknown_time_count,'unknown_time_bytes':result.unknown_time_bytes,
              'reached_target':result.reached_target}
        with db:db.execute("UPDATE rotation_preview_jobs SET status='done',result_json=?,updated=? WHERE id=? AND status='running'",(json.dumps(data,separators=(',',':')),int(time.time()),jid))
    except retention.RetentionBusy:
        with db:db.execute("UPDATE rotation_preview_jobs SET status='queued',updated=? WHERE id=? AND status='running'",(int(time.time()),jid))
    except Exception:
        with db:db.execute("UPDATE rotation_preview_jobs SET status='failed',error='Nie można przygotować podglądu rotacji',updated=? WHERE id=? AND status='running'",(int(time.time()),jid))
    return jid
