"""Durable, path-scoped export protection without a schema migration.

Reserve while holding the shared archive flock, before the first encoder.
Rotation repeats its protection check under the exclusive archive flock.
Queued retries keep their reservations; terminal jobs do not protect files.
No reservation is an authorization to read or delete a file.
"""
from __future__ import annotations
import contextlib
import hashlib
import time
from . import sql_dialect as sql

PREFIX = 'export-source:'


def path_prefix(relative):
    from .pending_index import relative_path
    relative_path(relative)
    return PREFIX + hashlib.sha256(relative.encode()).hexdigest() + ':'


def reserve(db, job, paths, *, now=None):
    now = int(time.time()) if now is None else now
    keys = sorted({path_prefix(str(path)) + str(job.id) for path in paths})
    if not keys:
        raise ValueError('empty export reservation')
    sql.begin_write(db, 'export')
    try:
        live = db.execute("""SELECT 1 FROM export_jobs WHERE id=? AND status='running'
            AND worker=? AND lease_until>? AND NOT EXISTS
            (SELECT 1 FROM export_cancel_requests WHERE job_id=export_jobs.id)""",
            (job.id, job.lease_token, now)).fetchone()
        if not live:
            db.rollback()
            return False
        # Bound the statement size, not the number of sources in the export.
        for start in range(0, len(keys), 128):
            db.executemany('INSERT INTO system_settings(`key`,value) VALUES(?,?) ON DUPLICATE KEY UPDATE value=VALUES(value)',
                           [(key, str(job.id)) for key in keys[start:start+128]])
        db.commit()
        return True
    except BaseException:
        with contextlib.suppress(Exception):db.rollback()
        raise


def protected(db, relative):
    prefix = path_prefix(relative)
    # Range access on the settings PK; the job lookup uses its primary key.
    # Queued retries must remain protected even if no exporter can start.
    return db.execute("""SELECT 1 FROM system_settings s JOIN export_jobs j
        ON j.id=CAST(s.value AS UNSIGNED) WHERE s.`key`>=? AND s.`key`<?
        AND j.status IN ('queued','running') LIMIT 1""", (prefix, prefix+'~')).fetchone() is not None


def cleanup(db, *, limit=128):
    """Discard terminal/missing job markers only. Unknown commits are not replayed."""
    if type(limit) is not int or not 1 <= limit <= 1024:
        raise ValueError('invalid reservation cleanup limit')
    sql.begin_write(db, 'export')
    try:
        rows = db.execute("""SELECT s.`key`,s.value FROM system_settings s LEFT JOIN export_jobs j
            ON j.id=CAST(s.value AS UNSIGNED) WHERE s.`key`>=? AND s.`key`<?
            AND (j.id IS NULL OR j.status NOT IN ('queued','running'))
            ORDER BY s.`key` LIMIT ?""", (PREFIX, PREFIX+'~', limit)).fetchall()
        if rows:
            db.executemany('DELETE FROM system_settings WHERE `key`=? AND value=?', rows)
        db.commit()
        return len(rows)
    except BaseException:
        with contextlib.suppress(Exception):db.rollback()
        raise


def expire_leases(db, *, now=None):
    """Use the same terminal lease policy as claim, even with no export budget.

    Call only from the scheduler when no local encoder is active. Individual
    FDs remain protected by flock if an expired external worker still exists.
    """
    now=int(time.time()) if now is None else now
    with db:
        sql.begin_write(db,'export')
        return db.execute("""UPDATE export_jobs SET status='failed',error=CASE WHEN EXISTS
          (SELECT 1 FROM export_cancel_requests c WHERE c.job_id=export_jobs.id)
          THEN 'Anulowano eksport' ELSE 'Przerwany eksport' END,
          worker=NULL,lease_until=NULL,updated=? WHERE status='running' AND lease_until<=?""",(now,now)).rowcount


def cleanup_pending(db, *, pages=4, limit=128):
    """Drain bounded terminal/orphan batches; release locks between pages.

    Queued and running jobs always remain protected. No lease is expired here.
    """
    if type(pages) is not int or not 1<=pages<=16:raise ValueError('invalid reservation cleanup pages')
    total=0
    for _ in range(pages):
        count=cleanup(db,limit=limit);total+=count
        if count<limit:break
    return total
