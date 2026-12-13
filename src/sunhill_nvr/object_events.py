"""Qualify camera-native class markers without changing raw box history.

Only native tracking identities are stable. Baichuan observation-local IDs
are never treated as identities; those observations describe class presence.
The existing unique key represents one class marker per start second.
"""
from __future__ import annotations
import json
from . import sql_dialect as sql

MIN_MS = 2000
GAP_MS = 2000
KINDS = frozenset(('person','vehicle','animal','face','motion','tamper','visitor'))
PREFIX = 'object-events-v322:'


def key(cid):
    return PREFIX+str(cid)


def reset(db,cid):
    db.execute('DELETE FROM system_settings WHERE `key`=?',(key(cid),))


def identity(session, obj):
    kind = obj['kind']
    oid = str(obj['id'])
    parts = session.removeprefix('native:').split(':')
    # Fusion prefixes raw IDs but the underlying transport session remains
    # the same when the other source joins/leaves. Never infer cross-source IDs.
    if len(parts)==4 and parts[0]=='fused':
        if oid.startswith('onvif:'):
            transport = 'onvif:'+parts[2]
            oid = oid.removeprefix('onvif:')
        elif oid.startswith('baichuan:'):
            transport = 'baichuan:'+parts[1]+':'+parts[3]
            oid = oid.removeprefix('baichuan:')
        else:
            transport = session
    else:
        transport = ':'.join(parts)
    untracked = obj.get('tracked') is False or transport.startswith('baichuan:')
    return (kind,transport,None if untracked else oid)


def advance(tracks, stamp, session, objects):
    """Return live track state and newly qualified/advanced class intervals.

    State entries are [kind, native session, object ID or None, first ms,
    last observed ms, last emitted second or None]. No empty observation
    advances an endpoint. Gaps at most two seconds can bridge observations.
    """
    active = {tuple(t[:3]): list(t) for t in tracks if 0<=stamp-t[4]<=GAP_MS}
    markers = {}
    identities = {identity(session,o) for o in objects if o['kind'] in KINDS}
    for ident in sorted(identities,key=lambda x:(x[0],x[1],x[2] is not None,x[2] or '')):
        t = active.setdefault(ident,[*ident,stamp,stamp,None])
        t[4] = stamp
        if stamp-t[3]>=MIN_MS:
            start,end=t[3]//1000,stamp//1000
            if t[5] is None or end>t[5]:
                k=t[0],start
                markers[k]=max(markers.get(k,end),end)
                t[5]=end
    return list(active.values()),[(kind,start,end) for (kind,start),end in sorted(markers.items())]


def observe(db,cid,fingerprint,stamp,session,objects,*,previous=None):
    """Called in the existing camera write transaction on historical samples.

    Persist qualification and marker updates together: retries/reconnects
    cannot move an endpoint backwards or count the same sample twice.
    """
    setting=key(cid)
    row=db.execute('SELECT value FROM system_settings WHERE `key`=?',(setting,)).fetchone()
    old=json.loads(row[0]) if row else None
    if old and old['fingerprint']==fingerprint and stamp<old['stamp']:
        return
    tracks=old['tracks'] if old and old['fingerprint']==fingerprint else []
    markers={}
    # The latest accepted observation may not have been written into the
    # one-second history. Use it as evidence of continuity without another
    # persistent write on every 5 Hz observation. Do not start a track from
    # before the policy was enabled or after a target change.
    samples=[]
    if tracks and previous and old['stamp']<previous[0]<stamp:
        samples.append(previous)
    samples.append((stamp,session,objects))
    for observed_at,sid,items in samples:
        tracks,updates=advance(tracks,observed_at,sid,items)
        for kind,start,end in updates:
            markers[kind,start]=max(markers.get((kind,start),end),end)
    for (kind,start),end in sorted(markers.items()):
        # Same-second same-class starts share the existing unique marker key.
        # Distinct tracks qualify independently. A peer can extend that marker
        # but cannot shorten it or fabricate a new timestamp to avoid collision.
        db.execute("INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source,last_seen) VALUES(?,?,?,?,'camera-object',?) ON DUPLICATE KEY UPDATE ended_at=GREATEST(COALESCE(ended_at,started_at),VALUES(ended_at)),last_seen=GREATEST(COALESCE(last_seen,started_at),VALUES(last_seen))",(cid,start,end,kind,end))
    if tracks:
        value=json.dumps({'fingerprint':fingerprint,'stamp':stamp,'tracks':tracks},separators=(',',':'))
        if not row or value!=row[0]:sql.settings_set(db,setting,value)
    elif row:
        reset(db,cid)
