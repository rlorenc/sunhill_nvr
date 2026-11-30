"""Conservative archive coverage; preserve raw index and original media.

Native RTSP segment names contain a server wall-clock offset. For an atomically
published, closed segment the last write is an independent upper bound on its
wall-clock coverage, provided it is consistent with the start. MP4 timestamps
can describe a longer media timeline (e.g. a PTS discontinuity or audio tail).
Legacy imports may have unrelated mtimes, so do not use that bound for them.
"""
from datetime import datetime
import math
import re
import time

_NATIVE = re.compile(r'\d{8}T\d{6}[+-]\d{4}(?:[-_]\d+)?\.mp4\Z', re.I)


def now():
    return time.time()


def epoch(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError('recording UTC offset missing')
    return stamp.timestamp()


def coverage_duration(relative, first, second, duration, mtime_ns, as_of):
    """Return playable wall-clock coverage, not a rewrite of MP4 duration."""
    try:
        start = min(epoch(x) for x in (first, second) if x)
        raw = float(duration)
        as_of = float(as_of)
        if not math.isfinite(raw) or not 0 < raw <= 86400 or not math.isfinite(as_of):
            return 0.0
        covered = min(raw, max(0.0, as_of - start))
        if not second and _NATIVE.fullmatch(relative.rsplit('/', 1)[-1]):
            written = int(mtime_ns) / 1_000_000_000
            # The name is second-resolution. Allow two seconds of tolerance.
            # A clock step backwards or imported synthetic mtime is not evidence
            # of a true shorter recording; retain it for diagnostics instead.
            if start <= written <= as_of and start + raw > written + 2:
                covered = min(covered, written - start)
        return max(0.0, covered)
    except (ValueError, TypeError, OverflowError, AttributeError, OSError):
        return 0.0


def register(db, as_of):
    db.create_function('sunhill_coverage', 5,
                       lambda path, first, second, duration, mtime: coverage_duration(path, first, second, duration, mtime, as_of),
                       deterministic=True)


def audit(db, day, zone, as_of, camera=None):
    """Read-only diagnostics for suspect index entries around the selected day."""
    from datetime import timedelta, timezone
    lower=(day-timedelta(days=1)).isoformat()
    upper=(day+timedelta(days=1)).isoformat()
    rows=db.execute('''SELECT id,camera,relative_path,utc_first,utc_second,duration,mtime_ns
        FROM recordings WHERE local_time>=? AND local_time<? AND (? IS NULL OR camera=?)
        ORDER BY camera,local_time,id''',(lower,upper,camera,camera))
    def local(stamp):return datetime.fromtimestamp(stamp,timezone.utc).astimezone(zone).isoformat()
    for rid,slug,path,first,second,raw,mtime in rows:
        try:
            start=epoch(first); written=int(mtime)/1e9; raw=float(raw)
            if not math.isfinite(raw):raise ValueError('invalid duration')
            end=start+raw
            effective=coverage_duration(path,first,second,raw,mtime,as_of)
            issues=[]
            if start>as_of:issues.append('future_start')
            if end>as_of:issues.append('future_end')
            if _NATIVE.fullmatch(path.rsplit('/',1)[-1]):
                if written<start-2:issues.append('mtime_before_start')
                if end>written+2 and written>=start:issues.append('duration_beyond_last_write')
                if written>as_of+2:issues.append('future_mtime')
            if effective<raw:issues.append('coverage_reduced')
            if not issues:continue
            yield {'id':rid,'camera':slug,'path':path,'start_local':local(start),'indexed_end_local':local(end),
                   'last_write_local':local(written),'indexed_duration_s':raw,'coverage_duration_s':effective,'issues':issues}
        except (ValueError,TypeError,OverflowError,OSError):
            yield {'id':rid,'camera':slug,'path':path,'issues':['invalid_or_unresolved_timestamp']}


def main():
    import argparse
    import contextlib
    import json
    import sqlite3
    from datetime import date
    from pathlib import Path
    from urllib.parse import quote
    from zoneinfo import ZoneInfo
    from .config import load
    parser=argparse.ArgumentParser(description='Read-only archive time diagnostics (does not repair or delete media)')
    parser.add_argument('--date',required=True,type=date.fromisoformat)
    parser.add_argument('--camera',help='optional camera slug')
    parser.add_argument('--config',type=Path,default=Path('/opt/sunhill-nvr/config/config.json'))
    args=parser.parse_args();config=load(args.config);zone=ZoneInfo(config.timezone);as_of=now()
    uri='file:'+quote(str(config.database),safe='/')+'?mode=ro'
    with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=10)) as db:
        db.execute('PRAGMA query_only=ON')
        print(json.dumps({'server_time':datetime.fromtimestamp(as_of,zone).isoformat(),'timezone':config.timezone,
                          'date':args.date.isoformat(),'anomalies':list(audit(db,args.date,zone,as_of,args.camera))},ensure_ascii=False,indent=2))


if __name__=='__main__':main()
