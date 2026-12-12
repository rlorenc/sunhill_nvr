"""Conservative native segment clock diagnostics; never rewrite source media."""
from datetime import datetime
import math
from .recorder import SEGMENT


def publication_anomaly(name, mtime_ns, inspection, *, now, segment_seconds):
    """Only gross overruns of a current, offset-qualified native segment.

    File mtime is independent evidence, not proof of actual playable duration.
    A backwards clock step or old staging recovery is not a restart trigger.
    """
    try:
        match=SEGMENT.fullmatch(name)
        if not match or not match[3]:return None
        start=datetime.strptime(''.join(match.groups()),'%Y%m%d%H%M%S%z').timestamp()
        written=mtime_ns/1e9
        wall=written-start
        raw=float(inspection['format']['duration'])
        if not all(math.isfinite(x) for x in (wall,raw,written,now)) or raw<=0:return None
        if not 0<wall<=segment_seconds*2+120 or not 0<=now-written<=segment_seconds*2+120:return None
        if raw-wall<=max(30,wall*.25):return None
        def durations(kind):
            result=[]
            for stream in inspection.get('streams') or []:
                if not isinstance(stream,dict) or stream.get('codec_type')!=kind:continue
                try:duration=float(stream['duration'])
                except (KeyError,ValueError,TypeError):continue
                if math.isfinite(duration) and duration>0:result.append(duration)
            return result
        video=durations('video');audio=durations('audio')
        audio_tail=bool(len(video)==1 and 0<video[0]<=wall+2 and any(math.isfinite(a) and a>wall+30 for a in audio))
        return {'container':raw,'wall':wall,'audio_tail':audio_tail}
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError,OSError):return None


def recording_end(path, first, second, duration, mtime_ns, now):
    """Health must not regard a bogus native duration as a future recording.

    Retain the existing clock-skew diagnostic for actual future timestamps and
    legacy imports (where file mtime is not evidence of recording time).
    """
    from .archive_time import epoch,_NATIVE
    start=epoch(second or first);raw=float(duration)
    if not math.isfinite(raw) or not 0<raw<=86400:raise ValueError('invalid recording duration')
    end=math.floor(start)+raw
    if not second and _NATIVE.fullmatch(path.rsplit('/',1)[-1]):
        written=int(mtime_ns)/1e9
        if start<=written<=now and end>written+2:end=written
    if not math.isfinite(end) or not -62135596800<=end<=253402300799:raise ValueError('invalid recording timestamp')
    return int(end)


def summarize_packets(packets):
    """DTS should not go backwards within one stream; PTS may reorder with B frames.

    This is a bounded diagnostic sample, never a proof of complete-file health.
    """
    result={}
    for packet in packets:
        idx=packet.get('stream_index')
        if type(idx) is not int:continue
        row=result.setdefault(idx,{'packets':0,'missing_pts':0,'missing_dts':0,'backward_dts':0,'max_dts_step_s':0.0,'last_dts':None,'min_pts':None,'max_pts':None})
        row['packets']+=1
        def stamp(key):
            try:
                val=float(packet[key]);return val if math.isfinite(val) else None
            except (KeyError,ValueError,TypeError):return None
        pts,dts=stamp('pts_time'),stamp('dts_time')
        if pts is None:row['missing_pts']+=1
        else:
            row['min_pts']=pts if row['min_pts'] is None else min(pts,row['min_pts'])
            row['max_pts']=pts if row['max_pts'] is None else max(pts,row['max_pts'])
        if dts is None:row['missing_dts']+=1
        else:
            if row['last_dts'] is not None:
                delta=dts-row['last_dts']
                if delta<0:row['backward_dts']+=1
                row['max_dts_step_s']=max(row['max_dts_step_s'],delta)
            row['last_dts']=dts
    for row in result.values():row.pop('last_dts')
    return result


def inspect_packets(fd, *, limit=2048, timeout=30):
    import os,subprocess,json
    if type(fd) is not int or type(limit) is not int or not 1<=limit<=4096:raise ValueError('invalid packet probe')
    os.fstat(fd)
    cmd=['ffprobe','-v','error','-protocol_whitelist','file,pipe','-read_intervals',f'%+#{limit}',
         '-show_packets','-show_entries','packet=stream_index,pts_time,dts_time','-of','json','-i',f'/proc/self/fd/{fd}']
    completed=subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,pass_fds=(fd,),timeout=timeout,check=True)
    return summarize_packets(json.loads(completed.stdout)['packets'])
