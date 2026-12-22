"""Actual InnoDB tests for qualified object events and indexed archive reads."""
from unittest.mock import patch
from mariadb_fixture import NativeCase
from sunhill_nvr import camera_events, event_read, object_analytics as analytics, object_events, sql_dialect

URL='rtsp://192.168.1.2/main'

class Events322(NativeCase):
    def setUp(self):
        super().setUp()
        with self.db:
            self.db.execute("INSERT INTO cameras VALUES(1,'one','One',1),(2,'two','Two',1)")
            self.db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(1,?,'rtsp')",(URL,))
        guard=patch('sunhill_nvr.workers.writes_permitted',return_value=True);guard.start();self.addCleanup(guard.stop)

    def test_native_qualified_object_events_preserve_history(self):
        db=self.db;obj={'id':'7','kind':'person','box':[.1,.2,.3,.4]}
        def sample(t,objects,session='onvif:one'):
            self.assertTrue(analytics.snapshot(db,1,URL,t,objects,session,received=t))
        sample(1000,[obj]);sample(2000,[obj]);self.assertEqual(db.execute('SELECT COUNT(*) FROM event_markers').fetchone()[0],0)
        sample(3000,[obj]);sample(4000,[]);sample(5000,[obj])
        self.assertEqual(db.execute('SELECT started_at,ended_at,last_seen FROM event_markers').fetchall(),[(1,5,5)])
        self.assertEqual(db.execute('SELECT COUNT(*) FROM camera_metadata_history').fetchone()[0],5)
        # Same native ID after a reconnect is not the previous object's track.
        sample(6000,[obj],'onvif:two');sample(7000,[obj],'onvif:two')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM event_markers').fetchone()[0],1)
        sample(8000,[obj],'onvif:two')
        self.assertEqual(db.execute('SELECT started_at,ended_at FROM event_markers ORDER BY started_at').fetchall(),[(1,5),(6,8)])
        with db:camera_events.save_options(db,1,{'enabled':False,'types':['person']})
        self.assertIsNone(db.execute('SELECT value FROM system_settings WHERE `key`=?',(object_events.key(1),)).fetchone())
        sample(9000,[obj],'onvif:two')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM event_markers').fetchone()[0],2)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM camera_metadata_history').fetchone()[0],9)

    def test_native_indexed_event_pages_match_legacy_and_scale(self):
        db=self.db
        with db:
            rows=[(1,95,115,115,'person','reolink'),(1,99,110,110,'person','camera-object'),(1,100,None,110,'person','onvif-events'),(1,100,110,110,'person','home_assistant'),(2,100,110,110,'person','camera-object'),(1,110,116,116,'person','camera-object'),(1,112,112,112,'package','camera-object')]
            db.executemany('INSERT INTO event_markers(camera_id,started_at,ended_at,last_seen,event_type,source) VALUES(?,?,?,?,?,?)',rows)
        expected=sql_dialect.select_day_events(db,camera_events.day_events_sql(camera=True)+" SELECT e.id FROM day_events e WHERE e.event_type<>'package' AND "+camera_events.DAY_VISIBLE_EVENT_SQL+' ORDER BY e.started_at,e.id',(1,100,200,1,100,100)).fetchall()
        actual=[];cursor=None
        while True:
            page=event_read.page(db,100,200,(1,'admin','admin'),cid=1,cursor=cursor,limit=2)
            if not page:break
            actual.extend((r[0],) for r in page[:1]);cursor=(page[0][1],page[0][0])
            if len(page)==1:break
        self.assertEqual(actual,expected)
        with db:
            db.executemany('INSERT INTO event_markers(camera_id,started_at,ended_at,last_seen,event_type,source) VALUES(?,?,?,?,?,?)',((1,1000+i,1000+i,1000+i,'vehicle','camera-object') for i in range(50274)))
        cursor=None;seen=0
        while True:
            page=event_read.page(db,1000,87400,(1,'admin','admin'),cid=1,kind='vehicle',cursor=cursor,limit=10001)
            seen+=len(page[:10000])
            if len(page)<=10000:break
            cursor=(page[9999][1],page[9999][0])
        self.assertEqual(seen,50274)
        cursor=None
        for offset in (0,200):
            latest=event_read.page(db,1000,87400,(1,'admin','admin'),cid=1,kind='vehicle',
                                   cursor=cursor,limit=201,descending=True)
            self.assertEqual([r[1] for r in latest],list(range(51273-offset,51072-offset,-1)))
            cursor=(latest[199][1],latest[199][0])
