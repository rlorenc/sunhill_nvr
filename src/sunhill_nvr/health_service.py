"""Persistent camera-recording health transitions and notification outbox."""
from __future__ import annotations
from .mariadb_runtime import Connection
import json
import secrets
import time
from . import monitor, archive_time, sql_dialect as sql

DEFAULT_STALE_AFTER=900

def stale_threshold(db: Connection) -> int:
    row=db.execute("SELECT value FROM system_settings WHERE `key`='recording_stale_after'").fetchone()
    if not row:return DEFAULT_STALE_AFTER
    try:value=int(row[0])
    except (ValueError,TypeError) as exc:raise ValueError('invalid recording threshold') from exc
    if not 60<=value<=86400:raise ValueError('invalid recording threshold')
    return value

def recording_threshold(configured: int, segment: int) -> int:
    """Allow one closed segment plus publication and indexing lag."""
    return max(configured,segment+120)


def update(db: Connection, *, now: int | None = None, stale_after: int = 900) -> int:
    now=int(time.time()) if now is None else now
    if stale_after<=0:raise ValueError('invalid stale threshold')
    changes=0
    with db:
        sql.begin_write(db,'authorization')
        rows=db.execute('SELECT cameras.id,cameras.slug,cameras.enabled,camera_details.record_mode,camera_details.recording_since,camera_health.state,camera_health.last_checked FROM cameras JOIN camera_details ON cameras.id=camera_details.camera_id LEFT JOIN camera_health ON cameras.id=camera_health.camera_id ORDER BY cameras.id').fetchall()
        from .recording_settings import segment_seconds
        duration_setting=segment_seconds(db)
        for cid,slug,enabled,mode,started,old,old_checked in rows:
            effective_stale=recording_threshold(stale_after,duration_setting) if mode=='rtsp' else stale_after
            # A large backward correction of the server clock must not keep a
            # camera in the initial grace period until the old time catches up.
            if type(started) is not int or started<0:
                # An invalid persisted value must not disable monitoring of
                # every camera or indefinitely extend this camera's grace.
                started=max(1,now-effective_stale-1);db.execute('UPDATE camera_details SET recording_since=? WHERE camera_id=?',(started,cid))
            elif not started or started>now+30:
                started=now;db.execute('UPDATE camera_details SET recording_since=? WHERE camera_id=?',(started,cid))
            # Inspect the most recently written indexed file, rather than the
            # largest camera timestamp. Otherwise a single file dated in the
            # future masks recovery after the camera clock is corrected.
            # For legacy repeated hours retain the conservative later candidate.
            row=db.execute("""SELECT utc_first,utc_second,duration,relative_path,mtime_ns
                FROM recordings WHERE camera=? AND utc_first IS NOT NULL
                ORDER BY mtime_ns DESC,id DESC LIMIT 1""",(slug,)).fetchone()
            last=None
            if row and row[0] is not None:
                try:
                    from .recording_quality import recording_end
                    last=recording_end(row[3],row[0],row[1],row[2],row[4],now)
                except (ValueError,TypeError,OverflowError,OSError):pass
            status=monitor.camera_status(enabled=bool(enabled) and mode!='none',reachable=None,last_recording=last,now=now,stale_after=effective_stale,started=started)
            try:previous=monitor.State(old) if old else None
            except ValueError:previous=None
            if old!=status.state.value:changes+=1
            sql.health_upsert(db,'camera_health',('camera_id','state','changed_at','last_checked'),'camera_id',(cid,status.state.value,now,now))
            db.execute('UPDATE camera_details SET last_file_at=? WHERE camera_id=?',(last,cid))
            from . import notification_policy
            if status.state in (monitor.State.STALE,monitor.State.OFFLINE,monitor.State.CLOCK_SKEW,monitor.State.RECORDING):
                notification_policy.observe(db,'recording',slug,cid,status.state.value,now)
    return changes


def _delivery_state(db: Connection, state: str, settings: dict) -> None:
    if state not in ('ha_delivery_ok','ha_delivery_error'):raise ValueError('invalid delivery state')
    with db:
        sql.begin_write(db,'authorization')
        if _settings(db)!=settings:return
        sql.system_health_set(db,'ha_delivery',state,int(time.time()))

def _settings(db: Connection) -> dict:
    return dict(db.execute("SELECT `key`,value FROM system_settings WHERE `key` IN ('ha_url','ha_token','ha_enabled','ha_generation')"))

def invalidate_delivery(db: Connection) -> None:
    """Invalidate in-flight acknowledgements when another transaction clears events."""
    if not db.in_transaction:raise ValueError('transaction required')
    sql.lock_existing(db,'authorization')
    sql.settings_set(db,'ha_generation',secrets.token_hex(16))

def _finish_delivery(db: Connection, settings: dict, nid: int | list[int], *, failed: bool, discard: bool=False, sent_rows=None) -> bool:
    # Never acknowledge a replacement event after sending with old settings.
    from . import notification_policy
    ids=[nid] if isinstance(nid,int) else nid
    with db:
        sql.begin_write(db,'authorization')
        if _settings(db)!=settings:return False
        for item in ids:
            if failed:db.execute('UPDATE pending_notifications SET attempts=attempts+1 WHERE id=?',(item,))
            else:
                row=db.execute('SELECT source,camera_id,state,origin FROM pending_notifications WHERE id=?',(item,)).fetchone()
                if not discard:
                    row=row or (sent_rows or {}).get(item)
                    if row:notification_policy.acknowledge(db,*row)
                db.execute('DELETE FROM pending_notifications WHERE id=?',(item,))
    return True


def enqueue_active_faults(db: Connection, *, now: int | None = None) -> None:
    """Queue current, confirmed faults when integration is enabled."""
    if not db.in_transaction:raise ValueError('transaction required')
    from . import notification_policy
    from .stream_health import max_sample_age
    now=int(time.time()) if now is None else now
    notification_policy.snapshot(db,now)
    camera_count=db.execute('SELECT count(*) FROM cameras WHERE enabled=1').fetchone()[0]
    for cid,slug,state in db.execute("""SELECT c.id,c.slug,h.state FROM cameras c
            JOIN camera_details d ON d.camera_id=c.id JOIN camera_health h ON h.camera_id=c.id
            WHERE c.enabled=1 AND d.record_mode<>'none' AND h.state IN ('stale','offline','clock_skew')
            AND h.last_checked BETWEEN ? AND ?""",(now-monitor.HEALTH_MAX_AGE,now+30)):
        notification_policy.observe(db,'stream' if state=='offline' else 'recording',slug,cid,state,now)
    for cid,slug in db.execute("""SELECT c.id,c.slug FROM cameras c JOIN stream_health h ON h.camera_id=c.id
            LEFT JOIN system_health g ON g.name='stream_service'
            WHERE c.enabled=1 AND h.state='unavailable' AND h.checked_at BETWEEN ? AND ? AND
            (g.name IS NULL OR (g.state='stream_service_ok' AND h.checked_at>=g.changed_at))""",(now-max_sample_age(camera_count),now+30)):
        notification_policy.observe(db,'stream',slug,cid,'offline',now)
    for (name,) in db.execute("SELECT name FROM service_health WHERE state='inactive' AND checked_at BETWEEN ? AND ?",(now-monitor.HEALTH_MAX_AGE,now+30)):
        notification_policy.observe(db,'service',name,None,'service_down',now)
    # Critical disk/rotation semantics and backup outbox are unchanged.
    system_sources={'storage':{'disk_low','disk_unavailable'},'rotation':{'rotation_blocked','rotation_error'}}
    for name,state in db.execute('SELECT name,state FROM system_health'):
        if state in system_sources.get(name,set()):
            db.execute('INSERT INTO pending_notifications(camera_id,source,state,created_at) VALUES(NULL,?,?,?)',(name,state,now))


def deliver(db: Connection, *, send=None, limit: int = 20, budget: float=20, monotonic=time.monotonic, now=None) -> int:
    """Deliver confirmed transitions; group equivalent camera events per wave."""
    from . import home_assistant,notification_policy
    settings=_settings(db)
    if settings.get('ha_enabled')!='1':
        with db:
            sql.begin_write(db,'authorization')
            settings=_settings(db)
            if settings.get('ha_enabled')!='1':
                db.execute('DELETE FROM pending_notifications')
                db.execute("DELETE FROM system_health WHERE name='ha_delivery'")
                return 0
    with db:
        sql.begin_write(db,'authorization');notification_policy.initialize(db)
    sender=home_assistant.send if send is None else send
    if type(limit) is not int or not 1<=limit<=100:raise ValueError('invalid notification limit')
    if not isinstance(budget,(int,float)) or isinstance(budget,bool) or not 5<budget<=60:raise ValueError('invalid notification budget')
    deadline=monotonic()+budget;delivered=0;attempted=0;failed_sources=set();wave=set()
    while attempted<limit and deadline-monotonic()>=5:
        check_time=int(time.time()) if now is None else now
        # A long maintenance hold must not starve independent critical alarms.
        muted=notification_policy.quiet(check_time)
        condition='WHERE state NOT IN ('+','.join('?' for _ in notification_policy.MANAGED_STATES)+')' if muted else ''
        params=(*notification_policy.MANAGED_STATES,limit+len(failed_sources)) if muted else (limit+len(failed_sources),)
        rows=db.execute(f"""SELECT id,source,state,camera_id,details_json,origin FROM pending_notifications
                           WHERE id IN (SELECT MIN(id) FROM pending_notifications {condition} GROUP BY source,camera_id)
                           ORDER BY id LIMIT ?""",params).fetchall()
        eligible=[];discarded=[]
        for row in rows:
            nid,slug,state,cid,details,origin=row
            if (slug,cid) in failed_sources:continue
            status=notification_policy.pending_status(db,slug,cid,state,origin,check_time)
            if status=='discard':discarded.append(nid)
            elif status=='send':eligible.append(row)
        if discarded and not _finish_delivery(db,settings,discarded,failed=False,discard=True):return delivered
        # Select one head per source per round. Re-read all eligibility after
        # HTTP, but do not let an early source consume the entire time budget.
        if wave:
            wave.intersection_update(r[0] for r in eligible)
            if wave:eligible=[r for r in eligible if r[0] in wave]
        if not wave:wave={r[0] for r in eligible}
        if not eligible:
            if discarded:continue
            break
        # Each HTTP call can outlive a recovery, a deleted camera or a
        # maintenance transition. Rebuild eligibility (including group members)
        # after each call. Never hold a database lock across the network.
        if eligible and attempted<limit and deadline-monotonic()>=5:
            row=eligible.pop(0);nid,slug,state,cid,details,origin=row
            if _settings(db)!=settings:return delivered
            # Retain scalar camera and state; add cameras for a grouped event.
            group=[row];kind=notification_policy.family(slug,state,cid,origin)
            if cid is not None and kind is not None and details is None:
                for peer in list(eligible):
                    if len(group)>=limit-attempted:break
                    if peer[3] is not None and peer[2]==state and peer[5]==origin and peer[4] is None and notification_policy.family(peer[1],peer[2],peer[3],peer[5])==kind:
                        group.append(peer);eligible.remove(peer)
            ids=[r[0] for r in group]
            # Qualification can itself take time when a group is large.
            # Do a final cheap cancellation check before invoking the sender.
            if kind is not None:
                if notification_policy.quiet(int(time.time()) if now is None else now):continue
                pending=db.execute('SELECT COUNT(*) FROM pending_notifications WHERE id IN ('+
                                   ','.join('?' for _ in ids)+')',tuple(ids)).fetchone()[0]
                if pending!=len(ids):continue
            wave.difference_update(ids)
            attempted+=len(ids)
            try:
                kwargs={'camera_id':slug,'state':state}
                if send is None:kwargs['timeout']=5
                if details is not None:kwargs['details']=json.loads(details)
                elif len(group)>1:kwargs['details']={'cameras':[r[1] for r in group]}
                sender(settings.get('ha_url',''),settings.get('ha_token',''),**kwargs)
            except ValueError:
                if not _finish_delivery(db,settings,ids,failed=True):return delivered
                failed_sources.update((r[1],r[3]) for r in group);continue
            except (home_assistant.NotificationError,OSError):
                if not _finish_delivery(db,settings,ids,failed=True):return delivered
                _delivery_state(db,'ha_delivery_error',settings);return delivered
            if not _finish_delivery(db,settings,ids,failed=False,sent_rows={r[0]:(r[1],r[3],r[2],r[5]) for r in group}):return delivered
            delivered+=len(ids)
    if failed_sources:_delivery_state(db,'ha_delivery_error',settings)
    elif attempted:_delivery_state(db,'ha_delivery_ok',settings)
    return delivered


def update_storage(db: Connection, free_bytes: int, minimum: int, *, now: int | None = None) -> bool:
    if type(free_bytes) is not int or type(minimum) is not int or free_bytes<0 or minimum<0:raise ValueError('invalid space')
    now=int(time.time()) if now is None else now
    state='disk_low' if free_bytes<minimum else 'disk_ok'
    with db:
        sql.begin_write(db,'authorization')
        previous=db.execute("SELECT state FROM system_health WHERE name='storage'").fetchone()
        sql.system_health_set(db,'storage',state,now)
        if (not previous and state=='disk_low') or (previous and previous[0]!=state):
            db.execute("INSERT INTO pending_notifications(camera_id,source,state,created_at) VALUES(NULL,'storage',?,?)",(state,now))
    return state=='disk_low'


def storage_unavailable(db: Connection, *, now: int | None = None) -> None:
    now=int(time.time()) if now is None else now
    with db:
        sql.begin_write(db,'authorization')
        previous=db.execute("SELECT state FROM system_health WHERE name='storage'").fetchone()
        sql.system_health_set(db,'storage','disk_unavailable',now)
        if not previous or previous[0]!='disk_unavailable':
            db.execute("INSERT INTO pending_notifications(camera_id,source,state,created_at) VALUES(NULL,'storage','disk_unavailable',?)",(now,))


def rotation_state(db: Connection,state: str, *, now: int | None=None, critical_free=None) -> None:
    if state not in ('rotation_blocked','rotation_error','rotation_ok'):raise ValueError('invalid rotation state')
    now=int(time.time()) if now is None else now
    def update():
        previous=db.execute("SELECT state FROM system_health WHERE name='rotation'").fetchone()
        sql.system_health_set(db,'rotation',state,now)
        key='rotation:critical'
        critical=db.execute('SELECT 1 FROM system_settings WHERE `key`=?',(key,)).fetchone()
        escalate=critical_free is not None and not critical
        if escalate:
            import logging
            logging.error('Critical rotation conflict: no safe space recovery free=%d',critical_free)
            sql.settings_set(db,key,str(now))
        elif critical and state=='rotation_ok':
            db.execute('DELETE FROM system_settings WHERE `key`=?',(key,))
        if escalate or (not previous and state!='rotation_ok') or (previous and previous[0]!=state):
            details=None if critical_free is None else json.dumps(dict(severity='critical',reason='no_safe_space',free_bytes=critical_free))
            db.execute("INSERT INTO pending_notifications(camera_id,source,state,created_at,details_json) VALUES(NULL,'rotation',?,?,?)",(state,now,details))
    if db.in_transaction:
        sql.lock_existing(db,'authorization');update();return
    with db:
        sql.begin_write(db,'authorization');update()
