"""Persist protected archive paths. Protected fragments protect their source files."""
from __future__ import annotations
from .mariadb_runtime import Connection
import contextlib
import hashlib
import secrets
import time
from pathlib import PurePosixPath
from . import sql_dialect as sql

MAX_BATCH = 5000

def version_key(path):
    return 'manual-version:'+hashlib.sha256(path.encode()).hexdigest()


def validate_relative(value: str) -> None:
    if not isinstance(value,str) or not value or '\\' in value or '\0' in value:
        raise ValueError('invalid recording path')
    path=PurePosixPath(value)
    if path.is_absolute() or len(path.parts)!=5 or any(p in ('','.','..') for p in path.parts):
        raise ValueError('invalid recording path')
    if str(path)!=value:
        raise ValueError('non-canonical recording path')

def protect(db: Connection, paths: list[str], user_id: int, reason: str = '', *, now: int | None = None) -> int:
    if not 1 <= len(paths) <= MAX_BATCH or user_id <= 0 or len(reason)>512 or '\0' in reason:
        raise ValueError('invalid protection request')
    for p in paths:validate_relative(p)
    now=int(time.time()) if now is None else now
    unique=tuple(dict.fromkeys(paths))
    count=0
    with contextlib.nullcontext() if db.in_transaction else db:
        sql.ensure_write(db,'archive')
        for p in unique:
            # Only files already indexed as recordings may be protected.
            if not db.execute('SELECT 1 FROM recordings WHERE relative_path=?',(p,)).fetchone():
                raise ValueError('unknown recording')
            inserted=sql.insert_once(db,'protected_files',('relative_path','reason','created_by','created_at'),('relative_path',),(p,reason,user_id,now))
            if inserted:
                sql.settings_set(db,version_key(p),secrets.token_hex(16))
                count+=1
    return count

def is_protected(db: Connection, relative: str) -> bool:
    validate_relative(relative)
    return db.execute('SELECT 1 FROM protected_files WHERE relative_path=?',(relative,)).fetchone() is not None

def unprotect(db: Connection, paths: list[str]) -> int:
    if len(paths)>MAX_BATCH:raise ValueError('too many recordings')
    for p in paths:validate_relative(p)
    with contextlib.nullcontext() if db.in_transaction else db:
        sql.ensure_write(db,'archive')
        count=0
        for p in set(paths):
            count+=db.execute('DELETE FROM protected_files WHERE relative_path=?',(p,)).rowcount
            db.execute('DELETE FROM system_settings WHERE `key`=?',(version_key(p),))
        return count
