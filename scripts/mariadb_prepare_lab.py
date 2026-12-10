#!/usr/bin/env python3
"""Prepare a disposable MariaDB laboratory from an existing SQLite source.

This never selects the database in the running NVR or changes services. A
failure leaves the test schema for diagnosis; the original source is untouched.
Use a separate, EMPTY database named sunhill_test_*. Credentials are not saved.
"""
from __future__ import annotations
import argparse
import contextlib
import getpass
import json
import os
import re
from pathlib import Path
from mariadb_migration_source import prepare,open_readonly
from mariadb_schema import provision,provision_runtime_locks
from mariadb_migration_copy import copy_snapshot


def verify_runtime(conn):
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT version FROM schema_migrations ORDER BY version')
        if [row[0] for row in cur.fetchall()]!=list(range(1,20)):
            raise RuntimeError('migration history differs from supported schema 19')
        cur.execute('SELECT id,highwater FROM archive_recording_sequence')
        rows=cur.fetchall()
        if len(rows)!=1 or rows[0][0]!=1:raise RuntimeError('missing archive identity sequence')
        highwater=rows[0][1]
        cur.execute('SELECT COALESCE(MAX(id),0) FROM recordings')
        if highwater<cur.fetchone()[0]:raise RuntimeError('archive identity sequence is stale')
        cur.execute('SELECT id FROM archive_scan_state')
        if cur.fetchall()!=[(1,)]:raise RuntimeError('missing archive scan state')
        cur.execute('SELECT name FROM sunhill_runtime_locks ORDER BY name')
        if cur.fetchall()!=[(name,) for name in ('archive','authorization','backup','export')]:
            raise RuntimeError('invalid MariaDB runtime lock inventory')
    return highwater


def prepare_lab(source, destination, conn, *, expected_database):
    if not isinstance(expected_database,str) or not re.fullmatch(r'sunhill_test_[A-Za-z0-9_]{1,51}',expected_database):
        raise ValueError('only disposable sunhill_test_* schemas are allowed')
    if conn.autocommit:raise ValueError('autocommit must be disabled')
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT DATABASE()')
        if cur.fetchone()!=(expected_database,):raise RuntimeError('wrong target database')
        cur.execute('SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()')
        if cur.fetchone()[0]!=0:raise RuntimeError('target schema must be empty')
    snapshot=prepare(source,destination)
    with contextlib.closing(open_readonly(Path(destination)/'source.sqlite')) as src:
        tables=provision(src,conn)
    copied=copy_snapshot(destination,conn)
    if tables!=snapshot['tables'] or copied['tables']!=tables or copied['rows']!=snapshot['rows']:
        raise RuntimeError('verified import inventory differs')
    provision_runtime_locks(conn)
    highwater=verify_runtime(conn)
    report={'database':expected_database,'tables':tables,'rows':copied['rows'],'snapshot_bytes':snapshot['snapshot_bytes'],
            'archive_recording_highwater':highwater,'status':'verified_lab_import_only','cutover':False}
    target=Path(destination)/'lab-result.json'
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'w',encoding='utf-8') as f:json.dump(report,f,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path);parser.add_argument('snapshot',type=Path)
    parser.add_argument('--socket',default='/run/mysqld/mysqld.sock');parser.add_argument('--user',required=True);parser.add_argument('--database',required=True)
    parser.add_argument('--confirm-empty-isolated-target',action='store_true')
    args=parser.parse_args()
    if not args.confirm_empty_isolated_target or not re.fullmatch(r'sunhill_test_[A-Za-z0-9_]{1,51}',args.database):
        parser.error('requires explicitly confirmed disposable sunhill_test_* database')
    import mariadb
    with contextlib.closing(mariadb.connect(unix_socket=args.socket,user=args.user,password=getpass.getpass('MariaDB password: '),database=args.database,autocommit=False)) as conn:
        print(json.dumps(prepare_lab(args.source,args.snapshot,conn,expected_database=args.database)))
