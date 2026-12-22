"""Offline reference and scale tests; SQLite is a test fixture, never a backend."""
import random
import sqlite3
import unittest
from sunhill_nvr import event_read, camera_events, object_events


class ReadFixture:
    def __init__(self):
        self.db=sqlite3.connect(':memory:')
        self.db.executescript('''CREATE TABLE cameras(id INTEGER PRIMARY KEY,name TEXT,enabled INTEGER);
        INSERT INTO cameras VALUES(1,'one',1),(2,'two',1);
        CREATE TABLE camera_permissions(user_id INTEGER,camera_id INTEGER,may_download INTEGER);
        INSERT INTO camera_permissions VALUES(3,1,0);
        CREATE TABLE event_markers(id INTEGER PRIMARY KEY,camera_id INTEGER,started_at INTEGER,ended_at INTEGER,last_seen INTEGER,event_type TEXT,source TEXT,zone TEXT,box_json TEXT,interval_end INTEGER GENERATED ALWAYS AS (COALESCE(ended_at,last_seen,started_at)) STORED,UNIQUE(camera_id,started_at,event_type,source));
        CREATE INDEX idx_event_camera_time ON event_markers(camera_id,started_at,id);
        CREATE INDEX idx_event_time ON event_markers(started_at,id);
        CREATE INDEX idx_event_interval_end ON event_markers(interval_end,started_at,camera_id);''')
    def execute(self,*args):return self.db.execute(*args)
    def begin_snapshot(self):self.db.execute('BEGIN')
    def rollback(self):self.db.rollback()
    def close(self):self.db.close()
    def insert(self,rows):
        self.db.executemany('INSERT OR IGNORE INTO event_markers(camera_id,started_at,ended_at,last_seen,event_type,source,zone,box_json) VALUES(?,?,?,?,?,?,?,?)',rows);self.db.commit()


def sample_rows(n, seed=322):
    rng=random.Random(seed)
    for i in range(n):
        cid=rng.randrange(1,3);start=rng.randrange(-40,3000);kind=rng.choice(('person','vehicle','motion','package'))
        source=rng.choice(('reolink','onvif-events','camera-object','home_assistant','nvr-motion','local-rule:test'))
        end=start+rng.randrange(0,200);last=end if rng.randrange(4) else None
        yield cid,start,end if rng.randrange(3) else None,last,kind,source,'test-zone','[0.1,0.2,0.3,0.4]'


class ReadTests(unittest.TestCase):
    def setUp(self):self.f=ReadFixture();self.addCleanup(self.f.close)
    def test_exact_legacy_cte_and_keyset_both_directions(self):
        self.f.insert(sample_rows(5000))
        self.f.insert([(1,-100,150,150,'person','reolink',None,None),(1,-50,20,20,'person','camera-object',None,None),(1,-30,None,30,'person','onvif-events',None,None),(1,-30,None,30,'person','camera-object',None,None)])
        exclusions="e.event_type NOT IN ('package','line_cross','intrusion','abandoned') AND e.source NOT IN ('nvr-motion','nvr-tamper','nvr-plate') AND e.source NOT LIKE 'local-rule:%'"
        for user,cid,kind in [((1,'admin','admin'),1,''),((1,'admin','admin'),None,''),((3,'viewer','viewer'),None,''),((3,'viewer','viewer'),1,'person'),((3,'viewer','viewer'),2,'')]:
            for desc in (False,True):
                order='DESC' if desc else 'ASC'
                sql=camera_events.day_events_sql()+f'SELECT e.id,e.started_at FROM day_events e WHERE {exclusions} AND '+camera_events.DAY_VISIBLE_EVENT_SQL
                args=[0,3000,0,0]
                if cid is not None:sql+=' AND e.camera_id=?';args.append(cid)
                if kind:sql+=' AND e.event_type=?';args.append(kind)
                if user[2]!='admin':sql+=' AND e.camera_id IN (SELECT camera_id FROM camera_permissions WHERE user_id=?)';args.append(user[0])
                expected=self.f.execute(sql+f' ORDER BY e.started_at {order},e.id {order}',args).fetchall()
                actual=[];cursor=None
                while True:
                    page=event_read.page(self.f,0,3000,user,cid=cid,kind=kind,cursor=cursor,limit=201,descending=desc)
                    actual.extend((r[0],r[1]) for r in page[:200])
                    if len(page)<=200:break
                    cursor=(page[199][1],page[199][0])
                self.assertEqual(actual,expected)
    def test_payload_and_crossing_midnight(self):
        self.f.insert([(1,98,105,105,'person','home_assistant','gate','[0.1,0.2,0.3,0.4]'),(1,99,99,99,'person','home_assistant',None,None),(1,100,100,100,'person','home_assistant',None,None),(2,100,100,100,'person','home_assistant',None,None)])
        page=event_read.page(self.f,100,200,(3,'viewer','viewer'))
        self.assertEqual([r[1] for r in page],[98,100]);self.assertEqual(page[0][5:],('gate','[0.1,0.2,0.3,0.4]',1,'one'))
        self.assertEqual([r[1] for r in event_read.page(self.f,100,200,(3,'viewer','viewer'),cursor=(98,page[0][0]))],[100])
    def test_actual_web_routes_dst_crossing_acl_and_payload(self):
        from datetime import datetime
        from unittest.mock import patch
        from sunhill_nvr.web import Application,APIError
        from sunhill_nvr import security
        first=int(datetime.fromisoformat('2026-10-24T22:00:00+00:00').timestamp())
        t0=int(datetime.fromisoformat('2026-10-25T00:30:00+00:00').timestamp());t1=t0+3600
        self.f.insert([(1,first-20,first+20,first+20,'person','home_assistant','gate',None),(1,t0,t0+1,t0+1,'person','camera-object',None,None),(1,t1,t1+3,t1+3,'person','camera-object',None,None),(2,t1,t1+1,t1+1,'person','home_assistant',None,None)])
        app=object.__new__(Application);app.timezone='Europe/Warsaw';app.request_origin=lambda _:'https://nvr.example'
        def request(path,query='date=2026-10-25'):
            with patch.object(security,'get_user',return_value=(3,'viewer','viewer','csrf')):
                status,result,_=app.dispatch(self.f,{'PATH_INFO':path,'REQUEST_METHOD':'GET','QUERY_STRING':query})
            self.assertEqual(status,'200 OK');return result['events']
        events=request('/api/cameras/1/events')
        self.assertEqual([e['timestamp'] for e in events],[first-20,t0,t1]);self.assertEqual(events[0]['day_timestamp'],first)
        self.assertEqual([e['fold'] for e in events],[None,0,1])
        all_events=request('/api/events','date=2026-10-25&type=person')
        self.assertEqual([e['timestamp'] for e in all_events],[t1,t0,first-20]);self.assertEqual({e['camera_name'] for e in all_events},{'one'})
        with self.assertRaises(APIError) as error:request('/api/cameras/2/events')
        self.assertEqual(error.exception.status,'403 Forbidden')

    def test_dense_50274_markers_no_truncation(self):
        self.f.insert((1,10+i,10+i,10+i,'person','camera-object',None,None) for i in range(50274))
        cursor=None;count=0
        while True:
            page=event_read.page(self.f,0,86400,(1,'admin','admin'),cid=1,cursor=cursor,limit=10001)
            count+=len(page[:10000])
            if len(page)<=10000:break
            cursor=(page[9999][1],page[9999][0])
        self.assertEqual(count,50274)


class ObjectTests(unittest.TestCase):
    def test_threshold_gaps_and_actual_endpoint(self):
        obj={'id':'A','kind':'person'};tracks=[]
        def observe(stamp,objects):
            nonlocal tracks
            tracks,out=object_events.advance(tracks,stamp,'native:onvif:one',objects)
            return out
        self.assertEqual(observe(1000,[obj]),[])
        self.assertEqual(observe(2000,[]),[])
        self.assertEqual(observe(2999,[obj]),[])
        self.assertEqual(observe(3000,[obj]),[('person',1,3)])
        self.assertEqual(observe(4000,[]),[])
        self.assertEqual(observe(5000,[obj]),[('person',1,5)])
        self.assertEqual(observe(7001,[obj]),[])
        self.assertEqual(observe(9001,[obj]),[('person',7,9)])
    def test_distinct_native_id_and_reconnect(self):
        tracks=[];one={'id':'1','kind':'person'};two={'id':'2','kind':'person'}
        for stamp,session,objects in [(1000,'native:onvif:a',[one]),(2000,'native:onvif:a',[two]),(3000,'native:onvif:a',[two]),(4000,'native:onvif:b',[one]),(5000,'native:onvif:b',[one])]:
            tracks,out=object_events.advance(tracks,stamp,session,objects);self.assertEqual(out,[])
        tracks,out=object_events.advance(tracks,6000,'native:onvif:b',[one]);self.assertEqual(out,[('person',4,6)])
    def test_untracked_class_and_fusion_stable_transport(self):
        a={'id':'0','kind':'person','tracked':False};b={'id':'baichuan:99','kind':'person','tracked':False}
        tracks,out=object_events.advance([],1000,'native:baichuan:sub:bc',[a]);self.assertEqual(out,[])
        tracks,out=object_events.advance(tracks,2000,'native:fused:sub:on:bc',[b]);self.assertEqual(out,[])
        tracks,out=object_events.advance(tracks,3000,'native:baichuan:sub:bc',[a]);self.assertEqual(out,[('person',1,3)])
        self.assertEqual(object_events.identity('native:onvif:on',{'id':'12','kind':'person'}),object_events.identity('native:fused:sub:on:bc',{'id':'onvif:12','kind':'person'}))
    def test_previous_unsaved_observation_bridges_history_gap(self):
        import json
        from unittest.mock import Mock,patch
        obj={'id':'A','kind':'person'};session='native:onvif:one'
        tracks,_=object_events.advance([],1000,session,[obj])
        old=json.dumps({'fingerprint':'fp','stamp':1000,'tracks':tracks})
        db=Mock();db.execute.return_value.fetchone.return_value=(old,)
        with patch.object(object_events.sql,'settings_set'):
            object_events.observe(db,1,'fp',3500,session,[obj],previous=(1800,session,[obj]))
        inserts=[c.args[1] for c in db.execute.call_args_list if c.args[0].startswith('INSERT INTO event_markers')]
        self.assertEqual(inserts,[(1,1,3,'person',3)])

    def test_two_objects_qualify_separately_and_no_late_extension(self):
        one={'id':'1','kind':'person'};two={'id':'2','kind':'person'}
        t,out=object_events.advance([],1000,'cam',[one]);self.assertEqual(out,[])
        t,out=object_events.advance(t,2000,'cam',[one,two]);self.assertEqual(out,[])
        t,out=object_events.advance(t,3000,'cam',[one,two]);self.assertEqual(out,[('person',1,3)])
        t,out=object_events.advance(t,4000,'cam',[two]);self.assertEqual(out,[('person',2,4)])
        t,out=object_events.advance(t,6001,'cam',[]);self.assertEqual((t,out),([],[]))


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.f=ReadFixture()
        self.addCleanup(self.f.close)

    def test_descending_page_does_not_buffer_the_day(self):
        from unittest.mock import patch
        self.f.insert((1,10+i,10+i,10+i,'person','camera-object',None,None) for i in range(50274))
        consumed=[]
        visible=event_read.visible
        def count(rows,maxima=None):
            def counted():
                for row in rows:
                    consumed.append(row[0])
                    yield row
            yield from visible(counted(),maxima)
        with patch.object(event_read,'visible',side_effect=count):
            rows=event_read.page(self.f,0,86400,(1,'admin','admin'),cid=1,limit=201,descending=True)
        self.assertEqual([x[0] for x in rows],list(range(50274,50274-201,-1)))
        self.assertLessEqual(len(consumed),256)

    def test_older_open_cover_hides_multiple_windows_and_oversize_ties(self):
        f=self.f
        f.insert([(1,-10,None,1500,'person','reolink',None,None)])
        f.insert((1,t,t,t,'person','camera-object',None,None) for t in range(1150))
        f.insert((1,5,5,5,'motion','external-'+str(i),None,None) for i in range(390))
        f.insert([(1,-20,1,1,'motion','home_assistant',None,None),
                  (1,5,5,5,'motion','onvif-events',None,None),
                  (1,5,5,5,'motion','reolink',None,None)])
        expected=f.execute(camera_events.day_events_sql()+' SELECT e.id FROM day_events e WHERE '+
            camera_events.DAY_VISIBLE_EVENT_SQL+' ORDER BY e.started_at,e.id',(0,2000,0,0)).fetchall()
        for descending in (False,True):
            cursor=None
            result=[]
            for _ in range(20):
                page=event_read.page(f,0,2000,(1,'admin','admin'),limit=51,descending=descending,cursor=cursor)
                result.extend((row[0],) for row in page[:50])
                if len(page)<=50:break
                cursor=page[49][1],page[49][0]
            self.assertEqual(result,expected[::-1] if descending else expected)
