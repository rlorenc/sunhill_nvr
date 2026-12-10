#!/usr/bin/env python3
"""Offline source preparation for the MariaDB port; not a runtime migration.

Produces a private, consistent SQLite snapshot plus a typed inventory and
per-table logical checksums. No credentials or row values are printed.
The target schema and application port must be validated independently.
"""
from __future__ import annotations
import argparse
import base64
import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path


def ident(value):
    if not isinstance(value, str) or not value or '\0' in value:
        raise ValueError('invalid identifier')
    return '"' + value.replace('"', '""') + '"'


def encoded_value(value):
    if value is None: return ['null', None]
    if type(value) is int: return ['integer', str(value)]
    if type(value) is float: return ['real', value.hex()]
    if type(value) is str: return ['text', value]
    if type(value) is bytes: return ['blob', base64.b64encode(value).decode('ascii')]
    raise TypeError('unsupported source value')


def row_bytes(row):
    return json.dumps([encoded_value(v) for v in row], ensure_ascii=True,
                      separators=(',', ':')).encode('ascii')


def inventory(db):
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise RuntimeError('source integrity check failed')
    if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise RuntimeError('source has foreign key violations; no data exported')
    schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
    result = {'schema': [dict(zip(('type','name','table','sql'), r)) for r in schema], 'tables': {}}
    for kind, table, _, _ in schema:
        if kind != 'table': continue
        columns = db.execute(f'PRAGMA table_info({ident(table)})').fetchall()
        keys = [r[1] for r in sorted((r for r in columns if r[5]), key=lambda r:r[5])]
        if not keys:
            raise RuntimeError(f'table without primary key requires explicit migration policy: {table}')
        fields = ','.join(ident(r[1]) for r in columns)
        order = ','.join(ident(key)+' COLLATE BINARY' for key in keys)
        digest = hashlib.sha256(); count = 0
        for row in db.execute(f'SELECT {fields} FROM {ident(table)} ORDER BY {order}'):
            value = row_bytes(row)
            digest.update(len(value).to_bytes(8, 'big')); digest.update(value); count += 1
        result['tables'][table] = {
            'columns': [dict(zip(('cid','name','type','not_null','default','pk_order'),r)) for r in columns],
            'primary_key': keys, 'rows': count, 'sha256': digest.hexdigest(),
            'foreign_keys': [list(r) for r in db.execute(f'PRAGMA foreign_key_list({ident(table)})')],
            'indexes': [{'definition': list(r), 'columns': [list(x) for x in db.execute(f'PRAGMA index_xinfo({ident(r[1])})')]} for r in db.execute(f'PRAGMA index_list({ident(table)})')],
        }
    return result


def open_readonly(path):
    path=Path(path)
    if path.is_symlink() or not path.is_file():raise ValueError('source must be an existing regular file')
    return sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=5)


def prepare(source, destination):
    source=Path(source);destination=Path(destination)
    if destination.exists() or destination.is_symlink():raise FileExistsError(destination)
    # Private directory from first creation. Failure never replaces the source.
    work=Path(tempfile.mkdtemp(prefix='.sunhill-migration-',dir=destination.parent))
    try:
        snapshot=work/'source.sqlite'
        fd=os.open(snapshot,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
        with contextlib.closing(open_readonly(source)) as src, contextlib.closing(sqlite3.connect(snapshot)) as dst:
            src.backup(dst)
            if dst.execute('PRAGMA journal_mode=DELETE').fetchone()[0]!='delete':raise RuntimeError('snapshot not self-contained')
            report=inventory(dst)
        report['snapshot_bytes']=snapshot.stat().st_size
        with snapshot.open('rb') as f:report['snapshot_sha256']=hashlib.file_digest(f,'sha256').hexdigest();os.fsync(f.fileno())
        fd=os.open(work/'inventory.json',os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(report,f,ensure_ascii=True,indent=2,sort_keys=True);f.flush();os.fsync(f.fileno())
        # Atomic publication without replacing a pre-existing nonempty directory.
        # A caller-controlled private parent is required for offline maintenance.
        if destination.exists() or destination.is_symlink():raise FileExistsError(destination)
        for directory in (work,):
            sync=os.open(directory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(sync)
            finally:os.close(sync)
        os.rename(work,destination)
        sync=os.open(destination.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(sync)
        finally:os.close(sync)
        return {'tables':len(report['tables']),'rows':sum(t['rows'] for t in report['tables'].values()),'snapshot_bytes':report['snapshot_bytes']}
    except BaseException:
        import shutil
        shutil.rmtree(work,ignore_errors=True)
        raise


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path);parser.add_argument('destination',type=Path)
    parser.add_argument('--offline',action='store_true',help='confirm all application writers have been stopped')
    args=parser.parse_args()
    if not args.offline:parser.error('stop all application writers and explicitly confirm --offline')
    print(json.dumps(prepare(args.source,args.destination)))
