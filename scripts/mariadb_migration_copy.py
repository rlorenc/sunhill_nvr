#!/usr/bin/env python3
"""Experimental verified copy into a separately provisioned EMPTY InnoDB schema.

This is not the NVR runtime port or a production installer. The target schema
must have been translated and reviewed separately, including constraints,
collations, generated columns and runtime-specific indexes. No DDL is issued.
"""
from __future__ import annotations
import argparse
import contextlib
import getpass
import hashlib
import json
from pathlib import Path
from mariadb_migration_source import ident, row_bytes, open_readonly, inventory
from mariadb_schema import source_tables, shape


def mysql_ident(value):
    if not isinstance(value,str) or not value or '\0' in value:raise ValueError('invalid identifier')
    return '`'+value.replace('`','``')+'`'


def dependency_order(tables):
    dependencies={name:{fk[2] for fk in meta['foreign_keys']} for name,meta in tables.items()}
    if any(not deps<=tables.keys() for deps in dependencies.values()):raise RuntimeError('missing referenced table in source')
    remaining=set(tables);ordered=[]
    while remaining:
        ready=sorted(name for name in remaining if not (dependencies[name]&remaining))
        if not ready:raise RuntimeError('cyclic foreign keys require an explicit migration policy')
        ordered.extend(ready);remaining.difference_update(ready)
    return ordered


def digest_rows(rows):
    digest=hashlib.sha256();count=0
    for row in rows:
        value=row_bytes(row);digest.update(len(value).to_bytes(8,'big'));digest.update(value);count+=1
    return count,digest.hexdigest()


def write_batch(cur, table, columns, rows):
    """Use homogeneous bind types for Connector/Python bulk execution.

    SQL NULL is explicit in the statement; other values are always bound.
    No source values are interpolated in SQL.
    """
    groups={}
    for row in rows:
        mask=tuple(value is not None for value in row)
        groups.setdefault(mask,[]).append(tuple(value for value in row if value is not None))
    fields=','.join(map(mysql_ident,columns))
    for mask,params in groups.items():
        sql=f'INSERT INTO {mysql_ident(table)} ({fields}) VALUES ({",".join("?" if present else "NULL" for present in mask)})'
        if any(mask):cur.executemany(sql,params)
        else:
            for _ in params:cur.execute(sql)


def copy_snapshot(directory, conn, *, batch_size=500):
    """Copy every source table and verify typed checksums before one commit.

    Requires an exclusive maintenance window and an empty target DB with no
    other writers. The large transaction intentionally permits atomic rollback.
    Caller must supply a connection with autocommit disabled.
    """
    if not 1<=batch_size<=5000:raise ValueError('invalid batch size')
    if conn.autocommit:raise ValueError('autocommit must be disabled')
    directory=Path(directory);source=directory/'source.sqlite'
    expected=json.loads((directory/'inventory.json').read_text(encoding='utf-8'))
    with source.open('rb') as f:
        if hashlib.file_digest(f,'sha256').hexdigest()!=expected['snapshot_sha256']:raise RuntimeError('snapshot checksum mismatch')
    with contextlib.closing(open_readonly(source)) as db, contextlib.closing(conn.cursor(buffered=True)) as cur:
        actual=inventory(db)
        if actual['tables']!=expected['tables'] or actual['schema']!=expected['schema']:raise RuntimeError('source logical inventory mismatch')
        tables=actual['tables'];order=dependency_order(tables)
        source_tables(db); reviewed=shape()
        try:
            # Never disable FK checks or permit truncation/coercion. An explicit
            # zero ID must stay zero. Existing table definitions remain untouched.
            cur.execute("SET SESSION sql_mode='STRICT_ALL_TABLES,NO_AUTO_VALUE_ON_ZERO,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION'")
            cur.execute('SET SESSION foreign_key_checks=1')
            cur.execute("SELECT TABLE_NAME, ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE'")
            target=dict(cur.fetchall())
            if set(target)!=set(tables) or any(str(e).upper()!='INNODB' for e in target.values()):raise RuntimeError('target must contain exactly the source tables, all InnoDB')
            for table,meta in tables.items():
                cur.execute('SELECT COLUMN_NAME,IS_GENERATED FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=? ORDER BY ORDINAL_POSITION',(table,))
                target_cols=cur.fetchall()
                columns=[name for name,generated in target_cols if generated=='NEVER']
                generated=[name for name,state in target_cols if state=='ALWAYS']
                if columns!=[c['name'] for c in meta['columns']] or generated!=reviewed[table]['generated']:raise RuntimeError('target column mismatch: '+table)
                cur.execute('SELECT 1 FROM '+mysql_ident(table)+' LIMIT 1')
                if cur.fetchone() is not None:raise RuntimeError('target not empty: '+table)
            # The target schema must not contain triggers during the raw import;
            # install reviewed runtime triggers after verified migration.
            cur.execute('SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE()')
            if cur.fetchone()[0]:raise RuntimeError('target import schema contains triggers')
            for table in order:
                columns=[c['name'] for c in tables[table]['columns']]
                source_fields=','.join(map(ident,columns))
                rows=db.execute(f'SELECT {source_fields} FROM {ident(table)}')
                while batch:=rows.fetchmany(batch_size):write_batch(cur,table,columns,batch)
            # Re-read the complete target. Source sorts text keys by binary
            # codepoints; UTF-8 bytes preserve that order. Numeric keys remain
            # numeric. Strict typed digests catch lossy type conversions.
            for table in order:
                meta=tables[table];fields=','.join(mysql_ident(c['name']) for c in meta['columns'])
                types={c['name']:c['type'].upper() for c in meta['columns']}
                key_order=','.join(('BINARY ' if 'TEXT' in types[k] or 'BLOB' in types[k] else '')+mysql_ident(k) for k in meta['primary_key'])
                with contextlib.closing(conn.cursor(buffered=False)) as stream:
                    stream.execute(f'SELECT {fields} FROM {mysql_ident(table)} ORDER BY {key_order}')
                    count,digest=digest_rows(stream)
                if (count,digest)!=(meta['rows'],meta['sha256']):raise RuntimeError('target logical checksum mismatch: '+table)
            conn.commit()
            return {'tables':len(tables),'rows':sum(t['rows'] for t in tables.values())}
        except BaseException:
            conn.rollback();raise


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('snapshot',type=Path);p.add_argument('--socket',default='/run/mysqld/mysqld.sock');p.add_argument('--user',required=True);p.add_argument('--database',required=True)
    p.add_argument('--confirm-empty-offline-target',action='store_true')
    args=p.parse_args()
    if not args.confirm_empty_offline_target:p.error('requires a separately reviewed empty offline InnoDB target')
    import mariadb
    with contextlib.closing(mariadb.connect(unix_socket=args.socket,user=args.user,password=getpass.getpass('MariaDB password: '),database=args.database,autocommit=False)) as conn:
        print(json.dumps(copy_snapshot(args.snapshot,conn)))
