"""Private logical InnoDB snapshots, for an offline, same-schema restore.

No SQL from the snapshot is executed. All identifiers are taken from the
current server schema and values are bound. The legacy upgrade journal's
.sqlite suffix is an opaque filename, not a format discriminator. No legacy
SQLite data is read or written on this path.
"""
from __future__ import annotations
import base64
import contextlib
import gzip
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from . import database, mariadb_runtime

FORMAT='sunhill-innodb-logical-v1'
MAX_LINE=64*1024*1024
BATCH=500


def ident(name):
    if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}',name):raise ValueError('invalid snapshot identifier')
    return '`'+name+'`'


def encode(value):
    if value is None:return ['n',None]
    if type(value) is int:return ['i',str(value)]
    if type(value) is float:return ['f',value.hex()]
    if type(value) is str:return ['s',value]
    if type(value) is bytes:return ['b',base64.b64encode(value).decode('ascii')]
    raise ValueError('unsupported snapshot data type')


def decode(item):
    if not isinstance(item,list) or len(item)!=2:raise ValueError('invalid snapshot value')
    kind,value=item
    if kind=='n' and value is None:return None
    if not isinstance(value,str):raise ValueError('invalid snapshot value')
    if kind=='i':result=int(value)
    elif kind=='f':result=float.fromhex(value)
    elif kind=='s':result=value
    elif kind=='b':result=base64.b64decode(value,validate=True)
    else:raise ValueError('invalid snapshot type')
    if encode(result)!=item:raise ValueError('noncanonical snapshot value')
    return result


def packed(value):return json.dumps(value,ensure_ascii=True,separators=(',',':'),sort_keys=True,allow_nan=False).encode('ascii')+b'\n'


def put(stream,value):
    row=packed(value)
    if len(row)>MAX_LINE:raise ValueError('snapshot row too large')
    stream.write(row);return row


def get(stream):
    line=stream.readline(MAX_LINE+1)
    if not line or len(line)>MAX_LINE or not line.endswith(b'\n'):raise ValueError('invalid or truncated snapshot')
    value=json.loads(line)
    if packed(value)!=line:raise ValueError('noncanonical snapshot record')
    return value,line


def ordered(schema):
    pending=set(schema);result=[]
    while pending:
        ready=sorted(n for n in pending if not(set(schema[n]['parents'])&pending))
        if not ready:raise ValueError('cyclic snapshot schema')
        result.extend(ready);pending.difference_update(ready)
    return result


def schema_for(conn):
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute("SELECT TABLE_NAME,ENGINE,TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() ORDER BY TABLE_NAME")
        rows=cur.fetchall()
        if not rows or any(str(e).upper()!='INNODB' or t!='BASE TABLE' for _,e,t in rows):raise ValueError('snapshot requires only InnoDB base tables')
        schema={n:{'columns':[],'keys':[],'parents':[],'foreign':[]} for n,_,_ in rows}
        for name in schema:ident(name)
        cur.execute("SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,IS_GENERATED,EXTRA,COLLATION_NAME,GENERATION_EXPRESSION,COLUMN_DEFAULT FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() ORDER BY TABLE_NAME,ORDINAL_POSITION")
        for name,*col in cur.fetchall():
            ident(col[0]);schema[name]['columns'].append(col)
        cur.execute("SELECT TABLE_NAME,COLUMN_NAME,ORDINAL_POSITION FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA=DATABASE() AND CONSTRAINT_NAME='PRIMARY' ORDER BY TABLE_NAME,ORDINAL_POSITION")
        for name,col,_ in cur.fetchall():schema[name]['keys'].append(col)
        cur.execute("SELECT TABLE_NAME,CONSTRAINT_NAME,COLUMN_NAME,REFERENCED_TABLE_NAME,REFERENCED_COLUMN_NAME,REFERENCED_TABLE_SCHEMA=DATABASE() FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA=DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL ORDER BY TABLE_NAME,CONSTRAINT_NAME,ORDINAL_POSITION")
        for name,key,col,parent,pcol,local in cur.fetchall():
            if not local or parent not in schema:raise ValueError('cross-schema foreign key')
            schema[name]['foreign'].append([key,col,parent,pcol]);schema[name]['parents'].append(parent)
        cur.execute('SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE()')
        if cur.fetchone()[0]:raise ValueError('snapshot restore does not support triggers')
    for name,value in schema.items():
        if not value['keys'] or not value['columns']:raise ValueError('missing primary key: '+name)
        value['parents']=sorted(set(value['parents']))
        if any(c[3] not in ('NEVER','ALWAYS') for c in value['columns']):raise ValueError('unknown generated column type')
    ordered(schema)
    return schema


def fields(meta):return [c[0] for c in meta['columns'] if c[3]=='NEVER']


def rows_for(conn,name,meta):
    # Streaming cursor; no full-table buffering in Python. Ordering is defined
    # by the actual primary key and its collation, on the same target schema.
    with contextlib.closing(conn.cursor(buffered=False)) as cur:
        cur.execute('SELECT '+','.join(map(ident,fields(meta)))+' FROM '+ident(name)+' ORDER BY '+','.join(map(ident,meta['keys'])))
        yield from cur


def open_native(cfg):
    try:
        import mariadb
        connect=mariadb.connect
    except (ImportError,AttributeError) as exc:raise RuntimeError("MariaDB Connector/Python unavailable") from exc
    target=database.target(cfg)
    if not database.is_mariadb_target(target):raise ValueError('MariaDB configuration required')
    conn=connect(unix_socket=target.unix_socket,user=target.user,password=database._password(target.password_file),database=target.database,autocommit=False,connect_timeout=3)
    try:
        with contextlib.closing(conn.cursor()) as cur:
            cur.execute('SELECT VERSION(),DATABASE()')
            version,name=cur.fetchone()
            if 'MariaDB' not in version or name!=target.database:raise ValueError('unexpected database')
            cur.execute('SET SESSION sql_mode=?',(mariadb_runtime.STRICT_MODE,))
            cur.execute('SET SESSION foreign_key_checks=1')
            cur.execute('SET SESSION innodb_lock_wait_timeout=5')
        conn.commit();return conn
    except BaseException:conn.close();raise


def begin_snapshot(conn):
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')


def backup_to(conn,stream):
    begin_snapshot(conn)
    try:
        schema=schema_for(conn);put(stream,{'format':FORMAT,'schema':schema})
        for name in ordered(schema):
            put(stream,{'table':name});digest=hashlib.sha256();count=0
            for row in rows_for(conn,name,schema[name]):
                digest.update(put(stream,[encode(v) for v in row]));count+=1
            put(stream,{'rows':count,'sha256':digest.hexdigest()})
        put(stream,{'complete':True});conn.commit()
    except BaseException:conn.rollback();raise


def insert_batch(cur,name,cols,rows):
    # Connector/C array binding requires homogeneous NULL masks.
    grouped={}
    for row in rows:
        mask=tuple(v is not None for v in row)
        grouped.setdefault(mask,[]).append(tuple(v for v in row if v is not None))
    for mask,params in grouped.items():
        statement='INSERT INTO '+ident(name)+' ('+','.join(map(ident,cols))+') VALUES ('+','.join('?' if v else 'NULL' for v in mask)+')'
        if any(mask):cur.executemany(statement,params)
        else:
            for _ in params:cur.execute(statement)


def restore_from(conn,stream,*,invalidate_sessions=False):
    header,_=get(stream)
    try:
        schema=schema_for(conn)
        if header!={'format':FORMAT,'schema':schema}:raise ValueError('snapshot schema mismatch; no restore performed')
        order=ordered(schema);expected={}
        with contextlib.closing(conn.cursor()) as cur:
            for name in reversed(order):cur.execute('DELETE FROM '+ident(name))
            for name in order:
                if get(stream)[0]!={'table':name}:raise ValueError('snapshot table order mismatch')
                cols=fields(schema[name]);digest=hashlib.sha256();count=0;batch=[]
                while True:
                    record,raw=get(stream)
                    if isinstance(record,dict):break
                    if not isinstance(record,list) or len(record)!=len(cols):raise ValueError('invalid snapshot row')
                    row=tuple(decode(v) for v in record);digest.update(raw);count+=1;batch.append(row)
                    if len(batch)>=BATCH:insert_batch(cur,name,cols,batch);batch=[]
                if batch:insert_batch(cur,name,cols,batch)
                expected[name]={'rows':count,'sha256':digest.hexdigest()}
                if record!=expected[name]:raise ValueError('snapshot table checksum mismatch: '+name)
            if get(stream)[0]!={'complete':True} or stream.read(1):raise ValueError('incomplete snapshot')
            # Re-read restored values before commit, catching coercion and loss.
            for name in order:
                digest=hashlib.sha256();count=0
                for row in rows_for(conn,name,schema[name]):digest.update(packed([encode(v) for v in row]));count+=1
                if {'rows':count,'sha256':digest.hexdigest()}!=expected[name]:raise ValueError('restored data checksum mismatch: '+name)
            if invalidate_sessions:cur.execute('DELETE FROM sessions')
        conn.commit()
    except BaseException:conn.rollback();raise


def backup(cfg,destination):
    destination=Path(destination)
    if destination.exists() or destination.is_symlink():raise FileExistsError(destination)
    fd,name=tempfile.mkstemp(prefix='.innodb-snapshot-',dir=destination.parent);tmp=Path(name)
    try:
        with os.fdopen(fd,'wb') as out,contextlib.closing(open_native(cfg)) as conn:
            with gzip.GzipFile(fileobj=out,mode='wb',mtime=0,compresslevel=3) as stream:backup_to(conn,stream)
            out.flush();os.fsync(out.fileno())
        os.link(tmp,destination)
        directory=os.open(destination.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(directory)
        finally:os.close(directory)
    finally:tmp.unlink(missing_ok=True)


def restore(cfg,source,*,invalidate_sessions=False):
    fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as raw:
        info=os.fstat(raw.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode&0o077:raise ValueError('snapshot must be a private regular file')
        with gzip.GzipFile(fileobj=raw,mode='rb') as stream,contextlib.closing(open_native(cfg)) as conn:
            restore_from(conn,stream,invalidate_sessions=invalidate_sessions)
