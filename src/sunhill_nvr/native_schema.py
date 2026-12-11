"""Create and verify the native empty InnoDB schema. No data import."""
from __future__ import annotations
import contextlib
import re
from pathlib import Path
from .mariadb_runtime import LOCK_DOMAINS, STRICT_MODE

SCHEMA_REVISION=1


def statements():
    body=Path(__file__).with_name('schema.sql').read_text(encoding='utf-8')
    items=[]
    for statement in '\n'.join(line for line in body.splitlines() if not line.startswith('--')).split(';'):
        statement=statement.strip()
        if not statement:continue
        match=re.match(r'CREATE TABLE `([a-z_]+)` \(',statement)
        if not match or not re.search(r'\bENGINE=InnoDB\b',statement):raise RuntimeError('invalid native schema DDL')
        items.append((match[1],statement))
    names=[n for n,_ in items]
    if len(names)!=48 or len(set(names))!=48:raise RuntimeError('invalid native schema inventory')
    return items


def create_empty(conn, expected_database):
    if not re.fullmatch(r'sunhill_(?:nvr|test_[A-Za-z0-9_]+)',expected_database):raise ValueError('invalid native schema target')
    ddl=statements()
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT DATABASE(),@@innodb_page_size,VERSION()')
        name,page,version=cur.fetchone()
        if name!=expected_database or page<16384 or 'MariaDB' not in version:raise RuntimeError('unexpected MariaDB schema target')
        cur.execute('SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()')
        if cur.fetchone()[0]:raise RuntimeError('native schema target must be empty')
        cur.execute('SET SESSION sql_mode=?',(STRICT_MODE,))
        cur.execute('SET SESSION foreign_key_checks=1')
        for _,sql in ddl:cur.execute(sql)
        cur.execute('INSERT INTO archive_scan_state(id,generation) VALUES(1,0)')
        cur.execute('INSERT INTO archive_recording_sequence(id,highwater) VALUES(1,0)')
        cur.execute('INSERT INTO schema_revision(id,revision) VALUES(1,?)',(SCHEMA_REVISION,))
        cur.executemany('INSERT INTO sunhill_runtime_locks(name) VALUES(?)',[(name,) for name in LOCK_DOMAINS])
    conn.commit()
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT TABLE_NAME,ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()')
        if set(cur.fetchall())!={(name,'InnoDB') for name,_ in ddl}:raise RuntimeError('native schema verification failed')
    return len(ddl)
