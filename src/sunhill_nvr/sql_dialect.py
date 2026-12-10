"""Small explicit dialect primitives for the staged MariaDB port.

SQLite is retained only in the working branch until cutover is validated.
No automatic rewriting of arbitrary SQL is performed.
"""
from __future__ import annotations
import re
from . import mariadb_runtime


def is_mariadb(db):
    return getattr(db, 'dialect', None) == 'mariadb'


def begin_read(db):
    if is_mariadb(db):db.begin_snapshot()
    else:db.execute('BEGIN')


def begin_write(db, domain):
    if is_mariadb(db):
        db.begin()
        try:
            db.lock(domain)
        except BaseException:
            try:
                db.rollback()
            except Exception:
                pass
            raise
    else:
        db.execute('BEGIN IMMEDIATE')


def lock_existing(db, domain):
    if not db.in_transaction:
        raise RuntimeError('write transaction required')
    if is_mariadb(db):
        db.lock(domain)


def ensure_write(db, domain):
    """For call sites which can be nested in an existing transaction."""
    if is_mariadb(db):
        if db.in_transaction:lock_existing(db,domain)
        else:begin_write(db,domain)


def lock_camera(db, cid):
    """Lock a camera before read/modify/write of its observations.

    Future camera configuration mutations must acquire this same lock.
    """
    if is_mariadb(db):
        if not db.in_transaction:db.begin()
        result=db.execute('SELECT id FROM cameras WHERE id=? FOR UPDATE',(cid,))
        try:return result.fetchone() is not None
        finally:result.close()
    return True


def begin_camera_write(db, cid):
    if is_mariadb(db):
        db.begin()
        try:return lock_camera(db,cid)
        except BaseException:
            try:db.rollback()
            except Exception:pass
            raise
    db.execute('BEGIN IMMEDIATE')
    return True


def settings_set(db, key, value):
    return upsert(db,'system_settings',('key','value'),('key',),('value',),(key,value))


def choose(db, sqlite_sql, mariadb_sql):
    return mariadb_sql if is_mariadb(db) else sqlite_sql


def ident(name):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', name):
        raise ValueError('invalid SQL identifier')
    return '`' + name + '`'


def upsert(db, table, columns, key, updates, values):
    """Only use for reviewed tables with a single unique conflict key."""
    if not key or not updates or not set(key + updates) <= set(columns):
        raise ValueError('invalid upsert columns')
    names = ','.join(map(ident, columns))
    prefix = f'INSERT INTO {ident(table)}({names}) VALUES({",".join("?" for _ in columns)})'
    if is_mariadb(db):
        suffix = ' ON DUPLICATE KEY UPDATE ' + ','.join(f'{ident(c)}=VALUES({ident(c)})' for c in updates)
    else:
        suffix = ' ON CONFLICT(' + ','.join(map(ident,key)) + ') DO UPDATE SET ' + ','.join(f'{ident(c)}=excluded.{ident(c)}' for c in updates)
    return db.execute(prefix+suffix, values)


def insert_once(db, table, columns, key, values):
    """Ignore only an existing intended key; never use MariaDB INSERT IGNORE.

    INSERT IGNORE can silently turn invalid values/FK failures into warnings.
    A collision on another unique constraint is an error unless the intended
    key already exists (the caller must still validate its recorded contents).
    """
    if not key or not set(key) <= set(columns):
        raise ValueError('invalid insert key')
    prefix = f'INSERT INTO {ident(table)}({",".join(map(ident,columns))}) VALUES({",".join("?" for _ in columns)})'
    if not is_mariadb(db):
        return db.execute(prefix+' ON CONFLICT('+','.join(map(ident,key))+') DO NOTHING',values).rowcount
    try:
        return db.execute(prefix,values).rowcount
    except Exception as error:
        if not mariadb_runtime.is_duplicate(error):
            raise
        query = f'SELECT 1 FROM {ident(table)} WHERE '+ ' AND '.join(f'{ident(c)}=?' for c in key)+' LIMIT 1'
        if db.execute(query,tuple(values[columns.index(c)] for c in key)).fetchone() is None:
            raise
        return 0


def select_day_events(db, statement, params):
    return db.select_cte(statement,params) if is_mariadb(db) else db.execute(statement,params)



def health_upsert(db, table, columns, key, values, *, clock_reset=False):
    """Reviewed state tables; retain timestamp unless state changes (or clock moves back)."""
    expected={
        'system_health':('name','state','changed_at'),
        'camera_health':('camera_id','state','changed_at','last_checked'),
        'service_health':('name','state','failures','checked_at','changed_at'),
        'stream_health':('camera_id','state','failures','checked_at','changed_at')}
    if expected.get(table)!=columns or key!=columns[0]:raise ValueError('invalid health table')
    incoming=lambda c: 'VALUES('+ident(c)+')' if is_mariadb(db) else 'excluded.'+ident(c)
    condition='state<>'+incoming('state')
    if clock_reset:condition+=' OR changed_at>'+incoming('changed_at')+'+30'
    assignments=['changed_at=CASE WHEN '+condition+' THEN '+incoming('changed_at')+' ELSE changed_at END']
    assignments.extend(ident(c)+'='+incoming(c) for c in columns if c not in (key,'changed_at'))
    statement='INSERT INTO '+ident(table)+'('+','.join(map(ident,columns))+') VALUES('+','.join('?' for _ in columns)+')'
    statement+=(' ON DUPLICATE KEY UPDATE ' if is_mariadb(db) else ' ON CONFLICT('+ident(key)+') DO UPDATE SET ')+','.join(assignments)
    return db.execute(statement,values)


def system_health_set(db,name,state,now,*,clock_reset=False):
    return health_upsert(db,'system_health',('name','state','changed_at'),'name',(name,state,now),clock_reset=clock_reset)



def integrity_errors(db):
    if is_mariadb(db):
        import mariadb
        return (mariadb.IntegrityError,)
    import sqlite3
    return (sqlite3.IntegrityError,)
