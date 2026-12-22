"""Keep native AI metadata only where indexed video survives.

A complete successful scan permits reconciliation of gaps. Rotation permits
reconciliation only of the verified removed intervals. No age or row quota.
Do not touch externally supplied Home Assistant event history.
"""
from __future__ import annotations
import math
import time
from datetime import datetime, timezone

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


# Both native writers validate 0 < duration <= 86400 (archive_time.index_duration).
# Preserve both sides of legacy ambiguous timestamps. A bounded look-behind
# of one maximum segment is sufficient to find every overlapping recording.
MAX_INDEX_DURATION = 86400


def coverage_for_scope(db, slug, lo, hi):
    lower = datetime.fromtimestamp((lo - MAX_INDEX_DURATION * 1000) / 1000, timezone.utc).isoformat(timespec='seconds')
    upper = datetime.fromtimestamp(math.ceil(hi / 1000), timezone.utc).isoformat(timespec='seconds')
    # Unknown starts already caused the old complete-camera planner to fail
    # closed. Keep this check using the existing camera/time index.
    if db.execute('SELECT 1 FROM recordings WHERE camera=? AND utc_first IS NULL LIMIT 1', (slug,)).fetchone():
        return None
    rows = []
    for column in ('utc_first', 'utc_second'):
        rows.extend(db.execute(f'SELECT utc_first,utc_second,duration FROM recordings WHERE camera=? AND {column}>=? AND {column}<?', (slug, lower, upper)).fetchall())
    return intervals(rows)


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
ROTATION_DELETE_BATCH = 100


class ReconcileDeferred(RuntimeError):
    """The caller must retry the durable interval; committed batches are safe."""


class CoverageChanged(ReconcileDeferred):
    """The index no longer proves a gap for this camera."""


def _delete_batches(db, table, key, predicate, parameters, guard, *, batch_size, order=None, should_stop=lambda:False, proof=None):
    from . import workers
    deleted=0
    order=key if order is None else order
    while True:
        if should_stop():raise ReconcileDeferred('metadata reconciliation budget exhausted')
        # Key lookup may be expensive on a large index; do not hold the write
        # lock during that scan. The delete rechecks the full predicate.
        columns=key if proof is None or key=='stamp_ms' else 'id,started_at,ended_at'
        rows=db.execute(f'SELECT {columns} FROM {table} WHERE {predicate} ORDER BY {order} LIMIT ?',
                        (*parameters,batch_size)).fetchall()
        if not rows:return deleted
        keys=[row[0] for row in rows]
        if proof is not None:
            for row in rows:
                lo,hi=(row[0],row[0]) if key=='stamp_ms' else (row[1]*1000,row[2]*1000)
                if not proof.verify(lo,hi):raise CoverageChanged()
            if not proof.stable():raise CoverageChanged()
        with db:
            # The archive stability flock guards the coverage plan. InnoDB
            # only needs a bounded DML transaction for each delete batch.
            db.begin()
            if not workers.writes_permitted() or not guard():raise RuntimeError('archive changed during AI metadata reconciliation')
            # A marker may have been extended between planning and this
            # transaction. Delete only the exact intervals that were checked.
            if proof is not None and key=='id':
                selected='(id,started_at,ended_at) IN ('+','.join(['(?,?,?)']*len(rows))+')'
                values=tuple(value for row in rows for value in row)
            else:
                selected=key+' IN ('+','.join('?' for _ in keys)+')'
                values=keys
            count=db.execute(f'DELETE FROM {table} WHERE {predicate} AND {selected}',
                             (*parameters,*values)).rowcount
            if not workers.writes_permitted() or not guard():raise RuntimeError('archive changed during AI metadata reconciliation')
            if proof is not None and not proof.stable():raise CoverageChanged()
        deleted+=count
        # If rows changed concurrently, reselect the next eligible batch. A
        # vanished or newly open event cannot be removed by its stale ID.


def reconcile(db, *, guard, complete=False, removed=(), now=None, batch_size=DELETE_BATCH, camera=None, should_stop=lambda:False, config=None):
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
    cameras=db.execute('SELECT id,slug FROM cameras WHERE slug=?',(camera,)).fetchall() if camera is not None else db.execute('SELECT id,slug FROM cameras').fetchall()
    for cid,slug in cameras:
        if should_stop():raise ReconcileDeferred('metadata reconciliation budget exhausted')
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
        proof=None
        if complete and config is not None:
            from .scoped_coverage import HistoryProof
            proof=HistoryProof(db,config,slug,cutoff,guard,should_stop)
        full_coverage=intervals(db.execute('SELECT utc_first,utc_second,duration FROM recordings WHERE camera=?',(slug,))) if complete else None
        if complete and full_coverage is None:continue
        for start,end in scope:
            if should_stop():raise ReconcileDeferred('metadata reconciliation budget exhausted')
            covered=full_coverage if complete else coverage_for_scope(db,slug,start,end)
            if covered is None:continue
            for lo,hi in gaps(covered,start,min(end,cutoff)):
                for table in ('camera_metadata_history','camera_motion_history'):
                    deleted+=_delete_batches(db,table,'stamp_ms','camera_id=? AND stamp_ms>=? AND stamp_ms<?',
                                             (cid,lo,hi),guard,batch_size=batch_size,should_stop=should_stop,proof=proof)
                # Both interval endpoints must be inside this verified gap.
                # Bound started_at above as well as below, so the existing
                # (camera_id,started_at,id) index does not scan later history.
                # Preserve malformed inverted intervals for diagnosis instead
                # of deleting them based on an impossible time range.
                lower,upper=math.ceil(lo/1000),math.ceil(hi/1000)
                deleted+=_delete_batches(db,'event_markers','id',f'camera_id=? AND {NATIVE} AND ended_at IS NOT NULL AND started_at>=? AND started_at<? AND ended_at>=started_at AND ended_at<?',
                                         (cid,lower,upper,upper),guard,batch_size=batch_size,order='started_at,id',should_stop=should_stop,proof=proof)
    if not workers.writes_permitted() or not guard():raise RuntimeError('archive changed during AI metadata reconciliation')
    return deleted


def reconcile_by_camera(db, *, guard, lock, complete=False, removed=(), now=None, should_stop=lambda:False, batch_size=DELETE_BATCH, config=None, uncertain=None):
    """Refresh coverage under a separate stability lock for each camera.

    A competing archive operation may defer a camera, never authorize deletion
    from an unlocked or stale coverage plan. The next complete scan retries.
    """
    from .retention import RetentionBusy
    import logging
    now=time.time() if now is None else now
    removed=tuple(removed)
    slugs=sorted({row[0] for row in db.execute('SELECT slug FROM cameras').fetchall()}) if complete else sorted({row[0] for row in removed})
    deleted=0;deferred=[]
    for slug in slugs:
        if should_stop():break
        try:
            with lock():
                deleted+=reconcile(db,guard=guard,complete=complete,removed=removed,now=now,camera=slug,batch_size=batch_size,should_stop=should_stop,config=config)
        except CoverageChanged:
            if uncertain is not None:uncertain()
            continue
        except ReconcileDeferred:
            break
        except RetentionBusy:
            if uncertain is not None:uncertain()
            deferred.append(slug)
    if deferred:logging.warning('AI archive reconciliation deferred for %d camera(s)',len(deferred))
    return deleted
