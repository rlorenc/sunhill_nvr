"""Keep native AI metadata only where indexed video survives.

A complete successful scan permits reconciliation of gaps. Rotation permits
reconciliation only of the verified removed intervals. No age or row quota.
Do not touch externally supplied Home Assistant event history.
"""
from __future__ import annotations
import math
import time
from datetime import datetime

# In-flight segments may be as long as one hour; allow publication/index lag.
PUBLISH_GRACE = 2 * 3600
NATIVE = "(source IN ('reolink','nvr-tamper','nvr-motion','nvr-plate','camera-plate','camera-object','onvif-events') OR source LIKE 'onvif-rule:%' OR source LIKE 'local-rule:%')"


def intervals(rows):
    result=[]
    for first,second,duration in rows:
        if not first or not math.isfinite(duration) or duration<=0:
            return None
        for value in (first,second):
            if value is None:continue
            try:
                instant=datetime.fromisoformat(value)
                if instant.utcoffset() is None:return None
                start=instant.timestamp()
            except (ValueError,OverflowError,OSError):return None
            result.append((math.floor(start*1000),math.ceil((start+duration)*1000)))
    merged=[]
    for a,b in sorted(result):
        if merged and a<=merged[-1][1]:merged[-1]=(merged[-1][0],max(b,merged[-1][1]))
        else:merged.append((a,b))
    return merged


def gaps(coverage,start,end):
    cursor=start
    for a,b in coverage:
        if b<=cursor:continue
        if a>=end:break
        if a>cursor:yield cursor,min(a,end)
        cursor=max(cursor,b)
        if cursor>=end:return
    if cursor<end:yield cursor,end


# Bound each write transaction; planning and candidate reads occur outside it.
DELETE_BATCH = 500


def _delete_batches(db, table, key, predicate, parameters, guard, *, batch_size, order=None):
    from . import workers
    deleted=0
    order=key if order is None else order
    while True:
        # Key lookup may be expensive on a large index; do not hold the write
        # lock during that scan. The delete rechecks the full predicate.
        keys=[row[0] for row in db.execute(
            f'SELECT {key} FROM {table} WHERE {predicate} ORDER BY {order} LIMIT ?',
            (*parameters,batch_size)).fetchall()]
        if not keys:return deleted
        with db:
            # The archive stability flock guards the coverage plan. InnoDB
            # only needs a bounded DML transaction for each delete batch.
            if not getattr(db,'dialect',None)=='mariadb':db.execute('BEGIN IMMEDIATE')
            else:db.begin()
            if not workers.writes_permitted() or not guard():raise RuntimeError('archive changed during AI metadata reconciliation')
            count=db.execute(f'DELETE FROM {table} WHERE {predicate} AND {key} IN ({",".join("?" for _ in keys)})',
                             (*parameters,*keys)).rowcount
            if not workers.writes_permitted() or not guard():raise RuntimeError('archive changed during AI metadata reconciliation')
        deleted+=count
        # If rows changed concurrently, reselect the next eligible batch. A
        # vanished or newly open event cannot be removed by its stale ID.


def reconcile(db, *, guard, complete=False, removed=(), now=None, batch_size=DELETE_BATCH):
    """Caller holds metadata_reconcile_guard (stable index and archive).

    Each batch is atomic. Previous verified batches remain committed if a
    later guard fails; never delete from an uncertain mount. No database write
    transaction is held while building coverage or choosing candidate IDs.
    """
    from . import workers
    if not 1<=batch_size<=DELETE_BATCH:raise ValueError('invalid metadata batch size')
    if db.in_transaction:raise RuntimeError('metadata reconciliation requires an idle connection')
    if not workers.writes_permitted() or not guard():return 0
    now=time.time() if now is None else now
    cutoff=math.floor((now-PUBLISH_GRACE)*1000)
    deleted=0
    removed_by_camera={}
    for slug,*span in removed:removed_by_camera.setdefault(slug,[]).append(span)
    for cid,slug in db.execute('SELECT id,slug FROM cameras').fetchall():
        if not complete and slug not in removed_by_camera:continue
        if complete:
            scope=[(-2**62,cutoff)]
        else:
            scope=intervals(removed_by_camera[slug])
            if scope is None:continue
        scope=[(lo,min(hi,cutoff)) for lo,hi in scope if lo<min(hi,cutoff)]
        def pending(lo,hi):
            return db.execute(f"""SELECT 1 FROM camera_metadata_history WHERE camera_id=? AND stamp_ms>=? AND stamp_ms<?
                UNION ALL SELECT 1 FROM camera_motion_history WHERE camera_id=? AND stamp_ms>=? AND stamp_ms<?
                UNION ALL SELECT 1 FROM event_markers WHERE camera_id=? AND {NATIVE}
                    AND ended_at IS NOT NULL AND started_at>=? AND started_at<? AND ended_at>=started_at AND ended_at<? LIMIT 1""",
                (cid,lo,hi,cid,lo,hi,cid,math.ceil(lo/1000),math.ceil(hi/1000),math.ceil(hi/1000))).fetchone() is not None
        if not scope or not pending(scope[0][0],scope[-1][1]):continue
        covered=intervals(db.execute('SELECT utc_first,utc_second,duration FROM recordings WHERE camera=?',(slug,)))
        if covered is None:continue
        for start,end in scope:
            for lo,hi in gaps(covered,start,min(end,cutoff)):
                for table in ('camera_metadata_history','camera_motion_history'):
                    deleted+=_delete_batches(db,table,'stamp_ms','camera_id=? AND stamp_ms>=? AND stamp_ms<?',
                                             (cid,lo,hi),guard,batch_size=batch_size)
                # Both interval endpoints must be inside this verified gap.
                # Bound started_at above as well as below, so the existing
                # (camera_id,started_at,id) index does not scan later history.
                # Preserve malformed inverted intervals for diagnosis instead
                # of deleting them based on an impossible time range.
                lower,upper=math.ceil(lo/1000),math.ceil(hi/1000)
                deleted+=_delete_batches(db,'event_markers','id',f'camera_id=? AND {NATIVE} AND ended_at IS NOT NULL AND started_at>=? AND started_at<? AND ended_at>=started_at AND ended_at<?',
                                         (cid,lower,upper,upper),guard,batch_size=batch_size,order='started_at,id')
    if not workers.writes_permitted() or not guard():raise RuntimeError('archive changed during AI metadata reconciliation')
    return deleted
