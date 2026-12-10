"""Camera-native alarm collection, without decoding or storing video.

Baichuan alarm state (31/33, 93 keepalive), CGI and independent ONVIF PullPoint.
Bounded independent native sessions per enabled standalone camera. Times are
server receipt times, not frame timestamps. No fabricated object positions.
"""
from __future__ import annotations
import contextlib
import json
import logging
import math
import select
import sqlite3
import threading
import time
from . import database, workers, onvif_events, native_capabilities, sql_dialect as sql
from .camera_control import Reolink, Unsupported
from .baichuan_control import Baichuan

TYPES=('person','vehicle','animal','motion','face','visitor','tamper','plate')
ALIASES={'people':'person','person':'person','vehicle':'vehicle','dog_cat':'animal','animal':'animal','face':'face','visitor':'visitor','tamper':'tamper','md':'motion'}
DEFAULT_MASK=255
SOURCE='reolink'
START_BATCH=8

# Keep a single presentation record for native intervals fully covered by a
# peer of the same class. For equal bounds use deterministic source priority
# across distinct sources; never hide an open interval behind a closed one. Partial overlaps,
# external integrations and plate numbers retain their original evidence.
VISIBLE_EVENT_SQL = """(e.source NOT IN ('camera-object','reolink','onvif-events') OR NOT EXISTS(
 SELECT 1 FROM event_markers alarm WHERE alarm.camera_id=e.camera_id AND alarm.event_type=e.event_type
 AND alarm.source IN ('camera-object','reolink','onvif-events') AND alarm.source<>e.source
 AND alarm.started_at<=e.started_at AND COALESCE(alarm.ended_at,alarm.last_seen,alarm.started_at)>=COALESCE(e.ended_at,e.last_seen,e.started_at)
 AND (e.ended_at IS NOT NULL OR alarm.ended_at IS NULL)
 AND (alarm.started_at<e.started_at OR COALESCE(alarm.ended_at,alarm.last_seen,alarm.started_at)>COALESCE(e.ended_at,e.last_seen,e.started_at)
 OR (alarm.ended_at IS NULL AND e.ended_at IS NOT NULL)
 OR (CASE alarm.source WHEN 'reolink' THEN 0 WHEN 'onvif-events' THEN 1 ELSE 2 END)<(CASE e.source WHEN 'reolink' THEN 0 WHEN 'onvif-events' THEN 1 ELSE 2 END))))"""


# Compute coverage by a prefix maximum per source instead of probing the
# materialized day for every candidate (quadratic on dense camera days).
DAY_VISIBLE_EVENT_SQL = "e.native_hidden=0"
_NATIVE_SOURCES = ('reolink', 'onvif-events', 'camera-object')


def _day_visibility_sql():
    maxima=[]; hidden=[]
    for i,source in enumerate(_NATIVE_SOURCES):
        for suffix,condition in (('all',''),('open',' AND ended_at IS NULL')):
            for scope,window in (('through','through_start'),('before','before_start')):
                maxima.append(f"MAX(COALESCE(ended_at,last_seen,started_at)) FILTER (WHERE source='{source}'{condition}) OVER {window} AS m{i}_{suffix}_{scope}")
        # Open candidates may only be covered by open alarms. For closed
        # candidates an open alarm wins even when both bounds are equal.
        end='COALESCE(ended_at,last_seen,started_at)'
        higher=f"source IN ({','.join(repr(x) for x in _NATIVE_SOURCES[i+1:])})" if i+1<len(_NATIVE_SOURCES) else '0'
        def covered(suffix):
            through=f'm{i}_{suffix}_through';before=f'm{i}_{suffix}_before'
            return f'({before}>={end} OR {through}>{end} OR ({through}>={end} AND {higher}))'
        hidden.append(f"(source<>'{source}' AND (CASE WHEN ended_at IS NULL THEN {covered('open')} ELSE ({covered('all')} OR m{i}_open_through>={end}) END))")
    return ','.join(maxima), ' OR '.join(hidden)



def day_candidates(camera=False):
    """Disjoint indexed ranges; include intervals crossing midnight without scanning history."""
    scope='camera_id=? AND ' if camera else ''
    return (f'SELECT id FROM event_markers WHERE {scope}started_at>=? AND started_at<? '
            f'UNION ALL SELECT id FROM event_markers INDEXED BY idx_event_interval_end WHERE {scope}started_at<? '
            'AND COALESCE(ended_at,last_seen,started_at)>=?')


def _mariadb_day_events_sql(camera=False):
    scope='camera_id=? AND ' if camera else ''
    candidates=(f'SELECT id FROM event_markers WHERE {scope}started_at>=? AND started_at<? '
                f'UNION ALL SELECT id FROM event_markers WHERE {scope}started_at<? AND interval_end>=?')
    _,hidden=_day_visibility_sql()
    grouped=[];windows=[];aliases=[]
    for i,source in enumerate(_NATIVE_SOURCES):
        for suffix,condition in (('all',''),('open',' AND ended_at IS NULL')):
            name=f'm{i}_{suffix}'
            grouped.append(f"MAX(CASE WHEN source='{source}'{condition} THEN COALESCE(ended_at,last_seen,started_at) END) AS {name}")
            for scope_name,frame in (('through','CURRENT ROW'),('before','1 PRECEDING')):
                alias=f'{name}_{scope_name}'
                windows.append(f'MAX({name}) OVER (PARTITION BY camera_id,event_type ORDER BY started_at ROWS BETWEEN UNBOUNDED PRECEDING AND {frame}) AS {alias}')
                aliases.append('w.'+alias)
    native="source IN ('reolink','onvif-events','camera-object')"
    return ('WITH day_candidates AS (SELECT e.* FROM ('+candidates+') candidate JOIN event_markers e ON e.id=candidate.id), '
            'start_groups AS (SELECT camera_id,event_type,started_at,'+','.join(grouped)+' FROM day_candidates WHERE '+native+
            ' GROUP BY camera_id,event_type,started_at), '
            'start_windows AS (SELECT camera_id,event_type,started_at,'+','.join(windows)+' FROM start_groups), '
            'native_coverage AS (SELECT d.id,d.source,d.started_at,d.ended_at,d.last_seen,'+','.join(aliases)+
            ' FROM day_candidates d JOIN start_windows w ON w.camera_id=d.camera_id AND w.event_type=d.event_type AND w.started_at=d.started_at WHERE d.'+native+'), '
            'native_visibility AS (SELECT id,CASE WHEN '+hidden+' THEN 1 ELSE 0 END AS native_hidden FROM native_coverage), '
            'day_events AS (SELECT d.*,COALESCE(v.native_hidden,0) AS native_hidden FROM day_candidates d LEFT JOIN native_visibility v ON v.id=d.id) ')


def day_events_sql(camera=False, *, mariadb=False):
    if mariadb:return _mariadb_day_events_sql(camera)

    # Preserve the exact day scope, including intervals crossing midnight.
    # GROUPS distinguishes strictly earlier starts from equal starts. All
    # sources are considered before the caller applies filters or a cursor.
    maxima,hidden=_day_visibility_sql()
    return ('WITH day_candidates AS MATERIALIZED (SELECT e.* FROM ('
            + day_candidates(camera) + ') candidate JOIN event_markers e ON e.id=candidate.id), '
            'native_coverage AS (SELECT id,source,started_at,ended_at,last_seen,' + maxima +
            " FROM day_candidates WHERE source IN ('reolink','onvif-events','camera-object') "
            'WINDOW through_start AS (PARTITION BY camera_id,event_type ORDER BY started_at GROUPS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW), '
            'before_start AS (PARTITION BY camera_id,event_type ORDER BY started_at GROUPS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)), '
            'native_visibility AS MATERIALIZED (SELECT id,CASE WHEN '+hidden+' THEN 1 ELSE 0 END AS native_hidden FROM native_coverage), '
            'day_events AS MATERIALIZED (SELECT d.*,COALESCE(v.native_hidden,0) AS native_hidden '
            'FROM day_candidates d LEFT JOIN native_visibility v ON v.id=d.id) ')


def normalize_box(value):
    if not isinstance(value,list) or len(value)!=4 or any(type(n) not in (int,float) or not 0<=n<=1 or not math.isfinite(n) for n in value):raise ValueError('invalid box')
    x,y,w,h=value
    if min(x,y)<0 or min(w,h)<=0 or x+w>1.000000001 or y+h>1.000000001:raise ValueError('invalid box')
    return value


def options(db,cid):
    row=db.execute('SELECT enabled,mask,retention_days FROM camera_event_options WHERE camera_id=?',(cid,)).fetchone()
    enabled,mask,days=row or (1,DEFAULT_MASK,365)
    status=db.execute('SELECT transport,state,checked_at,supported FROM camera_event_status WHERE camera_id=?',(cid,)).fetchone()
    from . import native_capabilities
    supported=native_capabilities.supported(db,cid)
    return {'enabled':bool(enabled),'types':list(TYPES),'supported':[t for t in TYPES if t in supported],'retention_policy':'archive',
            'status':{'transport':status[0],'state':status[1],'checked_at':status[2],'supported':json.loads(status[3])} if status else None}


def save_options(db,cid,data):
    if set(data) not in ({'enabled','types'},{'enabled','types','retention_days'}) or type(data['enabled']) is not bool or not isinstance(data['types'],list) or any(not isinstance(t,str) or t not in TYPES for t in data['types']) or len(set(data['types']))!=len(data['types']) or ('retention_days' in data and (type(data['retention_days']) is not int or not 1<=data['retention_days']<=3650)):raise ValueError('invalid options')
    mask=DEFAULT_MASK
    if not sql.lock_camera(db,cid):raise ValueError('unknown camera')
    sql.upsert(db,'camera_event_options',('camera_id', 'enabled', 'mask', 'retention_days'),('camera_id',),('enabled', 'mask', 'retention_days'),(cid,int(data['enabled']),mask,365))


def parse_push(root):
    if root is None:return {}
    for alarm in root.findall('.//AlarmEvent'):
        if alarm.findtext('channelId')!='0':continue
        status=alarm.findtext('status');ai=alarm.findtext('AItype')
        result={}
        if status is not None:
            active=set(status.lower().replace(' ','').split(','))
            result.update({t:raw in active for raw,t in [('md','motion'),('visitor','visitor'),('tamper','tamper')]})
        if ai is not None:
            active={ALIASES[v] for v in ai.lower().replace(' ','').split(',') if v in ALIASES}
            result.update({t:t in active for t in ('person','vehicle','animal','face')})
        return result
    return {}


def parse_cgi(value):
    if not isinstance(value,dict) or value.get('channel',0)!=0:return {}
    result={}
    for raw,kind in ALIASES.items():
        row=value.get(raw)
        if isinstance(row,dict) and row.get('support')==1 and row.get('alarm_state') in (0,1):result[kind]=bool(row['alarm_state'])
    return result


def snapshot(db,cid,url,states,transport,now=None,*,expected_fingerprint=None,active_transports=None):
    """Persist transitions atomically, recheck camera identity and options.

    Open events are closed at last observation on a gap, not fabricated as
    continuous detection across a restart. No repeated writes for stable idle.
    """
    now=int(time.time() if now is None else now)
    source='onvif-events' if transport=='onvif-events' else SOURCE
    if not workers.writes_permitted():return False
    with db:
        if not sql.begin_camera_write(db,cid):return False
        row=db.execute('SELECT c.enabled,d.main_url FROM cameras c JOIN camera_details d ON c.id=d.camera_id WHERE c.id=?',(cid,)).fetchone()
        if row!=(1,url) or (expected_fingerprint is not None and native_capabilities.key(db,cid)!=expected_fingerprint):return False
        cfg=options(db,cid)
        if not cfg['enabled']:return False
        active={r[0]:(r[1],r[2],r[3]) for r in db.execute("SELECT event_type,id,started_at,last_seen FROM event_markers WHERE camera_id=? AND source=? AND ended_at IS NULL",(cid,source))}
        selected=set(cfg['types'])
        for kind,(eid,start,last) in active.items():
            if kind not in selected or states.get(kind) is False or (last is not None and now-last>90):
                end=max(start,last or start) if kind not in selected or (last is not None and now-last>90) else max(start,now)
                db.execute('UPDATE event_markers SET ended_at=? WHERE id=?',(end,eid))
        # Re-query after closures. A single event per camera/type at a time.
        active={r[0]:(r[1],r[2]) for r in db.execute("SELECT event_type,id,last_seen FROM event_markers WHERE camera_id=? AND source=? AND ended_at IS NULL",(cid,source))}
        for kind,state in states.items():
            if kind not in selected or state is not True:continue
            if kind in active:
                eid,last=active[kind]
                if last is None or now-last>=15:db.execute('UPDATE event_markers SET last_seen=? WHERE id=?',(now,eid))
            else:sql.insert_once(db,'event_markers',('camera_id', 'started_at', 'event_type', 'source', 'last_seen'),('camera_id', 'started_at', 'event_type', 'source'),(cid,now,kind,source,now))
        native_capabilities.record(db,cid,(({k for k,v in states.items() if v} if transport=='baichuan' else set(states)) & set(TYPES)) | ({'reolink_alarms'} if transport in ('baichuan','cgi') else set()))
        previous=cfg['status']
        active_transport='+'.join(sorted(active_transports)) if active_transports is not None else transport
        evidence=({k for k,v in states.items() if v} if transport=='baichuan' else set(states)) & set(TYPES)
        supported=sorted(evidence | set(previous['supported'] if previous and previous['state']=='active' and (active_transports is not None or previous['transport']==transport) else []))
        if not previous or previous['state']!='active' or previous['transport']!=active_transport or now-previous['checked_at']>=30 or supported!=previous['supported']:
            sql.upsert(db,'camera_event_status',('camera_id', 'transport', 'state', 'checked_at', 'supported'),('camera_id',),('transport', 'state', 'checked_at', 'supported'),(cid,active_transport,'active',now,json.dumps(supported)))
    return True


def offline(db,cid,url,state='unavailable',*,expected_fingerprint=None,transport=None,active_transports=()):
    if not workers.writes_permitted():return
    with db:
        if not sql.begin_camera_write(db,cid):return
        if db.execute('SELECT main_url FROM camera_details WHERE camera_id=?',(cid,)).fetchone()!=(url,) or (expected_fingerprint is not None and native_capabilities.key(db,cid)!=expected_fingerprint):return
        sources=(SOURCE,'onvif-events') if transport is None else ('onvif-events',)*2 if transport=='onvif-events' else (SOURCE,)*2
        greatest=sql.choose(db,"MAX","GREATEST")
        db.execute(f"UPDATE event_markers SET ended_at={greatest}(started_at,COALESCE(last_seen,started_at)) WHERE camera_id=? AND source IN (?,?) AND ended_at IS NULL",(cid,*sources))
        if active_transports:
            db.execute('UPDATE camera_event_status SET transport=?,state=? WHERE camera_id=?',('+'.join(sorted(active_transports)),'active',cid))
        else:
            sql.upsert(db,'camera_event_status',('camera_id', 'transport', 'state', 'checked_at', 'supported'),('camera_id',),('transport', 'state', 'checked_at', 'supported'),(cid,'',state,int(time.time()),'[]'))


def push_session(url,stop,emit):
    client=Reolink(url)
    with Baichuan(client.ip,client.username,client.password) as native:
        states={}
        def pushed(root):
            states.update(parse_push(root))
            if states:emit(states.copy(),'baichuan')
        native.deadline=time.monotonic()+5
        native.request(31,push_channel=True,on_push=pushed)
        # Verify the transport even before the first alarm arrives.
        emit({},'baichuan'); next_ping=time.monotonic()+8
        while not stop.is_set() and workers.writes_permitted():
            if time.monotonic()>=next_ping:
                native.deadline=time.monotonic()+5;native.request(93,on_push=pushed)
                emit(states.copy(),'baichuan');next_ping=time.monotonic()+8
            if select.select([native.sock],[],[],1)[0]:
                native.deadline=time.monotonic()+5
                cmd,mid,status,kind,raw=native.read_frame()
                if cmd==33 and status in (0,200):pushed(native.decode_body(raw,mid))


def cgi_session(url,stop,emit):
    with Reolink(url) as client:
        if not isinstance(client,Reolink):raise Unsupported('CGI unavailable')
        while not stop.is_set() and workers.writes_permitted():
            client.deadline=time.monotonic()+7
            try:states=parse_cgi(client.get('GetAiState',action=0)['value'])
            except Unsupported:states={}
            try:
                md=client.get('GetMdState',action=0)['value'].get('state')
                if md in (0,1):states['motion']=bool(md)
            except Unsupported:pass
            if not states:raise Unsupported('no alarm states')
            emit(states,'cgi');stop.wait(3)


def run_camera(config,cid,url,stop,fingerprint=None):
    try:
        with contextlib.closing(database.open_db(database.target(config))) as db:offline(db,cid,url,expected_fingerprint=fingerprint)
    except (OSError,ValueError,*database.DB_ERRORS):pass
    lock=threading.Lock();active=set()
    def stopped():return stop.is_set() or not workers.writes_permitted()
    def emit(states,transport):
        if stopped():raise InterruptedError()
        with lock:
            with contextlib.closing(database.open_db(database.target(config))) as db:
                if not snapshot(db,cid,url,states,transport,expected_fingerprint=fingerprint,active_transports=active|{transport}):raise InterruptedError()
            active.add(transport)
    def disconnect(transport):
        with lock:
            active.discard(transport)
            try:
                with contextlib.closing(database.open_db(database.target(config))) as db:offline(db,cid,url,expected_fingerprint=fingerprint,transport=transport,active_transports=active)
            except (OSError,ValueError,*database.DB_ERRORS):pass
    def onvif_loop():
        while not stopped():
            try:
                with contextlib.closing(database.open_db(database.target(config))) as db:
                    target=db.execute('SELECT main_url,onvif_url,onvif_username,onvif_password,onvif_auth FROM camera_details WHERE camera_id=? AND main_url=?',(cid,url)).fetchone()
                if target and target[1]:onvif_events.run(target,stop,emit)
            except InterruptedError:stop.set();break
            except (OSError,ValueError,TypeError,*database.DB_ERRORS,onvif_events.ET.ParseError,onvif_events.http.client.HTTPException):pass
            finally:disconnect('onvif-events')
            if not stopped():stop.wait(20)
    with contextlib.closing(database.open_db(database.target(config))) as db:
        configured=db.execute('SELECT onvif_url FROM camera_details WHERE camera_id=? AND main_url=?',(cid,url)).fetchone()
    child=None
    if configured and configured[0]:
        child=threading.Thread(target=onvif_loop,daemon=True);child.start()
    try:
        while not stopped():
            for transport,session in (('baichuan',push_session),('cgi',cgi_session)):
                if stopped():break
                try:session(url,stop,emit)
                except InterruptedError:stop.set();break
                except (OSError,ValueError,*database.DB_ERRORS):pass
                finally:disconnect(transport)
            if not stopped():stop.wait(20)
    finally:
        stop.set()
        if child is not None:child.join()

def supervise(config,stop):
    """Run next to existing health worker, no extra install dependencies."""
    children={};last_started=0
    try:
        while not stop.is_set():
            try:
                with contextlib.closing(database.open_db(database.target(config))) as db:
                    rows=db.execute('SELECT c.id,d.main_url FROM cameras c JOIN camera_details d ON c.id=d.camera_id LEFT JOIN camera_event_options o ON o.camera_id=c.id WHERE c.enabled=1 AND COALESCE(o.enabled,1)=1 ORDER BY c.id').fetchall() if workers.writes_permitted() else []
                    wanted={cid:(url,native_capabilities.key(db,cid)) for cid,url in rows}
                for cid,(spec,cancel,thread) in list(children.items()):
                    if wanted.get(cid)!=spec:cancel.set()
                    if not thread.is_alive():del children[cid]
                started=0
                for cid in sorted(wanted,key=lambda cid:(cid<=last_started,cid)):
                    url,fingerprint=wanted[cid]
                    if cid in children:continue
                    if started>=START_BATCH:break
                    started+=1;last_started=cid
                    cancel=threading.Event();thread=threading.Thread(target=run_camera,args=(config,cid,url,cancel,fingerprint),daemon=True)
                    try:thread.start()
                    except RuntimeError:
                        logging.warning('Native alarm worker: thread capacity unavailable');break
                    children[cid]=((url,fingerprint),cancel,thread)
            except (OSError,ValueError,*database.DB_ERRORS) as exc:logging.warning('Camera event worker: %s',type(exc).__name__)
            stop.wait(5)
    finally:
        for _,cancel,_ in children.values():cancel.set()
