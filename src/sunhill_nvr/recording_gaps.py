"""Read-only per-camera indexed coverage report, not proof of disk loss."""
from datetime import datetime,date,timedelta,timezone
from zoneinfo import ZoneInfo
from . import archive_time,archive_queries


def gaps(intervals,lo,hi,*,threshold=2):
    cursor=lo;out=[]
    for start,end in sorted(intervals):
        start=max(lo,start);end=min(hi,end)
        if end<=start:continue
        if start>cursor and start-cursor>=threshold:out.append((cursor,start))
        cursor=max(cursor,end)
    if hi-cursor>=threshold:out.append((cursor,hi))
    return out


def report(db,slug,day,zone,*,as_of,threshold=2):
    a=datetime.combine(day,datetime.min.time(),zone).astimezone(timezone.utc)
    b=datetime.combine(day+timedelta(days=1),datetime.min.time(),zone).astimezone(timezone.utc)
    lo=a.timestamp();hi=min(b.timestamp(),as_of);intervals=[];cursor=None;count=ambiguous=0
    while hi>lo:
        rows=archive_queries.day_page(db,slug,a,b,as_of,cursor,512)
        if not rows:break
        for rid,_,first,second,coverage,*_ in rows:
            count+=1;ambiguous+=bool(second)
            # Both possible legacy instants are included: gaps are conservative.
            for stamp in (first,second):
                if stamp:
                    start=archive_time.epoch(stamp);intervals.append((start,start+coverage))
        if len(rows)<512:break
        cursor=(rows[-1][2],rows[-1][0])
    def iso(t):return datetime.fromtimestamp(t,zone).isoformat()
    missing=gaps(intervals,lo,hi,threshold=threshold) if hi>lo else []
    return {'camera':slug,'date':day.isoformat(),'indexed_segments':count,'ambiguous_segments':ambiguous,
            'interval_start':iso(lo),'interval_end':iso(max(lo,hi)),
            'gap_seconds':sum(y-x for x,y in missing),'gaps':[{'start':iso(x),'end':iso(y),'seconds':y-x} for x,y in missing],
            'interpretation':'Indexed coverage only; rotation, disabled recording, incomplete index or a real outage may explain gaps. Current open segment not included.'}


def main(argv=None):
    import argparse,contextlib,json,time
    from pathlib import Path
    from . import config,database,index_control
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--config',type=Path,default=Path('/opt/sunhill-nvr/config/config.json'))
    p.add_argument('--date',required=True,type=date.fromisoformat);p.add_argument('--camera');p.add_argument('--min-gap',type=int,default=2)
    args=p.parse_args(argv)
    if not 1<=args.min_gap<=86400:p.error('invalid --min-gap')
    cfg=config.load(args.config);as_of=time.time()
    with contextlib.closing(database.open_readonly(database.target(cfg))) as db:
        cameras=[r[0] for r in db.execute('SELECT slug FROM cameras ORDER BY slug')]
        if args.camera and args.camera not in cameras:p.error('unknown camera')
        status=index_control.read(db)
        print(json.dumps({'index_state':status.get('state'),'cameras':[report(db,s,args.date,ZoneInfo(cfg.timezone),as_of=as_of,threshold=args.min_gap) for s in cameras if not args.camera or s==args.camera]},indent=2))


if __name__=='__main__':main()
