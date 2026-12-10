"""Database creation, migrations and connection policy for Sunhill services."""
from __future__ import annotations
import os
import contextlib
from urllib.parse import quote
import sqlite3
import stat
from pathlib import Path
from . import sql_dialect as sql, mariadb_runtime
from .config import MariaDBTarget

try:
    import mariadb as _driver
except ImportError:
    _driver=None
_driver_error=getattr(_driver,'Error',None)
DB_ERRORS=(sqlite3.Error,mariadb_runtime.ConnectionUnusable) + ((_driver_error,) if isinstance(_driver_error,type) and issubclass(_driver_error,Exception) else ())

def target(config):
    return getattr(config,'mariadb',None) or config.database

def is_mariadb_target(value):
    return isinstance(value,MariaDBTarget)

def require_sqlite(config):
    if is_mariadb_target(target(config)):
        raise RuntimeError('operation not yet supported for MariaDB; refusing to access old SQLite database')

def _password(path):
    # Never follow a final-component symlink or accept public/writeable secrets.
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as handle:
        info=os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid not in (0,os.geteuid())
            or info.st_mode & 0o137):raise ValueError('MariaDB password file must be private')
        raw=handle.read(4097)
    if len(raw)>4096:raise ValueError('MariaDB password too long')
    if raw.endswith(b'\n'):raw=raw[:-1]
    if b'\n' in raw or b'\r' in raw or b'\0' in raw or not raw:raise ValueError('invalid MariaDB password')
    return raw.decode('utf-8')

def _open_mariadb(value,busy_ms,*,read_only=False):
    return mariadb_runtime.connect(unix_socket=value.unix_socket,user=value.user,
        password=_password(value.password_file),database=value.database,
        lock_wait_seconds=max(1,min(5,(busy_ms+999)//1000)),read_only=read_only)

def open_readonly(path,*,timeout=10):
    if is_mariadb_target(path):return _open_mariadb(path,min(10000,max(1,int(timeout*1000))),read_only=True)
    return sqlite3.connect('file:'+quote(str(path),safe='/')+'?mode=ro',uri=True,timeout=timeout)

def is_transient(error):
    return is_busy(error) or isinstance(error,mariadb_runtime.ConnectionUnusable) or mariadb_runtime.error_number(error) in (1040,1053,1205,1213,1927,2002,2003,2006,2013,2055,3024)


MIGRATIONS = {
1: '''
CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE camera_details (
 camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE,
 main_url TEXT NOT NULL, sub_url TEXT,
 record_mode TEXT NOT NULL CHECK(record_mode IN ('rtsp','none')),
 last_file_at INTEGER, last_error TEXT, recording_since INTEGER NOT NULL DEFAULT 0,
 onvif_url TEXT, onvif_username TEXT, onvif_password TEXT, clock_offset REAL, clock_checked INTEGER, clock_error TEXT
);
CREATE TABLE protected_files (
 relative_path TEXT PRIMARY KEY, reason TEXT NOT NULL DEFAULT '',
 created_by INTEGER NOT NULL REFERENCES users(id), created_at INTEGER NOT NULL
);
CREATE TABLE saved_layouts (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 name TEXT NOT NULL, camera_ids TEXT NOT NULL,
 UNIQUE(user_id,name)
);
CREATE TABLE camera_health (
 camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE,
 state TEXT NOT NULL, changed_at INTEGER NOT NULL, last_checked INTEGER NOT NULL
);
CREATE TABLE pending_notifications (
 id INTEGER PRIMARY KEY, camera_id INTEGER REFERENCES cameras(id) ON DELETE CASCADE,
 source TEXT NOT NULL, state TEXT NOT NULL, created_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE system_health (
 name TEXT PRIMARY KEY, state TEXT NOT NULL, changed_at INTEGER NOT NULL
);
CREATE TABLE event_markers (
 id INTEGER PRIMARY KEY, camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
 started_at INTEGER NOT NULL, ended_at INTEGER, event_type TEXT NOT NULL,
 source TEXT NOT NULL, UNIQUE(camera_id,started_at,event_type,source)
);
CREATE TABLE audit_log (
 id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL,
 user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
 action TEXT NOT NULL, object_type TEXT NOT NULL, object_id TEXT NOT NULL
);
''',
2: '''
CREATE TABLE rotation_history (
 id INTEGER PRIMARY KEY, created INTEGER NOT NULL, state TEXT NOT NULL,
 before_bytes INTEGER, after_bytes INTEGER, files_count INTEGER NOT NULL,
 protected_count INTEGER NOT NULL, protected_bytes INTEGER NOT NULL
);
CREATE TABLE rotation_preview_jobs (
 id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
 status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed')),
 created INTEGER NOT NULL, updated INTEGER NOT NULL, result_json TEXT, error TEXT
);
CREATE INDEX idx_rotation_preview_status ON rotation_preview_jobs(status,created,id);
''',
3: '''
CREATE TABLE stream_health (
 camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE,
 state TEXT NOT NULL CHECK(state IN ('unknown','available','unavailable')),
 failures INTEGER NOT NULL DEFAULT 0, checked_at INTEGER NOT NULL, changed_at INTEGER NOT NULL
);
''',
4: '''
CREATE TABLE service_health (
 name TEXT PRIMARY KEY, state TEXT NOT NULL CHECK(state IN ('unknown','active','inactive')),
 failures INTEGER NOT NULL DEFAULT 0, checked_at INTEGER NOT NULL, changed_at INTEGER NOT NULL
);
''',
5: '''
ALTER TABLE camera_details ADD COLUMN onvif_auth TEXT NOT NULL DEFAULT 'digest' CHECK(onvif_auth IN ('digest','wsse'));
''',
6: '''
CREATE INDEX idx_pending_notifications_source_id ON pending_notifications(source,id);
''',
7: '''
CREATE TABLE IF NOT EXISTS export_cancel_requests (
 job_id INTEGER PRIMARY KEY REFERENCES export_jobs(id) ON DELETE CASCADE,
 requested_at INTEGER NOT NULL
);
''',
8: '''
ALTER TABLE pending_notifications ADD COLUMN origin TEXT NOT NULL DEFAULT '' CHECK(origin IN ('','onvif'));
''',
9: '''
ALTER TABLE event_markers ADD COLUMN last_seen INTEGER;
ALTER TABLE event_markers ADD COLUMN zone TEXT;
ALTER TABLE event_markers ADD COLUMN box_json TEXT;
CREATE INDEX idx_event_camera_time ON event_markers(camera_id,started_at,id);
CREATE INDEX idx_event_time ON event_markers(started_at,id);
CREATE INDEX idx_event_open ON event_markers(camera_id,source,event_type) WHERE ended_at IS NULL;
CREATE INDEX idx_event_retention ON event_markers(camera_id,source,ended_at) WHERE ended_at IS NOT NULL;
CREATE TABLE camera_event_options (
 camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), mask INTEGER NOT NULL CHECK(mask BETWEEN 0 AND 255),
 retention_days INTEGER NOT NULL CHECK(retention_days BETWEEN 1 AND 3650)
);
CREATE TABLE camera_event_status (
 camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE,
 transport TEXT NOT NULL, state TEXT NOT NULL, checked_at INTEGER NOT NULL, supported TEXT NOT NULL
);
''',
10: '''
CREATE TABLE live_workspaces (
 user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
 state_json TEXT NOT NULL
);
''',
11: '''
CREATE TABLE camera_metadata_options (
 camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE,
 enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), retention_days INTEGER NOT NULL CHECK(retention_days BETWEEN 1 AND 30), rules_json TEXT NOT NULL
);
CREATE TABLE camera_metadata_status (
 camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE, state TEXT NOT NULL, checked_ms INTEGER NOT NULL
);
CREATE TABLE camera_metadata_latest (
 camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE, stamp_ms INTEGER NOT NULL, received_ms INTEGER NOT NULL, objects_json TEXT NOT NULL, session TEXT NOT NULL
);
CREATE TABLE camera_metadata_history (
 camera_id INTEGER REFERENCES cameras(id) ON DELETE CASCADE, stamp_ms INTEGER NOT NULL, objects_json TEXT NOT NULL, session TEXT NOT NULL, PRIMARY KEY(camera_id,stamp_ms)
) WITHOUT ROWID;
''',
12: '''
UPDATE camera_event_options SET mask=255;
''',
13: '''
ALTER TABLE camera_metadata_options ADD COLUMN source_mode TEXT NOT NULL DEFAULT 'auto' CHECK(source_mode IN ('auto','local'));
CREATE TABLE face_profiles (id TEXT PRIMARY KEY, label TEXT NOT NULL, model_sha256 TEXT NOT NULL);
CREATE TABLE face_templates (id INTEGER PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES face_profiles(id) ON DELETE CASCADE, feature_json TEXT NOT NULL);
CREATE INDEX idx_face_templates_profile ON face_templates(profile_id);
''',
14: '''
CREATE TABLE camera_diagnosis (camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE, fingerprint TEXT NOT NULL, checked INTEGER NOT NULL, result_json TEXT NOT NULL);
CREATE TABLE camera_motion_latest (camera_id INTEGER PRIMARY KEY REFERENCES cameras(id) ON DELETE CASCADE, stamp_ms INTEGER NOT NULL, objects_json TEXT NOT NULL, session TEXT NOT NULL);
CREATE TABLE camera_motion_history (camera_id INTEGER REFERENCES cameras(id) ON DELETE CASCADE, stamp_ms INTEGER NOT NULL, objects_json TEXT NOT NULL, session TEXT NOT NULL, PRIMARY KEY(camera_id,stamp_ms)) WITHOUT ROWID;
''',
15: '''
CREATE TABLE camera_native_capabilities (camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE, fingerprint TEXT NOT NULL, kind TEXT NOT NULL, PRIMARY KEY(camera_id,fingerprint,kind));
UPDATE camera_metadata_options SET source_mode='auto';
DELETE FROM camera_metadata_latest;
DELETE FROM camera_motion_latest;
''',
16: '''
CREATE INDEX idx_event_interval_end ON event_markers(COALESCE(ended_at,last_seen,started_at),started_at,camera_id);
CREATE INDEX idx_event_object_recent ON event_markers(camera_id,event_type,started_at DESC) WHERE source='camera-object';
''',
17: '''
CREATE TABLE backup_jobs (
 id TEXT PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
 start TEXT NOT NULL, end TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL,
 expires INTEGER NOT NULL, next_attempt INTEGER NOT NULL, status TEXT NOT NULL,
 credentials BLOB, protocol TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 error TEXT, manifest_json TEXT
);
CREATE INDEX idx_backup_ready ON backup_jobs(status,next_attempt,created);
CREATE TABLE backup_cameras (job_id TEXT NOT NULL REFERENCES backup_jobs(id) ON DELETE CASCADE,
 camera_id INTEGER NOT NULL, slug TEXT NOT NULL, PRIMARY KEY(job_id,camera_id));
CREATE INDEX idx_backup_camera_slug ON backup_cameras(slug,job_id);
CREATE TABLE backup_files (job_id TEXT NOT NULL REFERENCES backup_jobs(id) ON DELETE CASCADE,
 camera_id INTEGER NOT NULL, relative_path TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
 size INTEGER NOT NULL, sha256 TEXT NOT NULL, remote_path TEXT NOT NULL,
 PRIMARY KEY(job_id,relative_path));
CREATE TABLE backup_progress (job_id TEXT NOT NULL REFERENCES backup_jobs(id) ON DELETE CASCADE,
 relative_path TEXT NOT NULL, bytes_read INTEGER NOT NULL, total INTEGER NOT NULL,
 read_bps INTEGER NOT NULL, updated INTEGER NOT NULL, PRIMARY KEY(job_id,relative_path));
CREATE TABLE backup_attempts (job_id TEXT NOT NULL REFERENCES backup_jobs(id) ON DELETE CASCADE,
 relative_path TEXT NOT NULL, next_attempt INTEGER NOT NULL, attempts INTEGER NOT NULL,
 PRIMARY KEY(job_id,relative_path));
ALTER TABLE pending_notifications ADD COLUMN details_json TEXT;
''',
18: '''
ALTER TABLE backup_jobs ADD COLUMN incident_id TEXT;
ALTER TABLE backup_jobs ADD COLUMN destination_key TEXT;
UPDATE backup_jobs SET incident_id=event_id;
CREATE INDEX idx_backup_incident ON backup_jobs(incident_id,destination_key,status);
ALTER TABLE backup_files ADD COLUMN segment_id TEXT;
ALTER TABLE backup_files ADD COLUMN reused INTEGER NOT NULL DEFAULT 0;
CREATE TABLE backup_segments (
 incident_id TEXT NOT NULL, destination_key TEXT NOT NULL, segment_id TEXT NOT NULL,
 camera_id INTEGER NOT NULL, slug TEXT NOT NULL, recording_id INTEGER NOT NULL,
 relative_path TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
 size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, identity TEXT,
 remote_path TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','uploading','completed')),
 owner TEXT, attempts INTEGER NOT NULL DEFAULT 0, sha256 TEXT,
 PRIMARY KEY(incident_id,destination_key,segment_id),
 CHECK((state='uploading')=(owner IS NOT NULL)),
 CHECK((state='completed')=(sha256 IS NOT NULL))
);
CREATE INDEX idx_backup_segments_coverage ON backup_segments(incident_id,destination_key,state,camera_id,start);
''',
19: '''
CREATE TABLE backup_incidents (incident_id TEXT PRIMARY KEY, layout_version INTEGER NOT NULL CHECK(layout_version IN (1,2)), created INTEGER NOT NULL);
INSERT INTO backup_incidents SELECT incident_id,1,min(created) FROM backup_jobs WHERE incident_id IS NOT NULL GROUP BY incident_id;
INSERT OR IGNORE INTO backup_incidents SELECT DISTINCT incident_id,1,0 FROM backup_segments;
CREATE TABLE backup_incident_cameras (incident_id TEXT NOT NULL REFERENCES backup_incidents(incident_id), camera_id INTEGER NOT NULL, directory_name TEXT NOT NULL, PRIMARY KEY(incident_id,camera_id));
ALTER TABLE backup_segments ADD COLUMN path_finalized INTEGER NOT NULL DEFAULT 1 CHECK(path_finalized IN (0,1));
ALTER TABLE backup_segments ADD COLUMN expected_sha256 TEXT;
CREATE UNIQUE INDEX idx_backup_segment_remote ON backup_segments(incident_id,destination_key,remote_path) WHERE path_finalized=1;
CREATE INDEX idx_backup_segment_alias ON backup_segments(incident_id,segment_id,state);
'''
}

def open_db(path: Path, busy_ms: int = 10000, *, create: bool = False) -> sqlite3.Connection:
    if type(busy_ms) is not int or not 1<=busy_ms<=10000:
        raise ValueError('invalid database busy timeout')
    if is_mariadb_target(path):
        if create:raise ValueError('MariaDB schema must be provisioned explicitly')
        return _open_mariadb(path,busy_ms)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError('database path must be absolute and not a symlink')
    if create:
        # Use an exclusive create and restrictive initial mode; caller provisions
        # a private directory and is responsible for group ownership if shared.
        fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,'O_NOFOLLOW',0),0o600)
        os.close(fd)
    info=path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
        raise ValueError('database must be a private regular file')
    db=sqlite3.connect(str(path),timeout=busy_ms/1000)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute(f'PRAGMA busy_timeout={busy_ms}')
        if db.execute('PRAGMA journal_mode=WAL').fetchone()!=('wal',):
            raise RuntimeError('database does not support WAL journal mode')
        return db
    except BaseException:
        db.close();raise

def is_busy(error: sqlite3.Error) -> bool:
    code=getattr(error,'sqlite_errorcode',None)
    if code is not None:return (code & 255) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED)
    return isinstance(error,sqlite3.OperationalError) and str(error).lower() in ('database is locked','database table is locked','database is busy')


def migrate(db: sqlite3.Connection) -> None:
    """Apply ordered idempotent migrations transactionally.

    Core users/cameras tables must be initialized before this migration.
    """
    db.execute('CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY)')
    db.commit()
    completed={r[0] for r in db.execute('SELECT version FROM schema_migrations')}
    unknown=completed-set(MIGRATIONS)
    if unknown:
        raise RuntimeError('database version newer than application')
    for version,sql in sorted(MIGRATIONS.items()):
        if version in completed:continue
        # Each migration consists of static statements shipped in the release.
        statements=[x.strip() for x in sql.split(';') if x.strip()]
        db.execute('BEGIN IMMEDIATE')
        try:
            for statement in statements:db.execute(statement)
            db.execute('INSERT INTO schema_migrations(version) VALUES (?)',(version,))
            db.commit()
        except BaseException:
            db.rollback();raise

def allocate_camera_id(db: sqlite3.Connection) -> int:
    """Never assign a deleted camera's identity to a different camera.

    Historical exports and saved layouts can outlive the original camera.
    Call under a write transaction so concurrent creation is serialized.
    """
    if not db.in_transaction:raise RuntimeError('camera allocation requires a transaction')
    sql.lock_existing(db,'authorization')
    previous=db.execute("SELECT value FROM system_settings WHERE `key`='camera_id_highwater'").fetchone()
    try:highwater=int(previous[0]) if previous else 0
    except (TypeError,ValueError) as exc:raise RuntimeError('invalid camera identity counter') from exc
    if not 0<=highwater<=9_999_999_999:raise RuntimeError('invalid camera identity counter')
    camera_max=db.execute('SELECT COALESCE(MAX(id),0) FROM cameras').fetchone()[0]
    export_max=db.execute('SELECT COALESCE(MAX(camera_id),0) FROM export_jobs').fetchone()[0]
    audit_max=db.execute(sql.choose(db,"SELECT COALESCE(MAX(CAST(object_id AS INTEGER)),0) FROM audit_log WHERE object_type='camera' AND action IN ('camera.create','camera.delete')","SELECT COALESCE(MAX(CAST(object_id AS SIGNED)),0) FROM audit_log WHERE object_type='camera' AND action IN ('camera.create','camera.delete')")).fetchone()[0]
    result=max(highwater,camera_max,export_max,audit_max)+1
    if result>9_999_999_999:raise RuntimeError('camera identity space exhausted')
    sql.settings_set(db,'camera_id_highwater',str(result))
    return result

def backup(db: sqlite3.Connection, target: Path) -> None:
    """Produce a consistent SQLite backup without replacing an existing file."""
    import contextlib
    fd=os.open(target,os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,'O_NOFOLLOW',0),0o600)
    os.close(fd)
    try:
        with contextlib.closing(sqlite3.connect(str(target))) as dest:
            db.backup(dest)
            # Backups must remain self-contained after the connection closes;
            # otherwise WAL sidecars may be required for restoration.
            if dest.execute('PRAGMA journal_mode=DELETE').fetchone()[0].lower()!='delete':
                raise RuntimeError('cannot finalize backup journal')
            if dest.execute('PRAGMA integrity_check').fetchone()!=('ok',):
                raise RuntimeError('backup integrity check failed')
            if dest.execute('PRAGMA foreign_key_check').fetchone() is not None:
                raise RuntimeError('backup foreign key check failed')
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def rtsp_only(db: sqlite3.Connection) -> bool:
    row=db.execute("SELECT value FROM system_settings WHERE `key`='recording_transport'").fetchone()
    return row is not None and row[0]=='rtsp-only'



def require_recording_modes(db: sqlite3.Connection) -> None:
    """Reject unsupported historical recording modes without converting them."""
    if db.execute("SELECT 1 FROM camera_details WHERE record_mode NOT IN ('rtsp','none') LIMIT 1").fetchone():
        raise RuntimeError('unsupported recording mode; a clean installation is required')

def mark_rtsp(db: sqlite3.Connection) -> None:
    require_recording_modes(db)
    with db:
        sql.settings_set(db,'recording_transport','rtsp-only')
