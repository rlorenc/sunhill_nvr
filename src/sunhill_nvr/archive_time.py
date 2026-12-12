"""Conservative archive coverage; preserve original media.

Native RTSP segment names contain a server wall-clock offset. For an atomically
published, closed segment the last write is an independent upper bound on its
wall-clock coverage, provided it is consistent with the start. MP4 timestamps
can describe a longer media timeline (e.g. a PTS discontinuity or audio tail).
Legacy imports may have unrelated mtimes, so do not use that bound for them.
"""
from datetime import datetime
import math
import logging
from functools import lru_cache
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


def verified_video_duration(relative, first, second, raw, mtime_ns, inspection):
    """Identify a container-duration overrun corroborated by the video track.

    Only native, unambiguous filenames qualify. A plausible mtime alone is
    never proof of video duration. Keep the original MP4 and fail conservatively
    when the video timeline itself is suspicious or missing.
    """
    try:
        if second or not _NATIVE.fullmatch(relative.rsplit('/', 1)[-1]):return None
        wall=int(mtime_ns)/1e9-epoch(first)
        raw=float(raw)
        if not math.isfinite(raw) or not 0<wall<=86400 or raw<=wall+2:return None
        tracks=[x for x in inspection['streams'] if x.get('codec_type')=='video']
        if len(tracks)!=1:return None
        fmt=float(inspection['format']['start_time'])
        start=float(tracks[0]['start_time']);duration=float(tracks[0]['duration'])
        if not all(math.isfinite(x) for x in (fmt,start,duration)) or abs(fmt)>2 or abs(start-fmt)>2 or duration<=0:return None
        end=duration+max(0.,start-fmt)
        if end>min(86400,wall+2) or raw<=end+2:return None
        return end
    except (KeyError,ValueError,TypeError,OverflowError,AttributeError):return None


@lru_cache(maxsize=4096)
def warn_unresolved(relative,mtime_ns,raw,wall):
    # Retry of an unchanged file must not flood the journal. Keep the actual
    # duration and the first diagnostic; a modified file produces a new key.
    logging.getLogger(__name__).warning('archive duration unresolved: %s container=%.3fs wall=%.3fs; original retained',relative,raw,wall)


def index_duration(relative, first, second, mtime_ns, inspection):
    """Use the same policy for immediate publication and subsequent scans."""
    import logging
    raw=float(inspection['format']['duration'] if isinstance(inspection,dict) else inspection)
    corrected=verified_video_duration(relative,first,second,raw,mtime_ns,inspection) if isinstance(inspection,dict) else None
    if corrected is not None:
        logging.getLogger(__name__).warning('archive container duration mismatch: %s container=%.3fs verified_video_end=%.3fs; original retained',relative,raw,corrected)
        return corrected
    if not math.isfinite(raw) or not 0<raw<=86400:raise ValueError('invalid duration')
    if first and not second and _NATIVE.fullmatch(relative.rsplit('/',1)[-1]):
        wall=int(mtime_ns)/1e9-epoch(first)
        if 0<wall<raw-2:
            warn_unresolved(relative,mtime_ns,raw,wall)
    return raw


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


def inspect_anomaly(db, config, anomaly, *, apply=False, packets=False):
    """Probe a single indexed file; repair only corroborated durations.

    The archive lock and pinned descriptor protect against rotation, and a
    compare-and-swap prevents overwriting a concurrently changed index row.
    No MP4 is opened for writing.
    """
    import os,contextlib
    from . import workers, retention, media, sql_dialect as sql
    from .files import open_confined, recorded_identity, acquire_shared
    result=dict(anomaly)
    try:
        guard=workers.storage_guard(db,config.archive)
        if not guard() or (apply and not workers.writes_permitted()):raise RuntimeError('archive unavailable or maintenance')
        # Read-only packet diagnostics pin one inode, not the global archive.
        with (retention.shared_archive_lock(config.archive_lock) if apply else contextlib.nullcontext()):
            row=db.execute('''SELECT r.relative_path,r.utc_first,r.utc_second,r.duration,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns
                FROM recordings r LEFT JOIN recording_identity i ON i.relative_path=r.relative_path WHERE r.id=?''',(anomaly['id'],)).fetchone()
            if not row or row[0]!=anomaly['path'] or row[3]!=anomaly.get('indexed_duration_s'):raise RuntimeError('index changed')
            path,first,second,raw,size,mtime,*identity=row
            ident=recorded_identity(*identity)
            if ident is None:raise ValueError('missing file identity; run normal index scan first')
            fd,before=open_confined(config.archive,path,expected_size=size,expected_mtime_ns=mtime,expected_identity=ident)
            try:
                acquire_shared(fd)
                inspection=media.probe(fd)
                result['container']={k:inspection.get('format',{}).get(k) for k in ('start_time','duration')}
                result['streams']=[{k:x.get(k) for k in ('index','codec_type','codec_name','start_time','duration')} for x in inspection.get('streams',[])]
                if packets:
                    from .recording_quality import inspect_packets
                    import subprocess
                    try:result['packet_sample']=inspect_packets(fd)
                    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:result['packet_sample_error']=type(exc).__name__
                corrected=verified_video_duration(path,first,second,raw,mtime,inspection)
                result['verified_duration_s']=corrected
                result['repair_status']='unresolved' if corrected is None else 'candidate'
                after=os.fstat(fd)
                if not guard() or (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns,after.st_nlink)!=(before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns,1):raise RuntimeError('file or archive changed during inspection')
                if apply and corrected is not None:
                    with retention.index_mutation_lock(config.archive_lock),db:
                        sql.begin_write(db,'archive')
                        if not guard() or not workers.writes_permitted():raise RuntimeError('archive unavailable or maintenance')
                        current=db.execute('''SELECT r.relative_path,r.utc_first,r.utc_second,r.duration,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns
                            FROM recordings r LEFT JOIN recording_identity i ON i.relative_path=r.relative_path WHERE r.id=?''',(anomaly['id'],)).fetchone()
                        after=os.fstat(fd)
                        if current!=row or (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns,after.st_nlink)!=(before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns,1):raise RuntimeError('file or index changed')
                        check,_=open_confined(config.archive,path,expected_size=size,expected_mtime_ns=mtime,expected_identity=ident)
                        os.close(check)
                        db.execute('UPDATE recordings SET duration=? WHERE id=?',(corrected,anomaly['id']))
                        if not guard() or not workers.writes_permitted():raise RuntimeError('archive unavailable or maintenance')
                    result['repair_status']='repaired_index'
            finally:os.close(fd)
    except (OSError,RuntimeError,ValueError,TypeError,KeyError) as exc:
        result['repair_status']='not_repaired';result['error']=str(exc)
    return result


def main():
    import argparse
    import contextlib
    import json
    from datetime import date
    from pathlib import Path
    from urllib.parse import quote
    from zoneinfo import ZoneInfo
    from .config import load
    parser=argparse.ArgumentParser(description='Archive time diagnostics; read-only by default, optional corroborated index correction (never modifies media)')
    parser.add_argument('--date',required=True,type=date.fromisoformat)
    parser.add_argument('--camera',help='optional camera slug')
    modes=parser.add_mutually_exclusive_group()
    modes.add_argument('--probe',action='store_true',help='read-only FFprobe inspection of suspect files on selected date')
    modes.add_argument('--packet-probe',action='store_true',help='bounded read-only initial packet PTS/DTS sample for suspect files')
    modes.add_argument('--repair-index',action='store_true',help='explicitly repair corroborated index durations; never modify MP4 files')
    parser.add_argument('--limit',type=int,default=50,help='maximum suspect files probed per invocation (1-1000)')
    parser.add_argument('--config',type=Path,default=Path('/opt/sunhill-nvr/config/config.json'))
    args=parser.parse_args()
    if not 1<=args.limit<=1000:parser.error('--limit must be 1-1000')
    if args.repair_index and not args.camera:parser.error('--repair-index requires --camera')
    config=load(args.config);zone=ZoneInfo(config.timezone);as_of=now()

    from . import database, retention
    lock=retention.exclusive_worker_lock(config.archive_lock.with_name('index-worker.lock')) if args.repair_index else contextlib.nullcontext()
    with lock, contextlib.closing(database.open_db(database.target(config)) if args.repair_index else database.open_readonly(database.target(config))) as db:

        anomalies=list(audit(db,args.date,zone,as_of,args.camera))
        total=len(anomalies)
        if args.probe or args.repair_index or args.packet_probe:
            selected=[a for a in anomalies if a.get('start_local','').startswith(args.date.isoformat()+'T')]
            total=len(selected)
            anomalies=[inspect_anomaly(db,config,a,apply=args.repair_index,packets=args.packet_probe) for a in selected[:args.limit]]
        print(json.dumps({'server_time':datetime.fromtimestamp(as_of,zone).isoformat(),'timezone':config.timezone,
                          'date':args.date.isoformat(),'total_anomalies':total,'anomalies':anomalies},ensure_ascii=False,indent=2))


if __name__=='__main__':main()
