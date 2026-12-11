"""Archive deduplication: preserve old semantics with day-scoped indexed candidates."""
import sqlite3
import time
import unittest
from sunhill_nvr import database, security, camera_events as events


class DayEventQueryTests(unittest.TestCase):
    def test_day_query_equivalence_and_index(self):
        with sqlite3.connect(':memory:') as db:
            security.initialize(db);database.migrate(db)
            db.executemany('INSERT INTO cameras VALUES(?,?,?,1)', [(1,'a','a'),(2,'b','b')])
            first=500000;last=first+86400
            # Closed/open, equal/partial coverage, crossing midnight, other camera and integration.
            rows=[(1,first-20,first+30,'person','reolink',first+30),
                  (1,first-10,first+20,'person','camera-object',first+20),
                  (1,first+1,None,'person','onvif-events',first+15),
                  (1,first+1,first+15,'person','camera-object',first+15),
                  (1,first+2,first+40,'person','camera-object',first+40),
                  (1,first+2,first+40,'person','home_assistant',first+40),
                  (2,first+2,first+40,'person','camera-object',first+40)]
            # More data outside the requested day on both sides.
            rows += [(1,i*20,i*20+8,'vehicle','reolink',i*20+8) for i in range(10000)]
            rows += [(1,last+i*20,last+i*20+8,'vehicle','reolink',last+i*20+8) for i in range(10000)]
            rows += [(1,first+100+i*20,first+108+i*20,'vehicle','camera-object',first+108+i*20) for i in range(300)]
            db.executemany('INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source,last_seen) VALUES(?,?,?,?,?,?)',rows)
            for scoped in (False,True):
                old='SELECT e.id FROM event_markers e WHERE '+('e.camera_id=? AND ' if scoped else '')+'(e.started_at>=? OR COALESCE(e.ended_at,e.last_seen,e.started_at)>=?) AND e.started_at<? AND '+events.VISIBLE_EVENT_SQL+' ORDER BY e.started_at,e.id'
                args=((1,) if scoped else ())+(first,first,last)
                new=events.day_events_sql(scoped)+'SELECT e.id FROM day_events e WHERE '+events.DAY_VISIBLE_EVENT_SQL+' ORDER BY e.started_at,e.id'
                newargs=(1,first,last,1,first,first) if scoped else (first,last,first,first)
                # Capture old plan without the new indexes, then apply migration again.
                db.execute('DROP INDEX idx_event_interval_end');db.execute('DROP INDEX idx_event_object_recent');db.execute('DELETE FROM schema_migrations WHERE version=16');db.commit()
                t=time.perf_counter();expected=db.execute(old,args).fetchall();old_ms=(time.perf_counter()-t)*1000
                database.migrate(db)
                t=time.perf_counter();actual=db.execute(new,newargs).fetchall();new_ms=(time.perf_counter()-t)*1000
                self.assertEqual(expected,actual)
                plan=' '.join(str(row) for row in db.execute('EXPLAIN QUERY PLAN '+new,newargs))
                self.assertIn('idx_event_interval_end',plan);self.assertIn('MATERIALIZE day_events',plan)
                print(f'event query {"camera" if scoped else "global"}: {old_ms:.2f} -> {new_ms:.2f} ms ({len(actual)} rows)')
            self.assertIn('idx_event_object_recent',str(db.execute("EXPLAIN QUERY PLAN SELECT id,ended_at FROM event_markers WHERE camera_id=1 AND event_type='vehicle' AND source='camera-object' ORDER BY started_at DESC LIMIT 1").fetchall()))

    def test_dense_day_matches_144_on_every_page(self):
        import random
        rng=random.Random(1445)
        with sqlite3.connect(':memory:') as db:
            security.initialize(db);database.migrate(db)
            db.executemany('INSERT INTO cameras VALUES(?,?,?,1)',[(1,'a','a'),(2,'b','b')])
            first=500000;last=first+86400
            rows=[]
            for i in range(6000):
                c=rng.choice((1,2));start=first+rng.randrange(-40,3000)
                kind=rng.choice(('person','vehicle'));source=rng.choice(('reolink','onvif-events','camera-object','home_assistant'))
                end=start+rng.randrange(0,200);closed=rng.choice((True,True,False))
                rows.append((c,start,end if closed else None,kind,source,end if rng.randrange(4) else None))
            rows += [(1,first-100,first+100,'motion','reolink',None),
                     (1,first-100,first+100,'motion','onvif-events',None),
                     (1,first-100,None,'motion','camera-object',first+100),
                     (1,first-90,None,'motion','reolink',first+100),
                     (1,first-80,first+101,'motion','onvif-events',None),
                     (1,first-100,first+100,'motion','home_assistant',None)]
            db.executemany('INSERT OR IGNORE INTO event_markers(camera_id,started_at,ended_at,event_type,source,last_seen) VALUES(?,?,?,?,?,?)',rows)
            for scoped in (False,True):
                args=(1,first,last,1,first,first) if scoped else (first,last,first,first)
                old_cte='WITH day_events AS MATERIALIZED (SELECT e.* FROM ('+events.day_candidates(scoped)+') candidate JOIN event_markers e ON e.id=candidate.id) '
                old_vis=events.VISIBLE_EVENT_SQL.replace('FROM event_markers alarm','FROM day_events alarm')
                new_cte=events.day_events_sql(scoped)
                for order in ('ASC','DESC'):
                    op='>' if order=='ASC' else '<'
                    suffix=f' ORDER BY e.started_at {order},e.id {order}'
                    common='SELECT e.started_at,e.id FROM day_events e WHERE '
                    start=time.perf_counter();expected=db.execute(old_cte+common+old_vis+suffix,args).fetchall();old_ms=(time.perf_counter()-start)*1000
                    start=time.perf_counter();actual=db.execute(new_cte+common+events.DAY_VISIBLE_EVENT_SQL+suffix,args).fetchall();new_ms=(time.perf_counter()-start)*1000
                    self.assertEqual(expected,actual)
                    result=[];cursor=None
                    while True:
                        condition=f' AND (e.started_at{op}? OR (e.started_at=? AND e.id{op}?))' if cursor else ''
                        page=db.execute(new_cte+common+events.DAY_VISIBLE_EVENT_SQL+condition+suffix+' LIMIT 201',args+((cursor[0],cursor[0],cursor[1]) if cursor else ())).fetchall()
                        result.extend(page[:200])
                        if len(page)<=200:break
                        cursor=page[199]
                    self.assertEqual(expected,result)
                    print(f'1.4.4 comparison scoped={scoped} {order}: {old_ms:.2f} -> {new_ms:.2f} ms ({len(actual)} rows)')
