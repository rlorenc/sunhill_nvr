"""HA-only alarm qualification; raw health and recording decisions stay independent.

Caller serializes writes with the existing authorization domain. State is durable
in system_settings, without DDL. Old recorder outbox rows cannot be replayed as
newly qualified alarms. No periodic reminders.
"""
from __future__ import annotations
import hashlib
import json
from . import sql_dialect as sql
from . import maintenance_notifications
from .maintenance_notifications import quiet

# family: (fault states, recovery, required samples, persistence seconds, max sample gap)
RULES={
 'corrupt':(('recording_corrupt',),'recording_corrupt_cleared',3,0,0),
 'audio':(('recording_audio_missing',),'recording_audio_ok',3,0,0),
 'process':(('recording_process_error',),'recording_process_cleared',1,300,90),
 'publish':(('recording_publish_error',),'recording_publish_cleared',1,300,90),
 'staging':(('recording_staging_error',),'recording_staging_cleared',1,300,90),
 'onvif':(('clock_skew','clock_unavailable'),'clock_ok',3,0,3600),
 'gateway':(('stream_service_error',),'stream_service_ok',2,0,900),
 'monitor':(('monitor_error',),'monitor_ok',2,0,180),
 'recording':(('stale','offline','clock_skew'),'recording',1,0,0),
 'stream':(('offline',),'online',1,0,0),
 'service':(('service_down',),'service_up',1,0,0),
}
RECORDER_FAMILIES=('corrupt','audio','process','publish','staging')
MANAGED_STATES=tuple(sorted({s for name in RULES for s in (*RULES[name][0],RULES[name][1])}))
FRESHNESS={'process':90,'publish':90,'staging':90,'onvif':3600,'gateway':900,'monitor':180,'recording':180,'stream':1800,'service':180}
PREFIX='ha-policy:'
MARKER='ha-policy-version'


def family(source,state,cid,origin=''):
    if origin=='onvif':return 'onvif' if state in ('clock_skew','clock_unavailable','clock_ok') else None
    if cid is not None:
        for name in RECORDER_FAMILIES+('stream','recording'):
            if name=='recording' and state=='offline':continue
            if state in (*RULES[name][0],RULES[name][1]):return name
    if cid is None:
        for name in ('gateway','monitor','service'):
            if state in (*RULES[name][0],RULES[name][1]):return name
    return None


def _key(name,source,cid):
    return PREFIX+name+':'+hashlib.sha256(f'{cid}:{source}'.encode()).hexdigest()


def _load(db,key):
    row=db.execute('SELECT value FROM system_settings WHERE `key`=?',(key,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save(db,key,value):
    sql.settings_set(db,key,json.dumps(value,separators=(',',':'),sort_keys=True))


def initialize(db):
    """One-time cutover: discard unqualified legacy health notifications.

    Raw health rows and all disk/rotation/backup outbox entries remain intact.
    Caller owns authorization lock. Old tablet rows may have camera_id=NULL.
    """
    if db.execute('SELECT value FROM system_settings WHERE `key`=?',(MARKER,)).fetchone():return
    db.execute('DELETE FROM pending_notifications WHERE state IN ('+','.join('?' for _ in MANAGED_STATES)+')',MANAGED_STATES)
    sql.settings_set(db,MARKER,'1')


def _queued(db,source,cid,origin,states):
    return db.execute('SELECT id,state FROM pending_notifications WHERE source=? AND camera_id <=> ? AND origin=? AND state IN ('+','.join('?' for _ in states)+')',(source,cid,origin,*states)).fetchall()


def _delete(db,rows):
    for nid,_ in rows:db.execute('DELETE FROM pending_notifications WHERE id=?',(nid,))


def _enqueue(db,source,cid,origin,state,now):
    db.execute('INSERT INTO pending_notifications(camera_id,source,state,created_at,origin) VALUES(?,?,?,?,?)',(cid,source,state,now,origin))


def observe(db,name,source,cid,state,now,*,sample=None,origin='',muted=None,freshness=None):
    """Qualify distinct samples or persistent faults, then enqueue transitions.

    sample is (mtime_ns, stable path fingerprint) for media or a fresh check time
    for periodic sensors. Repeated probes of one file never count twice.
    """
    initialize(db)
    faults,recovery,required,seconds,max_gap=RULES[name]
    if state not in (*faults,recovery):raise ValueError('invalid alarm observation')
    key=_key(name,source,cid);old=_load(db,key);d=dict(old)
    if not old and state==recovery and not isinstance(sample,tuple):return
    window=maintenance_notifications.read()
    epoch=window['start'] if window else None
    if d.get('epoch')!=epoch:
        d.update(epoch=epoch,state='',count=0,confirmed=False,since=now)
    d.update(source=source,cid=cid,origin=origin,family=name)
    if freshness is not None:d['freshness']=freshness
    media_count=None
    if sample is not None:
        if isinstance(sample,tuple):
            stamp,identity=sample
            # A bounded, chronologically ordered set also handles asynchronous
            # FFprobe completion. Retry of one path cannot extend a streak.
            samples=d.get('samples',[])
            if samples and samples[-1][0]>(now+300)*1_000_000_000:samples=[]
            if d.get('epoch')!=old.get('epoch'):samples=[]
            prior=next((x for x in samples if x[1]==identity),None)
            if prior and (prior[2]==state or prior[2]==recovery):return
            if len(samples)>=32 and stamp<samples[0][0]:return
            samples=[x for x in samples if x[1]!=identity]+[[stamp,identity,state]]
            samples=sorted(samples,key=lambda x:(x[0],x[1]))[-32:]
            state=samples[-1][2];media_count=0;last_stamp=samples[-1][0]
            for item in reversed(samples):
                if item[2]!=state or last_stamp-item[0]>d.get('freshness',1800)*1_000_000_000:break
                media_count+=1;last_stamp=item[0]
            d['samples']=samples
        else:
            if sample==d.get('sample'):return
            d['sample']=sample
    muted=quiet(now) if muted is None else muted
    if muted:
        # Never qualify planned downtime. Keep already delivered alarms, not
        # old streaks. Pending unsent faults are reconsidered after grace.
        _delete(db,_queued(db,source,cid,origin,(*faults,recovery)))
        d.update(state='',count=0,since=now,last=now,confirmed=False,samples=[])
        if d!=old:_save(db,key,d)
        return
    previous=d.get('state');last=d.get('last',now)
    if state!=previous or now<last or (max_gap and now-last>max_gap):
        d.update(count=0,since=now)
    d.update(state=state,last=(d['samples'][-1][0]//1_000_000_000 if media_count is not None else now),count=min(required,media_count if media_count is not None else d.get('count',0)+1))
    confirmed=state in faults and d['count']>=required and now-d.get('since',now)>=seconds
    d['confirmed']=confirmed
    rows=_queued(db,source,cid,origin,(*faults,recovery))
    announced=d.get('announced')
    if state==recovery:
        _delete(db,[r for r in rows if r[1]!=recovery])
        if announced:
            d['recovery_due']=announced;d['announced']=None
        if d.get('recovery_due') and not any(r[1]==recovery for r in rows):_enqueue(db,source,cid,origin,recovery,now)
    elif confirmed:
        d['recovery_due']=None
        _delete(db,[r for r in rows if r[1]!=state])
        if announced!=state and not any(r[1]==state for r in rows):_enqueue(db,source,cid,origin,state,now)
    elif state in faults:
        _delete(db,rows)
    if d!=old:_save(db,key,d)


def pending_status(db,source,cid,state,origin,now):
    # No reminders, no delivery of superseded evidence.
    name=family(source,state,cid,origin)
    if name is None:return 'discard' if state in MANAGED_STATES else 'send'
    if quiet(now):return 'hold'
    d=_load(db,_key(name,source,cid))
    if not d:return 'discard'
    window=maintenance_notifications.read()
    if window and d.get('epoch')!=window['start']:return 'discard'
    if cid is not None:
        current=db.execute('SELECT c.slug,c.enabled,d.record_mode,d.onvif_url FROM cameras c JOIN camera_details d ON d.camera_id=c.id WHERE c.id=?',(cid,)).fetchone()
        if not current or current[0]!=source or not current[1]:return 'discard'
        if name in RECORDER_FAMILIES+('recording',) and current[2]=='none':return 'discard'
        if name=='onvif' and not current[3]:return 'discard'
    if d.get('state')!=state:return 'discard'
    if state==RULES[name][1]:return 'send' if d.get('recovery_due') else 'discard'
    if not d.get('confirmed') or d.get('announced')==state:return 'discard'
    if not -30<=now-d.get('last',0)<=d.get('freshness',FRESHNESS.get(name,1800)):return 'discard'
    if name=='stream':
        gateway=db.execute("SELECT state,changed_at FROM system_health WHERE name='stream_service'").fetchone()
        if gateway and (gateway[0]!='stream_service_ok' or d.get('last',0)<gateway[1]):return 'discard'
    return 'send'


def acknowledge(db,source,cid,state,origin):
    name=family(source,state,cid,origin)
    if name is None:return
    key=_key(name,source,cid);d=_load(db,key)
    if not d:return
    recovery=RULES[name][1]
    if state==recovery:d['recovery_due']=None
    elif d.get('state')==recovery:
        # The producer resolved the fault while HTTP was in flight.
        d['announced']=None;d['recovery_due']=state
        if not _queued(db,source,cid,origin,(recovery,)):_enqueue(db,source,cid,origin,recovery,d['last'])
    else:d['announced']=state
    _save(db,key,d)


def reset_delivery(db):
    """New HA target/enable cycle must not inherit delivery acknowledgements."""
    for key,value in db.execute('SELECT `key`,value FROM system_settings WHERE LEFT(`key`,?)=?',(len(PREFIX),PREFIX)).fetchall():
        d=json.loads(value)
        if d.get('announced') or d.get('recovery_due'):
            d['announced']=None;d['recovery_due']=None;_save(db,key,d)


def snapshot(db,now):
    """Queue only recently confirmed policy faults on explicit HA enable."""
    initialize(db);reset_delivery(db)
    if quiet(now):return
    for key,value in db.execute('SELECT `key`,value FROM system_settings WHERE LEFT(`key`,?)=?',(len(PREFIX),PREFIX)).fetchall():
        d=json.loads(value);name=d['family'];cid=d['cid'];state=d.get('state')
        if name in ('recording','stream','service'):continue  # fresh raw snapshots below in health_service
        if not d.get('confirmed') or state not in RULES[name][0]:continue
        age=d.get('freshness',FRESHNESS.get(name,1800))
        if not 0<=now-d.get('last',0)<=age:continue
        if cid is not None and not db.execute('SELECT id FROM cameras WHERE id=? AND slug=? AND enabled=1',(cid,d['source'])).fetchone():continue
        if not _queued(db,d['source'],cid,d['origin'],(state,)):_enqueue(db,d['source'],cid,d['origin'],state,now)


def reset_camera(db,cid,source,*,families=None):
    """Invalidate old device evidence on configuration changes, not on restart."""
    for name in families or (*RECORDER_FAMILIES,'recording','stream','onvif'):
        db.execute('DELETE FROM system_settings WHERE `key`=?',(_key(name,source,cid),))
        faults,recovery,*_=RULES[name]
        _delete(db,_queued(db,source,cid,'onvif' if name=='onvif' else '',(*faults,recovery)))
