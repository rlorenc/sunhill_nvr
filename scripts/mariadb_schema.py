#!/usr/bin/env python3
"""Provision the reviewed candidate schema in an EMPTY, isolated MariaDB DB.

Not a cutover tool. DDL implicitly commits; a failed provisioning leaves a
partial disposable database. Never run against the current NVR data store.
"""
from __future__ import annotations
import argparse
import contextlib
import getpass
import json
from pathlib import Path
import re
from mariadb_migration_source import ident, open_readonly

HERE=Path(__file__).resolve().parent/'mariadb'
LEGACY={'ftp_accounts','camera_ftp_accounts'}


def shape():
    return json.loads((HERE/'source-shape.json').read_text(encoding='utf-8'))


def source_tables(db):
    """Reject unknown or divergent schemas rather than guessing conversions."""
    expected=shape()
    names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    if names-expected.keys() or expected.keys()-LEGACY-names or (names&LEGACY and not LEGACY<=names):
        raise RuntimeError('source table set differs from supported schema 19')
    for table in sorted(names):
        entry=expected[table]
        actual=[dict(zip(('cid','name','type','not_null','default','pk_order'),r)) for r in db.execute(f'PRAGMA table_info({ident(table)})')]
        if actual!=entry['columns']:
            raise RuntimeError('source column layout differs: '+table)
        fk=lambda rows:sorted((r[2],r[3],r[4],r[5],r[6],r[7]) for r in rows)
        if fk(db.execute(f'PRAGMA foreign_key_list({ident(table)})'))!=fk(entry['foreign_keys']):
            raise RuntimeError('source foreign keys differ: '+table)
        # Validate lengths and actual SQLite storage classes before DDL. Reject
        # NULL primary keys (SQLite allows some TEXT PKs to be nullable).
        # One scan per table, not one full scan per column. On a large
        # metadata table, per-column validation repeatedly walks the same
        # B-tree and can dominate the offline migration window.
        checks=[];params=[]
        for col in entry['columns']:
            n=ident(col['name']); kind=col['type'].upper()
            storage={'INTEGER':'integer','TEXT':'text','REAL':'real','BLOB':'blob'}[kind]
            pred=[f'({n} IS NOT NULL AND typeof({n})<>?)'];values=[storage]
            if col['pk_order'] or col['not_null']:pred.append(f'{n} IS NULL')
            if col['name'] in entry['bounds']:
                pred.append(f'length({n})>?');values.append(entry['bounds'][col['name']])
                # SQLite length(text) stops at NUL. The source format forbids
                # NUL in keys; reject instead of undercounting.
                pred.append(f'instr({n},char(0))>0')
            if col['name']=='username' and table in ('users','ftp_accounts'):
                pred.append(f'length(CAST({n} AS BLOB))<>length({n})')
            checks.append((' OR '.join(pred),tuple(values),col['name']))
        conditions=' OR '.join('('+pred+')' for pred,_,_ in checks)
        for _,values,_ in checks:params.extend(values)
        # CASE identifies a rejected column without printing any data. Its
        # expressions are evaluated only for a row matching the WHERE filter.
        cases=' '.join('WHEN ('+pred+') THEN ?' for pred,_,_ in checks)
        case_params=[v for _,values,name in checks for v in (*values,name)]
        invalid=db.execute(f'SELECT CASE {cases} END FROM {ident(table)} WHERE {conditions} LIMIT 1',
                           (*case_params,*params)).fetchone()
        if invalid:raise RuntimeError('source data incompatible with candidate schema: '+table+'.'+invalid[0])
    return names


def ddl_for(names):
    expected=shape()
    if names-expected.keys() or expected.keys()-LEGACY-names or (names&LEGACY and not LEGACY<=names):raise RuntimeError('invalid table set')
    sql='\n'.join(l for l in (HERE/'schema.sql').read_text(encoding='utf-8').splitlines() if not l.startswith('--'))
    statements=[]
    for statement in sql.split(';'):
        statement=statement.strip()
        if not statement:continue
        match=re.match(r'CREATE TABLE `([a-z_]+)` \(',statement)
        if not match:raise RuntimeError('unexpected DDL')
        if match[1] in names:statements.append((match[1],statement))
    if len(statements)!=len(names) or {n for n,_ in statements}!=names:raise RuntimeError('DDL inventory mismatch')
    return statements


def provision(db, conn):
    names=source_tables(db)
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT DATABASE(),@@innodb_page_size,VERSION()')
        target,page,version=cur.fetchone()
        if not target or target in ('mysql','information_schema','performance_schema','sys') or 'MariaDB' not in version or page<16384:
            raise RuntimeError('requires an isolated MariaDB database with InnoDB pages >=16KiB')
        cur.execute('SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()')
        if cur.fetchone()[0]:raise RuntimeError('target schema must be empty')
        cur.execute("SET SESSION sql_mode='STRICT_ALL_TABLES,NO_AUTO_VALUE_ON_ZERO,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION'")
        cur.execute('SET SESSION foreign_key_checks=1')
        for _,sql in ddl_for(names):cur.execute(sql)
    return len(names)


def provision_runtime_locks(conn, *, production_candidate=False):
    """Post-import lab step only; runtime locks are not source data.

    Call after verified copy, before concurrent runtime tests. The installer
    must eventually own this schema migration and validate all runtime DDL.
    """
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT DATABASE()')
        name=cur.fetchone()[0]
        if not name or not (name.startswith('sunhill_test_') or (production_candidate and name=='sunhill_nvr')):
            raise RuntimeError('runtime lock provisioning limited to isolated test databases')
        cur.execute('SELECT COUNT(*) FROM schema_migrations WHERE version=19')
        if cur.fetchone()[0]!=1:raise RuntimeError('missing migrated schema')
        cur.execute("CREATE TABLE sunhill_runtime_locks (name VARCHAR(32) PRIMARY KEY) ENGINE=InnoDB DEFAULT CHARSET=ascii COLLATE=ascii_bin")
        cur.executemany('INSERT INTO sunhill_runtime_locks(name) VALUES(?)',[(name,) for name in ('archive','export','backup','authorization')])
    conn.commit()


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('snapshot',type=Path);p.add_argument('--socket',default='/run/mysqld/mysqld.sock');p.add_argument('--user');p.add_argument('--database');p.add_argument('--confirm-empty-isolated-target',action='store_true');p.add_argument('--check-only',action='store_true');args=p.parse_args()
    with contextlib.closing(open_readonly(args.snapshot/'source.sqlite')) as src:
        if args.check_only:print(json.dumps({'tables':len(source_tables(src)),'status':'offline preflight only'}))
        else:
            if not args.confirm_empty_isolated_target or not args.user or not args.database:p.error('explicit isolated target confirmation, user and database required')
            import mariadb
            with contextlib.closing(mariadb.connect(unix_socket=args.socket,user=args.user,password=getpass.getpass('MariaDB password: '),database=args.database,autocommit=False)) as conn:
                print(json.dumps({'tables':provision(src,conn),'status':'schema only, no runtime cutover'}))
