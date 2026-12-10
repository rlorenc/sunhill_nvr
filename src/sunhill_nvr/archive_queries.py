"""Portable archive reads with exact shared Python wall-clock coverage.

Use indexed SQL candidate bounds and keyset batches; never load the whole archive
or truncate before filtering coverage. UTC strings in the index are canonical.
"""
from datetime import datetime, timedelta, timezone
from . import archive_time

BATCH=512


def _overlaps(first,second,seconds,lo,hi):
    if seconds<=0:return False
    for value in (first,second):
        if value is None:continue
        try:start=archive_time.epoch(value)
        except (ValueError,TypeError,OverflowError,OSError):continue
        if start<hi and start+seconds>lo:return True
    return False


def day_page(db,slug,first,last,as_of,cursor,limit):
    lower=(first-timedelta(days=1,seconds=1)).isoformat()
    upper=(last+timedelta(seconds=1)).isoformat()
    lo=first.timestamp();hi=min(last.timestamp(),as_of)
    if hi<=lo:return []
    result=[]
    while len(result)<limit:
        params=(slug,lower,upper,slug,lower,upper)
        where=''
        if cursor is not None:
            where=' WHERE (utc_first>? OR (utc_first=? AND id>?))'
            params+=(cursor[0],cursor[0],cursor[1])
        rows=db.execute('''SELECT id,local_time,utc_first,utc_second,duration,relative_path,mtime_ns,protected FROM (
            SELECT id,local_time,utc_first,utc_second,duration,relative_path,mtime_ns,
            EXISTS(SELECT 1 FROM protected_files p WHERE p.relative_path=recordings.relative_path) AS protected
            FROM recordings WHERE camera=? AND utc_first>=? AND utc_first<=?
            UNION
            SELECT id,local_time,utc_first,utc_second,duration,relative_path,mtime_ns,
            EXISTS(SELECT 1 FROM protected_files p WHERE p.relative_path=recordings.relative_path) AS protected
            FROM recordings WHERE camera=? AND utc_second>=? AND utc_second<=?
            ) candidate'''+where+' ORDER BY utc_first,id LIMIT ?',params+(BATCH,)).fetchall()
        for rid,local,a,b,duration,path,mtime,protected in rows:
            coverage=archive_time.coverage_duration(path,a,b,duration,mtime,as_of)
            if _overlaps(a,b,coverage,lo,hi):
                result.append((rid,local,a,b,coverage,protected,duration))
                if len(result)==limit:return result
        if len(rows)<BATCH:break
        cursor=(rows[-1][2],rows[-1][0])
    return result


def next_recording(db,slug,exclude,after,as_of):
    lower=(datetime.fromtimestamp(after,timezone.utc)-timedelta(days=1,seconds=2)).isoformat()
    upper=datetime.fromtimestamp(as_of,timezone.utc).isoformat();cursor=None
    while True:
        params=(slug,exclude,lower,upper);where=''
        if cursor is not None:
            where=' AND (utc_first>? OR (utc_first=? AND id>?))'
            params+=(cursor[0],cursor[0],cursor[1])
        rows=db.execute('''SELECT id,utc_first,utc_second,duration,relative_path,mtime_ns FROM recordings
            WHERE camera=? AND id<>? AND utc_first>=? AND utc_first<?'''+where+' ORDER BY utc_first,id LIMIT ?',params+(BATCH,)).fetchall()
        for rid,a,b,duration,path,mtime in rows:
            coverage=archive_time.coverage_duration(path,a,b,duration,mtime,as_of)
            if coverage<=0:continue
            try:end=int(archive_time.epoch(b or a))+coverage
            except (ValueError,TypeError,OverflowError,OSError):continue
            if min(as_of,end)>after+0.05:return rid,a,b
        if len(rows)<BATCH:return None
        cursor=(rows[-1][1],rows[-1][0])


def protected_page(db,before,user,as_of):
    rows=db.execute('''SELECT r.id,c.id,c.name,r.local_time,r.utc_first,r.utc_second,r.duration,r.file_size,p.created_at,r.relative_path,r.mtime_ns FROM protected_files p
        JOIN recordings r ON r.relative_path=p.relative_path JOIN cameras c ON c.slug=r.camera
        WHERE (? IS NULL OR r.id<?) AND (?='admin' OR EXISTS(
          SELECT 1 FROM camera_permissions a WHERE a.camera_id=c.id AND a.user_id=? AND a.may_download=1))
        ORDER BY r.id DESC LIMIT 101''',(before,int(before) if before else 0,user[2],user[0])).fetchall()
    return [r[:6]+(archive_time.coverage_duration(r[9],r[4],r[5],r[6],r[10],as_of) if r[4] is not None else r[6],)+r[7:9] for r in rows]
