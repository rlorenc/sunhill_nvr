"""Native MariaDB connection policy for Sunhill services."""
from __future__ import annotations
from .mariadb_runtime import Connection
import os
import stat
from . import sql_dialect as sql, mariadb_runtime
from .config import MariaDBTarget

try:
    import mariadb as _driver
except ImportError:
    _driver=None
_driver_error=getattr(_driver,'Error',None)
DB_ERRORS=(mariadb_runtime.ConnectionUnusable,) + ((_driver_error,) if isinstance(_driver_error,type) and issubclass(_driver_error,Exception) else ())

def target(config):
    value=config.mariadb
    if not is_mariadb_target(value):raise ValueError('MariaDB configuration required')
    return value

def is_mariadb_target(value):
    return isinstance(value,MariaDBTarget)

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
    if not is_mariadb_target(path):raise ValueError('MariaDB configuration required')
    return _open_mariadb(path,min(10000,max(1,int(timeout*1000))),read_only=True)


def open_db(path, busy_ms: int=10000, *, create: bool=False):
    if type(busy_ms) is not int or not 1<=busy_ms<=10000:raise ValueError('invalid database busy timeout')
    if not is_mariadb_target(path) or create:raise ValueError('provisioned MariaDB configuration required')
    return _open_mariadb(path,busy_ms)


def is_busy(error):
    return mariadb_runtime.is_contention(error)


def is_transient(error):
    return isinstance(error,mariadb_runtime.ConnectionUnusable) or mariadb_runtime.error_number(error) in (1040,1053,1205,1213,1927,2002,2003,2006,2013,2055,3024)


def allocate_camera_id(db: Connection) -> int:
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
    audit_max=db.execute("SELECT COALESCE(MAX(CAST(object_id AS SIGNED)),0) FROM audit_log WHERE object_type='camera' AND action IN ('camera.create','camera.delete')").fetchone()[0]
    result=max(highwater,camera_max,export_max,audit_max)+1
    if result>9_999_999_999:raise RuntimeError('camera identity space exhausted')
    sql.settings_set(db,'camera_id_highwater',str(result))
    return result

def rtsp_only(db: Connection) -> bool:
    row=db.execute("SELECT value FROM system_settings WHERE `key`='recording_transport'").fetchone()
    return row is not None and row[0]=='rtsp-only'



def require_recording_modes(db: Connection) -> None:
    """Reject unsupported historical recording modes without converting them."""
    if db.execute("SELECT 1 FROM camera_details WHERE record_mode NOT IN ('rtsp','none') LIMIT 1").fetchone():
        raise RuntimeError('unsupported recording mode; a clean installation is required')

def mark_rtsp(db: Connection) -> None:
    require_recording_modes(db)
    with db:
        sql.settings_set(db,'recording_transport','rtsp-only')
