"""Durable, bounded backup discovery hints in schema revision 1.

The queue is never a substitute for backup range protection, retry records or
verified remote objects. Reconcile history and late publication periodically
and again before finalizing a job. Entries contain paths, not credentials.
"""
import hashlib
import re
from datetime import datetime
from . import sql_dialect as sql

PREFIX='backup-queue:'
REFRESH='backup-queue-refresh:'
PAGE=64
INTERVAL=30


def prefix(jid):
    if not isinstance(jid,str) or not re.fullmatch('[a-f0-9]{32}',jid):raise ValueError('invalid backup job id')
    return PREFIX+jid+':'


def key(jid,path,start):
    # ISO UTC input from discover; lexicographic newest-first queue with
    # microsecond precision, fitting the existing VARCHAR(128) primary key.
    from datetime import timezone
    dt=datetime.fromisoformat(start)
    if dt.tzinfo is None:raise ValueError('invalid queue timestamp')
    delta=dt.astimezone(timezone.utc)-datetime(1970,1,1,tzinfo=timezone.utc)
    stamp=(delta.days*86400+delta.seconds)*1000000+delta.microseconds
    rank=9999999999999999-stamp
    if not 0<=rank<=9999999999999999:raise ValueError('queue timestamp outside supported range')
    return prefix(jid)+f'{rank:016d}:'+hashlib.sha256(path.encode()).hexdigest()


def due(db,jid,now):
    prefix(jid)
    row=db.execute('SELECT value FROM system_settings WHERE `key`=?',(REFRESH+jid,)).fetchone()
    try:return not row or not 0<=now-int(row[0])<INTERVAL
    except (ValueError,TypeError):return True


def refresh(db,jid,items,now):
    """Commit paths before transfer. An interrupted refresh is repeated."""
    prefix(jid)
    rows=[(key(jid,item[1],item[2]),item[1]) for item in items if len(item)>=3]
    for i in range(0,len(rows),PAGE):
        with db:
            db.executemany('INSERT INTO system_settings(`key`,value) VALUES(?,?) ON DUPLICATE KEY UPDATE value=VALUES(value)',rows[i:i+PAGE])
    with db:sql.settings_set(db,REFRESH+jid,str(now))


def publish_indexed(db, paths, *, now=None):
    """Feed durable backup hints from committed recorder publications.

    Call outside archive flocks and index transactions, before acknowledging
    the filesystem publication hint. Query only the affected paths and active
    jobs. The normal historical reconciliation remains authoritative for jobs
    created later, missed events, ambiguous timestamps and replacements.
    """
    import time
    from . import archive_time, backup, export_service
    if db.in_transaction:raise RuntimeError('backup publication requires idle connection')
    paths=sorted(set(paths))
    if len(paths)>PAGE:raise ValueError('publication page too large')
    if not paths:return 0
    now=int(time.time()) if now is None else now
    as_of=archive_time.now()
    rows=db.execute('''SELECT j.id,j.`start`,j.`end`,c.camera_id,c.slug,r.relative_path,
        r.utc_first,r.utc_second,r.duration,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns,r.id
        FROM recordings r JOIN backup_cameras c ON c.slug=r.camera
        JOIN cameras current_camera ON current_camera.id=c.camera_id AND current_camera.slug=c.slug
        JOIN backup_jobs j ON j.id=c.job_id
        LEFT JOIN recording_identity i ON i.relative_path=r.relative_path
        WHERE r.relative_path IN ('''+','.join('?' for _ in paths)+''')
        AND j.status IN ('queued','running','retrying','waiting') AND j.expires>?
        AND r.utc_second IS NULL
        AND NOT EXISTS(SELECT 1 FROM backup_files f WHERE f.job_id=j.id AND f.relative_path=r.relative_path)''',(*paths,now)).fetchall()
    hints={}
    for jid,start,end,*row in rows:
        try:
            lo,hi=map(export_service.parse_instant,(start,end))
            item=backup._candidate(row,lo,hi,as_of)
            if item is not None:hints[key(jid,item[1],item[2])]=item[1]
        except (ValueError,TypeError,OverflowError):
            # The normal backup worker owns validation and reporting of jobs.
            continue
    ordered=sorted(hints.items())
    for offset in range(0,len(ordered),PAGE):
        with db:
            db.executemany('INSERT INTO system_settings(`key`,value) VALUES(?,?) ON DUPLICATE KEY UPDATE value=VALUES(value)',ordered[offset:offset+PAGE])
    return len(ordered)


def acknowledge(db,jid,path,start):
    # A successful send may have been deduplicated. Do not lose an item merely
    # because the callback returned: its durable backup_files row must exist.
    with db:
        if db.execute('SELECT 1 FROM backup_files WHERE job_id=? AND relative_path=?',(jid,path)).fetchone():
            db.execute('DELETE FROM system_settings WHERE `key`=?',(key(jid,path,start),))


def ready_paths(db,jid,now):
    """Stream durable queue in its primary-key order, skipping delayed or linked paths."""
    p=prefix(jid);lower=p
    while True:
        rows=db.execute('''SELECT q.`key`,q.value FROM system_settings q
          WHERE q.`key`>? AND q.`key`<?
          AND NOT EXISTS(SELECT 1 FROM backup_files f WHERE f.job_id=? AND f.relative_path=q.value)
          AND NOT EXISTS(SELECT 1 FROM backup_attempts a WHERE a.job_id=? AND a.relative_path=q.value AND a.next_attempt>?)
          ORDER BY q.`key` LIMIT ?''',(lower,p+'~',jid,jid,now,PAGE)).fetchall()
        if not rows:return
        lower=rows[-1][0]
        yield [path for _,path in rows]
        if len(rows)<PAGE:return


def clean_terminal(db,*,max_pages=4):
    """Bound queue cleanup outside all backup/authorization domain locks.

    Terminal jobs never return to ACTIVE. Queue hints cannot protect recordings.
    Refresh markers are cleaned by the same mechanism, including empty jobs.
    """
    for namespace in (PREFIX,REFRESH):
        for _ in range(max_pages):
            rows=db.execute('''SELECT q.`key`,q.value FROM system_settings q
              LEFT JOIN backup_jobs j ON j.id=SUBSTRING(q.`key`,?,32)
              WHERE q.`key`>=? AND q.`key`<? AND
              (j.id IS NULL OR j.status IN ('completed','incomplete','failed','cancelled'))
              ORDER BY q.`key` LIMIT ?''',(len(namespace)+1,namespace,namespace+'~',PAGE)).fetchall()
            if not rows:break
            with db:db.executemany('DELETE FROM system_settings WHERE `key`=? AND value=?',rows)
            if len(rows)<PAGE:break
