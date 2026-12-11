"""Offline semantic tests for MariaDB read queries; not an InnoDB test."""
from datetime import datetime, timedelta, timezone
import random
import sqlite3
import unittest
from unittest.mock import patch
from sunhill_nvr import archive, archive_queries as aq, camera_events as ce, database, security


class ReadPort(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
        security.initialize(self.db);database.migrate(self.db);archive.initialize(self.db)
        self.db.executemany('INSERT INTO cameras VALUES(?,?,?,1)',[(1,'cam','Brama'),(2,'other','Inna')])

    def test_grouped_windows_match_existing_visibility_and_keysets(self):
        self.db.execute('ALTER TABLE event_markers ADD COLUMN interval_end INTEGER GENERATED ALWAYS AS (COALESCE(ended_at,last_seen,started_at)) VIRTUAL')
        rng=random.Random(921);first=10000;last=11000
        rows=[]
        for _ in range(2500):
            c=rng.choice((1,2));a=rng.randrange(first-100,last+100);b=a+rng.randrange(0,200)
            rows.append((c,a,b if rng.randrange(3) else None,rng.choice(('person','vehicle')),rng.choice(('reolink','onvif-events','camera-object','home_assistant')),b))
        self.db.executemany('INSERT OR IGNORE INTO event_markers(camera_id,started_at,ended_at,event_type,source,last_seen) VALUES(?,?,?,?,?,?)',rows)
        for camera in (False,True):
            params=(1,first,last,1,first,first) if camera else (first,last,first,first)
            for ordering in ('ASC','DESC'):
                tail=f'SELECT e.id,e.started_at FROM day_events e WHERE {ce.DAY_VISIBLE_EVENT_SQL} ORDER BY e.started_at {ordering},e.id {ordering}'
                expected=self.db.execute(ce.day_events_sql(camera)+tail,params).fetchall()
                portable=ce.day_events_sql(camera,mariadb=True)
                self.assertEqual(self.db.execute(portable+tail,params).fetchall(),expected)
                cursor=None;seen=[];op='>' if ordering=='ASC' else '<'
                while True:
                    where=f' AND (e.started_at{op}? OR (e.started_at=? AND e.id{op}?))' if cursor else ''
                    query=portable+f'SELECT e.id,e.started_at FROM day_events e WHERE {ce.DAY_VISIBLE_EVENT_SQL}'+where+f' ORDER BY e.started_at {ordering},e.id {ordering} LIMIT 101'
                    page=self.db.execute(query,params+((cursor[1],cursor[1],cursor[0]) if cursor else ())).fetchall()
                    seen+=page[:100]
                    if len(page)<=100:break
                    cursor=page[99]
                self.assertEqual(seen,expected)

    def test_day_page_filters_before_limit_and_preserves_dst_and_native_coverage(self):
        start=datetime(2026,12,10,tzinfo=timezone.utc);end=start+timedelta(days=1)
        as_of=(start+timedelta(hours=1)).timestamp()
        records=[]
        def add(i,t,dur,*,second=None,mtime=None,native=False,camera='cam'):
            date=t.isoformat();name=t.strftime('%Y%m%dT%H%M%S+0000.mp4') if native else f'{i}.mp4'
            records.append((i,f'{camera}/2026/12/10/{name}',camera,date,date,second,dur,10,int((mtime if mtime is not None else t.timestamp()+dur)*1e9),1))
        add(1,start-timedelta(seconds=600),60)
        add(2,start-timedelta(seconds=60),120)
        add(3,start+timedelta(seconds=30),120,mtime=start.timestamp()+50,native=True)
        add(4,start+timedelta(seconds=30),60)
        add(5,start-timedelta(seconds=120),60,second=(start+timedelta(seconds=20)).isoformat())
        add(6,start+timedelta(hours=2),60)
        add(7,start+timedelta(seconds=200),60,camera='other')
        add(8,start+timedelta(seconds=100),60)
        self.db.executemany('INSERT INTO recordings(id,relative_path,camera,local_time,utc_first,utc_second,duration,file_size,mtime_ns,generation) VALUES(?,?,?,?,?,?,?,?,?,?)',records)
        with patch.object(aq,'BATCH',2):
            rows=aq.day_page(self.db,'cam',start,end,as_of,None,100)
            self.assertEqual([r[0] for r in rows],[5,2,3,4,8]);self.assertEqual(rows[2][4],20)
            first=aq.day_page(self.db,'cam',start,end,as_of,None,3)
            second=aq.day_page(self.db,'cam',start,end,as_of,(first[-1][2],first[-1][0]),3)
            self.assertEqual(first+second,rows)
            self.assertEqual(aq.next_recording(self.db,'cam',3,start.timestamp()+55,as_of)[0],5)
            self.assertEqual(aq.next_recording(self.db,'cam',2,start.timestamp()+90,as_of)[0],8)
            self.assertIsNone(aq.next_recording(self.db,'cam',8,start.timestamp()+1000,as_of))
