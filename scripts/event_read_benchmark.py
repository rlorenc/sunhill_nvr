#!/usr/bin/env python3
"""Offline reproducible event-read benchmark. Synthetic data, never production.

SQLite is only a disposable SQL reference fixture. Timings are not MariaDB,
HTTP, or browser performance measurements. No installed paths are accessed.
"""
from pathlib import Path
import sys
import time
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'src'),str(ROOT/'tests')]
from sunhill_nvr import event_read, camera_events
from test_event_read_322 import ReadFixture


def main():
    print('Offline prefix sweep (all visible, sorted synthetic rows):',flush=True)
    for n in (10000,50274,100000,500000,1000000):
        rows=((i+1,1+i%11,i//11,i//11,i//11,'person','camera-object') for i in range(n))
        started=time.perf_counter();count=sum(1 for _ in event_read.visible(rows));elapsed=time.perf_counter()-started
        assert count==n
        print(f'{n:>8} rows: {elapsed:.3f} s, {count} visible',flush=True)
    print('SQLite fixture, one camera, 50,274 events (no native overlap):',flush=True)
    f=ReadFixture()
    try:
        f.insert((1,10+i,10+i,10+i,'person','camera-object',None,None) for i in range(50274))
        old=camera_events.day_events_sql(camera=True)+' SELECT e.id FROM day_events e WHERE '+camera_events.DAY_VISIBLE_EVENT_SQL+' ORDER BY e.started_at,e.id LIMIT 10001'
        started=time.perf_counter();expected=f.execute(old,(1,0,86400,1,0,0)).fetchall();elapsed=time.perf_counter()-started
        print(f'legacy CTE, first 10001 IDs: {elapsed:.3f} s',flush=True)
        started=time.perf_counter();page=event_read.page(f,0,86400,(1,'admin','admin'),cid=1,limit=10001);elapsed=time.perf_counter()-started
        assert [(r[0],) for r in page]==expected
        print(f'indexed read + Python + first 10001 payload rows: {elapsed:.3f} s',flush=True)
        cursor=None;count=0;started=time.perf_counter()
        while True:
            page=event_read.page(f,0,86400,(1,'admin','admin'),cid=1,cursor=cursor,limit=10001)
            count+=len(page[:10000])
            if len(page)<=10000:break
            cursor=(page[9999][1],page[9999][0])
        assert count==50274
        print(f'all 50274 payload rows, six keyset pages: {time.perf_counter()-started:.3f} s',flush=True)
        for cameras in (1,11):
            if cameras>1:
                f.db.executemany("INSERT INTO cameras VALUES(?,'many',1)",((n,) for n in range(3,12)))
                f.insert((n,10+i,10+i,10+i,'person','camera-object',None,None)
                         for n in range(2,12) for i in range(50274))
            started=time.perf_counter()
            latest=event_read.page(f,0,86400,(1,'admin','admin'),cid=1 if cameras==1 else None,
                                   limit=201,descending=True)
            elapsed=time.perf_counter()-started
            expected=f.execute('SELECT id FROM event_markers ORDER BY started_at DESC,id DESC LIMIT 201').fetchall()
            assert [(row[0],) for row in latest]==expected
            print(f'Latest 201 from {cameras*50274:,} rows, {cameras} camera(s): {elapsed:.3f} s',flush=True)
    finally:f.close()

if __name__=='__main__':main()
