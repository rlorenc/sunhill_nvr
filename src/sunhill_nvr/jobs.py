"""Persistent, lease-based export queue (storage layer only)."""
from __future__ import annotations
from .mariadb_runtime import Connection
import json
import math
import secrets
import time
from dataclasses import dataclass
from . import sql_dialect as sql

def camera_ids(camera_id: int, request: dict) -> tuple[int, ...]:
    # Zero is reserved for montage jobs: older releases cannot authorize them
    # as a single-camera export, including after a downgrade.
    if camera_id != 0:
        if camera_id < 1 or 'montage' in request:raise ValueError('invalid camera')
        return (camera_id,)
    cuts=request.get('montage')
    if not isinstance(cuts,list) or not 1<=len(cuts)<=100:raise ValueError('invalid montage')
    ids=[]
    for cut in cuts:
        if not isinstance(cut,dict) or set(cut)!={'camera_id','start','end'}:raise ValueError('invalid cut')
        cid=cut['camera_id']
        if type(cid) is not int or not 1<=cid<=9999999999:raise ValueError('invalid camera')
        ids.append(cid)
    return tuple(dict.fromkeys(ids))


def may_download(db, user, camera_id, request):
    from . import security
    try:ids=camera_ids(camera_id,request)
    except (ValueError,TypeError,AttributeError):return False
    return all(security.may_access(db,user,cid,download=True) for cid in ids)


def enqueue(db: Connection, user_id: int, camera_id: int, request: dict, *, now: int | None = None) -> int:
    if user_id <= 0 or camera_id < 0 or not isinstance(request, dict):
        raise ValueError('invalid job')
    camera_ids(camera_id,request)
    encoded = json.dumps(request, allow_nan=False, ensure_ascii=False, separators=(',', ':'))
    if len(encoded.encode('utf-8')) > 16000:
        raise ValueError('request too large')
    now = int(time.time()) if now is None else now
    # Enqueue creates a new native AUTO_INCREMENT row. Claim still holds
    # the domain lock when counting and admitting running jobs.
    with db:
        c=db.execute('INSERT INTO export_jobs(user_id,camera_id,request_json,status,created,updated) VALUES (?,?,?,\'queued\',?,?)',
                     (user_id,camera_id,encoded,now,now))
        return int(c.lastrowid)

@dataclass(frozen=True)
class Job:
    id: int
    user_id: int
    camera_id: int
    request: dict
    lease_token: str

def claim(db: Connection, *, now: int | None = None, lease_seconds: int = 120, max_running: int = 1) -> Job | None:
    """Claim one job. A dedicated transactional lock serializes competing workers."""
    now = int(time.time()) if now is None else now
    if not 10 <= lease_seconds <= 3600 or type(max_running) is not int or not 1<=max_running<=2:
        raise ValueError('invalid lease or concurrency')
    sql.begin_write(db,'export')
    try:
        db.execute("""UPDATE export_jobs SET status='failed',error=CASE WHEN EXISTS
          (SELECT 1 FROM export_cancel_requests c WHERE c.job_id=export_jobs.id)
          THEN 'Anulowano eksport' ELSE 'Przerwany eksport' END,
          worker=NULL,lease_until=NULL,updated=? WHERE status='running' AND lease_until<=?""",(now,now))
        if db.execute("SELECT COUNT(*) FROM export_jobs WHERE status='running'").fetchone()[0]>=max_running:
            db.commit(); return None
        row=db.execute("SELECT id,user_id,camera_id,request_json FROM export_jobs WHERE status='queued' ORDER BY created,id LIMIT 1").fetchone()
        if not row:
            db.commit();return None
        token=secrets.token_urlsafe(32)
        db.execute("UPDATE export_jobs SET status='running',worker=?,lease_until=?,updated=? WHERE id=? AND status='queued'",(token,now+lease_seconds,now,row[0]))
        db.commit()
        return Job(row[0],row[1],row[2],json.loads(row[3]),token)
    except BaseException:
        db.rollback();raise

def heartbeat(db: Connection, job: Job, progress: float, *, now: int | None = None, lease_seconds: int = 120) -> bool:
    if not math.isfinite(progress) or not 0 <= progress <= 1 or not 10 <= lease_seconds <= 3600:
        raise ValueError('invalid progress or lease')
    now = int(time.time()) if now is None else now
    # A heartbeat only extends the same live lease; it never admits a new
    # job or changes its status. The UPDATE serializes on this job's row.
    # Claim/cancel/completion retain their cross-operation synchronization.
    with db:
        c=db.execute("""UPDATE export_jobs SET progress=?,updated=?,lease_until=? WHERE id=? AND status='running' AND worker=? AND lease_until>?
          AND NOT EXISTS (SELECT 1 FROM export_cancel_requests c WHERE c.job_id=export_jobs.id)""",(progress,now,now+lease_seconds,job.id,job.lease_token,now))
        return c.rowcount == 1

def reserve_result(db: Connection, job: Job, result_name: str, *, now: int | None = None) -> bool:
    """Record the output name before writing, so interrupted output is identifiable."""
    import re
    if not re.fullmatch(r'export-'+str(job.id)+r'-[a-f0-9]{16}\.mp4',result_name):raise ValueError('invalid result name')
    now=int(time.time()) if now is None else now
    # Owner/token-checked single-row update, no cross-job invariant.
    with db:
        result=db.execute("UPDATE export_jobs SET result_name=?,updated=? WHERE id=? AND status='running' AND worker=? AND lease_until>? AND result_name IS NULL",(result_name,now,job.id,job.lease_token,now))
        return result.rowcount==1

def complete(db: Connection, job: Job, result_name: str, *, now: int | None = None, require_access: bool = False, require_reserved: bool = False) -> bool:
    import re
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}\.mp4',result_name):
        raise ValueError('unsafe result name')
    now = int(time.time()) if now is None else now
    with db:
        if require_access:sql.ensure_write(db,'authorization')
        sql.ensure_write(db,'export')
        access=""" AND EXISTS (SELECT 1 FROM users u JOIN cameras c ON c.id=export_jobs.camera_id
            WHERE u.id=export_jobs.user_id AND u.enabled=1 AND (u.role='admin' OR EXISTS
            (SELECT 1 FROM camera_permissions p WHERE p.user_id=u.id AND p.camera_id=c.id AND p.may_download=1)))""" if require_access else ''
        if require_access and job.camera_id==0:
            # Check every source atomically with publication, not just the first.
            ids=camera_ids(job.camera_id,job.request)
            access=''.join(''' AND EXISTS (SELECT 1 FROM users u JOIN cameras c ON c.id=%d
              WHERE u.id=export_jobs.user_id AND u.enabled=1 AND (u.role='admin' OR EXISTS
              (SELECT 1 FROM camera_permissions p WHERE p.user_id=u.id AND p.camera_id=c.id AND p.may_download=1)))''' % cid for cid in ids)
        reserved=' AND result_name=?' if require_reserved else ''
        parameters=(result_name,now,job.id,job.lease_token,now)+((result_name,) if require_reserved else ())
        c=db.execute("UPDATE export_jobs SET status='done',progress=1,result_name=?,worker=NULL,lease_until=NULL,updated=? WHERE id=? AND status='running' AND worker=? AND lease_until>? AND NOT EXISTS (SELECT 1 FROM export_cancel_requests c WHERE c.job_id=export_jobs.id)"+access+reserved,parameters)
        return c.rowcount == 1

FAILURE_MESSAGES={
    'montage_gap':'Brak ciągłości nagrań w montażu',
    'generic':'Nie udało się przygotować pliku',
    'permission':'Użytkownik nie ma już uprawnienia do pobierania z tej kamery',
    'disk_space':'Za mało wolnego miejsca na przygotowanie eksportu',
    'storage':'Dysk nagrań jest niedostępny lub został odłączony',
    'source_changed':'Plik źródłowy zmienił się podczas eksportu',
    'no_recordings':'Brak nagrań w wybranym zakresie',
    'ambiguous_time':'Czas nagrania jest niejednoznaczny po zmianie czasu',
    'media':'Nie można odczytać lub przetworzyć nagrania',
    'cancelled':'Anulowano eksport',
}

def request_cancel(db: Connection, job_id: int, *, now: int | None = None) -> bool:
    """Request cancellation under the caller's existing write transaction."""
    if type(job_id) is not int or job_id < 1 or not db.in_transaction:
        raise ValueError('cancellation requires a write transaction')
    now=int(time.time()) if now is None else now
    sql.lock_existing(db,'export')
    row=db.execute('SELECT status,error FROM export_jobs WHERE id=?',(job_id,)).fetchone()
    if not row:return False
    if row[0]=='queued':
        db.execute("UPDATE export_jobs SET status='failed',error=?,updated=? WHERE id=? AND status='queued'",(FAILURE_MESSAGES['cancelled'],now,job_id))
        return True
    if row[0]=='running':
        sql.insert_once(db,'export_cancel_requests',('job_id','requested_at'),('job_id',),(job_id,now))
        return True
    return row[0]=='failed' and row[1]==FAILURE_MESSAGES['cancelled']

def cancel_requested(db: Connection, job_id: int) -> bool:
    return db.execute('SELECT 1 FROM export_cancel_requests WHERE job_id=?',(job_id,)).fetchone() is not None

def fail(db: Connection, job: Job, *, now: int | None = None, reason: str = 'generic') -> bool:
    if reason not in FAILURE_MESSAGES:raise ValueError('invalid failure reason')
    now = int(time.time()) if now is None else now
    with db:
        sql.ensure_write(db,'export')
        c=db.execute("""UPDATE export_jobs SET status='failed',error=CASE WHEN EXISTS
            (SELECT 1 FROM export_cancel_requests c WHERE c.job_id=export_jobs.id) THEN ? ELSE ? END,
            worker=NULL,lease_until=NULL,updated=? WHERE id=? AND status='running' AND worker=? AND lease_until>?""",
            (FAILURE_MESSAGES['cancelled'],FAILURE_MESSAGES[reason],now,job.id,job.lease_token,now))
        return c.rowcount == 1


def defer(db: Connection, job: Job, *, now: int | None = None) -> bool:
    """Return only our live, unpublished attempt to the queue. Never replay a commit.

    Caller must remove its own temporary/output files before releasing the lease.
    Cancellation and lease expiry take precedence over a resource-pressure retry.
    """
    now=int(time.time()) if now is None else now
    with db:
        sql.ensure_write(db,'export')
        c=db.execute("""UPDATE export_jobs SET status='queued',worker=NULL,lease_until=NULL,
          progress=0,result_name=NULL,error=NULL,updated=? WHERE id=? AND status='running'
          AND worker=? AND lease_until>? AND NOT EXISTS
          (SELECT 1 FROM export_cancel_requests c WHERE c.job_id=export_jobs.id)""",(now,job.id,job.lease_token,now))
        return c.rowcount==1
