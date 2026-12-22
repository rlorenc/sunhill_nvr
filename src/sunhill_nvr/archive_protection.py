"""Administrative inventory. A release always addresses one version of one hold."""
import hashlib
import json
import re
import time

from . import alarm_retention, backup, export_reservations, protection, sql_dialect as sql

PAGE = 50


def reference(*fields):
    return hashlib.sha256(json.dumps(fields, separators=(',', ':')).encode()).hexdigest()


def describe(db, row):
    rid, path, slug, local, duration, size, mtime, dev, ino, ctime = row
    manual = db.execute('SELECT created_by,created_at,reason FROM protected_files WHERE relative_path=?',
                        (path,)).fetchone()
    holds = []
    if manual:
        version = db.execute('SELECT value FROM system_settings WHERE `key`=?',
                             (protection.version_key(path),)).fetchone()
        holds.append(dict(kind='manual', created_by=manual[0], created=manual[1], reason=manual[2],
                          ref=reference(row, manual, version)))
    for hold in backup.holds(db, path):
        hold['ref'] = reference(hold['job_id'], hold['segment_id'])
        holds.append(hold)
    prefix = export_reservations.path_prefix(path)
    for job, state in db.execute("""SELECT j.id,j.status FROM system_settings s
        JOIN export_jobs j ON j.id=CAST(s.value AS UNSIGNED)
        WHERE s.`key`>=? AND s.`key`<? AND j.status IN ('queued','running')""", (prefix, prefix+'~')):
        holds.append(dict(kind='export', job_id=job, status=state))
    return dict(id=rid, path=path, camera=slug, local_time=local, duration=duration, bytes=size, holds=holds)


COLUMNS = """SELECT r.id,r.relative_path,r.camera,r.local_time,r.duration,r.file_size,r.mtime_ns,
    i.device,i.inode,i.ctime_ns FROM recordings r
    LEFT JOIN recording_identity i ON i.relative_path=r.relative_path"""


def inventory(db, before, kind):
    # First narrow by path or camera and UTC, then use exactly the same
    # version and interval checks as rotation. Include uncertain timestamps.
    queries = []
    if kind in ('all','manual'):
        queries.append('SELECT r.id FROM protected_files p JOIN recordings r ON r.relative_path=p.relative_path WHERE r.id<?')
    if kind in ('all','backup'):
        queries.append("""SELECT DISTINCT r.id FROM backup_jobs j JOIN backup_cameras c ON c.job_id=j.id
            JOIN recordings r ON r.camera=c.slug
            WHERE r.id<? AND j.status IN ('queued','running','retrying','waiting','failed','incomplete')
            AND (r.utc_first IS NULL OR r.duration<=0 OR r.utc_second IS NOT NULL OR
              (LEFT(r.utc_first,19)<=LEFT(j.`end`,19) AND
               COALESCE(TIMESTAMPDIFF(SECOND,LEFT(r.utc_first,19),LEFT(j.`start`,19)),0)<=r.duration+1))""")
    exports = [dict(job_id=job,status=state,files=count) for job,state,count in db.execute("""
        SELECT j.id,j.status,COUNT(*) FROM system_settings s JOIN export_jobs j ON j.id=CAST(s.value AS UNSIGNED)
        WHERE s.`key`>='export-source:' AND s.`key`<'export-source:~' AND j.status IN ('queued','running')
        GROUP BY j.id,j.status ORDER BY j.id""")]
    # Existing export reservations are one-way path hashes. Avoid scanning
    # the archive to invert them unless the administrator requests this view.
    if kind=='export' and exports:
        queries.append("""SELECT DISTINCT r.id FROM recordings r JOIN system_settings s
            ON s.`key`=CONCAT('export-source:',SHA2(r.relative_path,256),':',s.value)
            JOIN export_jobs j ON j.id=CAST(s.value AS UNSIGNED)
            WHERE r.id<? AND s.`key`>='export-source:' AND s.`key`<'export-source:~'
            AND j.status IN ('queued','running')""")
    records = []
    cursor = None
    if queries:
        statement = COLUMNS+' JOIN ('+' UNION '.join(queries)+') h ON h.id=r.id ORDER BY r.id DESC LIMIT ?'
        candidates = db.execute(statement, (*([before]*len(queries)), PAGE+1)).fetchall()
        for row in candidates[:PAGE]:
            item = describe(db,row)
            if any(kind=='all' or h['kind']==kind for h in item['holds']):
                records.append(item)
        if len(candidates)>PAGE:
            cursor = candidates[PAGE-1][0]
    return dict(recordings=records, next_cursor=cursor, exports=exports,
                alarm=alarm_retention.summary(db), bytes=sum(r['bytes'] for r in records))


def release(db, data, actor):
    """Called under archive SH and authorization. No path or job-wide deletion."""
    if (not isinstance(data,dict) or set(data)!={'recording_id','ref'} or
        type(data['recording_id']) is not int or not 1<=data['recording_id']<=9_999_999_999_999 or
        not isinstance(data['ref'],str) or not re.fullmatch('[0-9a-f]{64}',data['ref'])):
        raise ValueError('invalid hold reference')
    sql.lock_existing(db,'archive')
    sql.lock_existing(db,'backup')
    row = db.execute(COLUMNS+' WHERE r.id=?',(data['recording_id'],)).fetchone()
    if not row:
        return None
    item = describe(db,row)
    for hold in item['holds']:
        if hold.get('ref')!=data['ref']:
            continue
        if hold['kind']=='manual':
            protection.unprotect(db,[row[1]])
        else:
            sql.settings_set(db, backup.hold_key(hold['job_id'],hold['segment_id']),
                             json.dumps(dict(user=actor,created=int(time.time()))))
        return dict(kind=hold['kind'], job_id=hold.get('job_id'), remaining=len(item['holds'])-1)
    return None
