"""Camera-native object observations.

This module does not infer identities from native metadata or create frames when camera data is absent.
Tracks are scoped to one RTSP session; no cross-camera re-identification.
"""
from __future__ import annotations
import contextlib
import json
import threading
import time
import secrets
import logging
import http.client
import xml.etree.ElementTree as ET
from . import database, workers, onvif_metadata, native_capabilities, baichuan_metadata, device_diagnosis, object_events, sql_dialect as sql

from .observation_rate import ObservationRate, signature as observation_signature

START_BATCH=8


def validate(data):
    if not isinstance(data,dict) or not {'enabled','rules'}<=set(data)<={'enabled','rules','retention_days','source_mode'} or type(data['enabled']) is not bool or data['rules']!=[] or data.get('source_mode','auto')!='auto' or ('retention_days' in data and (type(data['retention_days']) is not int or not 1<=data['retention_days']<=30)):
        raise ValueError('only camera-native metadata is supported')
    return data


def options(db,cid):
    row=db.execute('SELECT enabled,retention_days,rules_json,source_mode FROM camera_metadata_options WHERE camera_id=?',(cid,)).fetchone()
    result={'enabled':bool(row[0]),'retention_policy':'archive','rules':[],'source_mode':'auto'} if row else {'enabled':True,'retention_policy':'archive','rules':[],'source_mode':'auto'}
    status=db.execute('SELECT state,checked_ms FROM camera_metadata_status WHERE camera_id=?',(cid,)).fetchone()
    result['status']={'state':status[0],'checked_ms':status[1]} if status else None
    result['supported']=sorted(native_capabilities.supported(db,cid))
    return result


def save_options(db,cid,data):
    validate(data)
    mode='auto'
    if not sql.lock_camera(db,cid):raise ValueError('unknown camera')
    sql.upsert(db,'camera_metadata_options',('camera_id', 'enabled', 'retention_days', 'rules_json', 'source_mode'),('camera_id',),('enabled', 'retention_days', 'rules_json', 'source_mode'),(cid,int(data['enabled']),7,json.dumps(data['rules'],separators=(',',':')),mode))
    if not data['enabled']:
        object_events.reset(db,cid)
        db.execute('DELETE FROM camera_metadata_latest WHERE camera_id=?',(cid,));db.execute('DELETE FROM camera_metadata_status WHERE camera_id=?',(cid,))


def clear_current(db,cid):
    """Invalidate current observations atomically with a changed camera target."""
    sql.lock_camera(db,cid)
    object_events.reset(db,cid)
    db.execute('DELETE FROM camera_metadata_latest WHERE camera_id=?',(cid,))
    db.execute('DELETE FROM camera_metadata_status WHERE camera_id=?',(cid,))


def status(db,cid,url,state,*,expected_fingerprint=None):
    if not workers.writes_permitted():return False
    with db:
        if not sql.begin_camera_write(db,cid):return False
        if expected_fingerprint is not None and native_capabilities.key(db,cid)!=expected_fingerprint:return False
        if db.execute('SELECT d.main_url,c.enabled,COALESCE(o.enabled,1) FROM camera_details d JOIN cameras c ON c.id=d.camera_id LEFT JOIN camera_metadata_options o ON o.camera_id=c.id WHERE c.id=?',(cid,)).fetchone()!=(url,1,1):return False
        sql.upsert(db,'camera_metadata_status',('camera_id', 'state', 'checked_ms'),('camera_id',),('state', 'checked_ms'),(cid,state,int(time.time()*1000)))
        if state!='active':
            object_events.reset(db,cid)
            db.execute('DELETE FROM camera_metadata_latest WHERE camera_id=?',(cid,))
    return True


def snapshot(db,cid,url,stamp,objects,session,received=None, *, source="active",expected_fingerprint=None,evidence=None):
    if source!='active':return False
    session='native:'+session.removeprefix('native:')
    objects=[o for o in objects if o['kind']!='package' and o.get('label')!='foreground_change']
    received=int(time.time()*1000) if received is None else received
    # Camera clocks must agree with the NVR recording clock; do not move detections to invented times.
    if abs(stamp-received)>30000:return False
    if not workers.writes_permitted():raise InterruptedError()
    with db:
        if not sql.begin_camera_write(db,cid):raise InterruptedError()
        fingerprint=native_capabilities.key(db,cid)
        if expected_fingerprint is not None and fingerprint!=expected_fingerprint:raise InterruptedError()
        if db.execute('SELECT d.main_url,c.enabled,COALESCE(o.enabled,1) FROM camera_details d JOIN cameras c ON c.id=d.camera_id LEFT JOIN camera_metadata_options o ON o.camera_id=c.id WHERE c.id=?',(cid,)).fetchone()!=(url,1,1):raise InterruptedError()
        current=db.execute('SELECT stamp_ms,session,received_ms,objects_json FROM camera_metadata_latest WHERE camera_id=?',(cid,)).fetchone()
        if current and received-current[2]<=3000 and (stamp<current[0] or (current[1]==session and stamp==current[0] and evidence is None)):return False
        if evidence is not None:
            if evidence:native_capabilities.record(db,cid,evidence,fingerprint=fingerprint)
        elif objects:
            native_capabilities.record(db,cid,({'baichuan_boxes','baichuan_'+session.split(':')[2]+'_boxes'} if session.startswith(('native:baichuan:sub:','native:baichuan:main:')) else set())|{'boxes'}|{o['kind'] for o in objects if o['kind'] not in ('object','plate')}|({'plate'} if any(o.get('plate_number') for o in objects) else set()),fingerprint=fingerprint)
        raw=json.dumps(objects,separators=(',',':'))
        sql.upsert(db,'camera_metadata_latest',('camera_id', 'stamp_ms', 'received_ms', 'objects_json', 'session'),('camera_id',),('stamp_ms', 'received_ms', 'objects_json', 'session'),(cid,stamp,received,raw,session))
        sql.upsert(db,'camera_metadata_status',('camera_id', 'state', 'checked_ms'),('camera_id',),('state', 'checked_ms'),(cid,source,received))
        # At most one historical nonempty observation per second, plus the first empty observation.
        last=db.execute('SELECT stamp_ms,objects_json,session FROM camera_metadata_history WHERE camera_id=? ORDER BY stamp_ms DESC LIMIT 1',(cid,)).fetchone()
        def signature(items):
            return {(o['id'],o['kind'],o.get('plate_number'),o.get('label'),o.get('identity')) for o in items}
        if (last is None and objects) or (last and stamp>=last[0] and (last[2]!=session or signature(objects)!=signature(json.loads(last[1])) or (objects and stamp-last[0]>=1000))):
            if evidence is None:
                sql.insert_once(db,'camera_metadata_history',('camera_id', 'stamp_ms', 'objects_json', 'session'),('camera_id', 'stamp_ms'),(cid,stamp,raw,session))
            else:
                sql.upsert(db,'camera_metadata_history',('camera_id', 'stamp_ms', 'objects_json', 'session'),('camera_id', 'stamp_ms'),('objects_json', 'session'),(cid,stamp,raw,session))
            # Qualify class markers on native samples; raw history above stays unchanged.
            if db.execute('SELECT COALESCE((SELECT enabled FROM camera_event_options WHERE camera_id=?),1)',(cid,)).fetchone()[0]:
                previous=(current[0],current[1],json.loads(current[3])) if current else None
                object_events.observe(db,cid,fingerprint,stamp,session,objects,previous=previous)
                seconds=stamp//1000
                if any(o.get('plate_number') for o in objects):
                    sql.insert_once(db,'event_markers',('camera_id', 'started_at', 'ended_at', 'event_type', 'source', 'last_seen'),('camera_id', 'started_at', 'event_type', 'source'),(cid,seconds,seconds,'plate','camera-plate',seconds))
    return True


def public_objects(raw):
    # Only camera-native observations; never expose old locally generated face IDs.
    return [{k:v for k,v in o.items() if k not in ('face_profile','face_label')} for o in json.loads(raw) if o['kind']!='package' and o.get('label')!='foreground_change']

def live(db,user,now=None):
    now=int(time.time()*1000) if now is None else now
    if not user:return {}
    # Enforce camera permissions inside the same query as the observations.
    # The existing live permission is membership, not may_download.
    rows=db.execute("""SELECT l.camera_id,l.stamp_ms,l.objects_json,l.session,l.received_ms
        FROM camera_metadata_latest l LEFT JOIN camera_metadata_options o ON o.camera_id=l.camera_id
        JOIN cameras c ON c.id=l.camera_id WHERE c.enabled=1 AND COALESCE(o.enabled,1)=1
        AND l.session LIKE 'native:%' AND l.received_ms BETWEEN ? AND ?
        AND (?='admin' OR EXISTS(SELECT 1 FROM camera_permissions p WHERE p.user_id=? AND p.camera_id=l.camera_id))""",(now-3000,now+1000,user[2],user[0]))
    return {str(cid):{'stamp_ms':stamp,'objects':public_objects(raw),'session':session,'received_ms':received,'sampled_at_ms':now} for cid,stamp,raw,session,received in rows}

def history(db,cid,stamp,user=None):
    # Read each side using the existing (camera_id, stamp_ms) key. A busy
    # camera must not consume the whole response before reaching the playhead.
    prefix="SELECT stamp_ms,objects_json,session FROM camera_metadata_history WHERE camera_id=? AND session LIKE 'native:%' AND "
    before=list(db.execute(prefix+"stamp_ms>=? AND stamp_ms<=? ORDER BY stamp_ms DESC LIMIT 64",(cid,stamp-5000,stamp)))
    after=list(db.execute(prefix+"stamp_ms>? AND stamp_ms<=? ORDER BY stamp_ms LIMIT 64",(cid,stamp,stamp+5000)))
    return [{'stamp_ms':t,'objects':public_objects(raw),'session':session} for t,raw,session in list(reversed(before))+after]


def overlap(a,b):
    """Intersection over union of two normalized camera-provided rectangles."""
    x,y,w,h=a;u,v,q,r=b
    inter=max(0,min(x+w,u+q)-max(x,u))*max(0,min(y+h,v+r)-max(y,v))
    union=w*h+q*r-inter
    return inter/union if union>0 else 0


def merge_objects(onvif,native):
    """Suppress probable duplicate display boxes, not objects within a source.

    Keep ONVIF records intact (including plate data and real tracking IDs).
    Match one-to-one, only equal classes and strong geometric overlap. Never
    transfer identity or infer a class from the other transport.
    """
    left=[dict(o,id='onvif:'+o['id']) for o in onvif]
    right=[dict(o,id='baichuan:'+o['id'],tracked=False) for o in native]
    # Limit quadratic matching work for exceptionally crowded metadata frames.
    # Keep every box if the comparison budget would be exceeded.
    if len(left)*len(right)>65536:return left+right
    pairs=sorted(((overlap(a['box'],b['box']),i,j) for i,a in enumerate(left) for j,b in enumerate(right) if a['kind']==b['kind']),reverse=True)
    used_left=set();used_right=set()
    for score,i,j in pairs:
        if score<.65:break
        if i not in used_left and j not in used_right:
            used_left.add(i);used_right.add(j)
    return left+[o for j,o in enumerate(right) if j not in used_right]


class NativeFusion:
    """Per-camera, bounded latest-frame cache; callbacks serialized by caller.

    Only observations within 600 ms of each other are merged. Late frames do
    not rewind the archive, empty frames replace only their own source.
    """
    def __init__(self):self.frames={};self.last=None;self.last_received=None

    def forget(self,source):self.frames.pop(source,None)

    def update(self,source,session,stamp,objects,received):
        if abs(stamp-received)>30000:return None
        old=self.frames.get(source)
        if old and old[0]==session:
            if stamp<old[1] or received<old[3]:return None
            # A burst can contain multiple observations with identical receipt
            # milliseconds. Preserve meaningful transitions, not duplicates.
            if stamp==old[1] and observation_signature(objects)==observation_signature(old[2]):return None
        self.frames[source]=(session,stamp,objects,received)
        for key,frame in list(self.frames.items()):
            if received-frame[3]>3000:del self.frames[key]
        newest=max(frame[1] for frame in self.frames.values())
        if self.last is not None and newest<self.last and received-self.last_received<=3000:return None
        if newest-stamp>600:return None
        self.last=newest;self.last_received=received
        active={key:frame for key,frame in self.frames.items() if newest-frame[1]<=600}
        evidence=set()
        for key,(sid,_,items,_) in active.items():
            if items:
                evidence.add('boxes')
                evidence.update(o['kind'] for o in items if o['kind'] not in ('object','plate','package'))
                if any(o.get('plate_number') for o in items):evidence.add('plate')
                if key=='baichuan':evidence.update(('baichuan_boxes','baichuan_'+sid.split(':')[1]+'_boxes'))
        if len(active)==2:
            onvif,bc=active['onvif'],active['baichuan']
            session='fused:'+bc[0].split(':')[1]+':'+onvif[0].split(':')[-1]+':'+bc[0].split(':')[-1]
            objects=merge_objects(onvif[2],bc[2])
        else:
            session,_,objects,_=next(iter(active.values()))
        return newest,objects,session,evidence


class MetadataWriter:
    """One lazy connection owned by a transport thread, discarded on error.

    Never replay a possibly committed observation. A failed DB write is not a
    camera transport failure; the next observation can reconcile durable state.
    """
    def __init__(self,config,cid,source):
        self.config=config;self.cid=cid;self.source=source;self.db=None
        self.retry_at=0;self.error=None;self.logged_at=0

    def close(self):
        if self.db is not None:
            with contextlib.suppress(Exception):self.db.close()
            self.db=None

    def call(self,operation):
        tick=time.monotonic()
        if tick<self.retry_at:return None
        try:
            if self.db is None:self.db=database.open_db(database.target(self.config),busy_ms=1000)
            result=operation(self.db)
        except InterruptedError:
            self.close();raise
        except (OSError,ValueError,*database.DB_ERRORS) as exc:
            self.close();self.retry_at=time.monotonic()+1
            code=getattr(exc,'errno',None);kind=type(exc).__name__
            signature=(kind,code if type(code) is int else None)
            if signature!=self.error or tick-self.logged_at>=60:
                logging.warning('Native metadata camera_id=%s transport=%s database=%s errno=%s',self.cid,self.source,*signature)
                self.logged_at=tick
            self.error=signature
            return None
        if self.error is not None:
            logging.info('Native metadata camera_id=%s transport=%s database recovered',self.cid,self.source)
            self.error=None
        return result


def run_camera(config,cid,url,stop,fingerprint=None):
    # Separate native subscriptions, shared per-camera observation cache.
    # A failed transport must not clear the other transport's latest frame.
    lock=threading.Lock();fusion=NativeFusion();connected=set();published=None
    def stopped():return stop.is_set() or not workers.writes_permitted()
    diagnostics={}
    def report(source,phase,exc=None):
        # Never log exception strings: RTSP URLs and credentials may be embedded.
        kind=type(exc).__name__ if exc is not None else phase
        code=getattr(exc,'errno',None)
        # Known protocol reasons are constant strings, not untrusted replies.
        safe_reasons={'no native AI Mark data','preview video stalled','invalid preview frame','invalid preview offset','preview rejected','unknown BcMedia packet','BcMedia buffer limit','BcMedia frame size','RTSP authentication failed','invalid RTSP transport'}
        reason=str(exc) if isinstance(exc,(baichuan_metadata.bc.ProtocolError,onvif_metadata.MetadataError)) and str(exc) in safe_reasons else ''
        key=(source,phase,kind,code if type(code) is int else None,reason);now=time.monotonic()
        with diagnostic_lock:
            if now-diagnostics.get(key,-1e9)<60:return
            if len(diagnostics)>=64:diagnostics.clear()
            diagnostics[key]=now
        logging.warning('Native metadata camera_id=%s transport=%s phase=%s error=%s errno=%s reason=%s',cid,source,phase,kind,key[3],reason)
    diagnostic_lock=threading.Lock()
    def run_source(source,attempt,delay):
        writer=MetadataWriter(config,cid,source)
        failures=0
        try:
            while not stopped():
                rate=ObservationRate();started=time.monotonic();observed=False
                def reset(transport):
                    nonlocal rate,session
                    rate=ObservationRate();session=transport+':'+secrets.token_hex(8)
                    with lock:
                        fusion.forget(source);connected.discard(source)
                def ready():
                    if stopped():raise InterruptedError()
                    with lock:
                        if not connected and not fusion.frames:
                            result=writer.call(lambda db:status(db,cid,url,'streaming',expected_fingerprint=fingerprint))
                            if result is False:raise InterruptedError()
                        connected.add(source)
                def emit(stamp,objects):
                    nonlocal published,observed
                    if stopped():raise InterruptedError()
                    if not rate.due(time.monotonic(),objects):return
                    with lock:
                        now=int(time.time()*1000)
                        result=fusion.update('baichuan' if session.startswith('baichuan:') else 'onvif',session,stamp,objects,now)
                        if result:
                            observed=True
                            t,items,sid,evidence=result
                            signature=(sid,observation_signature(items),frozenset(evidence))
                            tick=time.monotonic()
                            if published and signature==published[0] and tick-published[1]<(.2 if items else 1):return
                            if writer.call(lambda db:snapshot(db,cid,url,t,items,sid,received=now,expected_fingerprint=fingerprint,evidence=evidence)):
                                published=(signature,tick)
                session=''
                try:attempt(reset,emit,ready)
                except InterruptedError:
                    stop.set();break
                except (OSError,ValueError,*database.DB_ERRORS,ET.ParseError,http.client.HTTPException) as exc:
                    if not stopped():report(source,'subscription',exc)
                finally:
                    with lock:
                        fusion.forget(source);connected.discard(source)
                        if session and not connected and not fusion.frames and not stopped():
                            try:writer.call(lambda db:status(db,cid,url,'unavailable',expected_fingerprint=fingerprint))
                            except InterruptedError:pass
                    writer.close()
                if not stopped():
                    failures=0 if observed or time.monotonic()-started>=60 else min(failures+1,4)
                    stop.wait(min(delay,5*2**max(0,failures-1)))
        finally:writer.close()
    def native(reset,emit,ready):
        with contextlib.closing(database.open_db(database.target(config))) as db:
            caps=native_capabilities.supported(db,cid)
            row=db.execute(device_diagnosis.TARGET_SQL,(cid,)).fetchone()
            diagnosis=device_diagnosis.cached(db,cid,row) if row else None
            manufacturer=((diagnosis or {}).get('device') or {}).get('manufacturer','').lower()
            event=db.execute('SELECT transport FROM camera_event_status WHERE camera_id=?',(cid,)).fetchone()
        known=bool({'baichuan_boxes','reolink_alarms'} & caps) or manufacturer.startswith('reolink') or bool(event and set(event[0].split('+')) & {'baichuan','cgi'})
        with lock:
            if not known and (manufacturer or 'onvif' in fusion.frames):return
        profiles=('main','sub') if 'baichuan_main_boxes' in caps and 'baichuan_sub_boxes' not in caps else ('sub','main')
        for profile in profiles:
            if stopped():raise InterruptedError()
            reset('baichuan:'+profile)
            try:
                # Capability evidence is scoped to the current camera fingerprint.
                # Only a previously proven profile may wait indefinitely for
                # its first mark on a healthy preview; unknown profiles still
                # fall back after bounded discovery.
                if 'baichuan_'+profile+'_boxes' in caps:
                    baichuan_metadata.run(url,stop,emit,ready,profile,known_profile=True)
                else:baichuan_metadata.run(url,stop,emit,ready,profile)
                return
            except InterruptedError:raise
            except (OSError,ValueError) as exc:
                if not stopped():report('baichuan:'+profile,'preview',exc)
                continue
    def onvif(reset,emit,ready):
        reset('onvif')
        try:
            with onvif_metadata.Client(url) as client:client.run(stop,emit,ready)
            return
        except InterruptedError:raise
        except (OSError,ValueError) as exc:
            if not stopped():report('onvif','main',exc)
        if stopped():raise InterruptedError()
        from . import onvif_capabilities
        with contextlib.closing(database.open_db(database.target(config))) as db:
            target=db.execute('SELECT main_url,onvif_url,onvif_username,onvif_password,onvif_auth FROM camera_details WHERE camera_id=? AND main_url=?',(cid,url)).fetchone()
        if target and target[1]:
            for metadata_url in onvif_capabilities.metadata_streams(target):
                if stopped():raise InterruptedError()
                reset('onvif')
                try:
                    with onvif_metadata.Client(metadata_url) as client:client.run(stop,emit,ready)
                    return
                except InterruptedError:raise
                except (OSError,ValueError) as exc:
                    if not stopped():report('onvif','metadata-profile',exc)
                    continue
    # Re-evaluate discovery after every retry: an unknown model may become
    # identified after the initial worker start. No vendor-specific preview on
    # a confirmed non-Reolink or an unknown camera with working ONVIF data.
    child=threading.Thread(target=run_source,args=('onvif',onvif,30),daemon=True)
    child.start()
    try:run_source('baichuan',native,30)
    finally:
        stop.set();child.join()
        try:
            with contextlib.closing(database.open_db(database.target(config))) as db:status(db,cid,url,'unavailable',expected_fingerprint=fingerprint)
        except (OSError,ValueError,*database.DB_ERRORS) as exc:report('camera','shutdown-status',exc)

def supervise(config,stop):
    children={};last_started=0
    try:
        while not stop.is_set():
            try:
                with contextlib.closing(database.open_db(database.target(config))) as db:
                    wanted={cid:(url,native_capabilities.key(db,cid)) for cid,url in db.execute("SELECT c.id,d.main_url FROM cameras c JOIN camera_details d ON d.camera_id=c.id LEFT JOIN camera_metadata_options o ON o.camera_id=c.id WHERE c.enabled=1 AND COALESCE(o.enabled,1)=1 ORDER BY c.id")} if workers.writes_permitted() else {}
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
                        logging.warning('Native metadata worker: thread capacity unavailable');break
                    children[cid]=((url,fingerprint),cancel,thread)
            except (OSError,ValueError,*database.DB_ERRORS) as exc:logging.warning('ONVIF metadata worker: %s',type(exc).__name__)
            stop.wait(5)
    finally:
        for _,cancel,_ in children.values():cancel.set()
