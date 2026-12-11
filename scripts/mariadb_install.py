#!/usr/bin/env python3
"""Provision a fresh dedicated database/account on the local MariaDB socket.
No existing database or account is reused, imported or removed on error.
"""
from __future__ import annotations
import contextlib
import grp
import os
import secrets
import stat
from pathlib import Path
from sunhill_nvr.config import load
from sunhill_nvr.native_schema import create_empty

CONFIG=Path('/opt/sunhill-nvr/config/config.json')


def provision(cfg, *, connect, gid):
    target=cfg.mariadb
    if target is None or (target.database,target.user)!=('sunhill_nvr','sunhill_nvr'):
        raise ValueError('fresh dedicated MariaDB identity required')
    credential=Path(target.password_file)
    if credential.parent!=CONFIG.parent or credential.name!='mariadb.password':raise ValueError('invalid credential location')
    info=credential.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022:raise ValueError('untrusted credential directory')
    if credential.exists() or credential.is_symlink():raise RuntimeError('credential already exists')
    if cfg.database.exists() or cfg.database.is_symlink():raise RuntimeError('unexpected state namespace collision')
    password=secrets.token_hex(32)
    with contextlib.closing(connect(unix_socket=target.unix_socket,user='root',autocommit=False,connect_timeout=3)) as root:
        with contextlib.closing(root.cursor()) as cur:
            cur.execute('SELECT VERSION()')
            if 'MariaDB' not in cur.fetchone()[0]:raise RuntimeError('requires MariaDB')
            cur.execute('SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=?',(target.database,))
            if cur.fetchone() is not None:raise RuntimeError('target database already exists')
            cur.execute('SELECT User FROM mysql.user WHERE User=?',(target.user,))
            if cur.fetchone() is not None:raise RuntimeError('target account already exists')
            cur.execute('CREATE DATABASE `sunhill_nvr` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin')
            cur.execute("CREATE USER 'sunhill_nvr'@'localhost' IDENTIFIED BY '"+password+"'")
            cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON `sunhill_nvr`.* TO 'sunhill_nvr'@'localhost'")
        root.commit()
    with contextlib.closing(connect(unix_socket=target.unix_socket,user='root',database=target.database,autocommit=False,connect_timeout=3)) as conn:
        count=create_empty(conn,target.database)
    fd=os.open(credential,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o640)
    with os.fdopen(fd,'wb') as out:
        os.fchown(out.fileno(),0,gid);os.fchmod(out.fileno(),0o640)
        out.write(password.encode('ascii')+b'\n');out.flush();os.fsync(out.fileno())
    fd=os.open(credential.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)
    return count


def main():
    if os.geteuid()!=0:raise RuntimeError('root required')
    if list(Path('/etc/systemd/system').glob('sunhill-*.service')):raise RuntimeError('not a fresh installation')
    import mariadb
    count=provision(load(CONFIG),connect=mariadb.connect,gid=grp.getgrnam('sunhill').gr_gid)
    print(f'Created {count} native InnoDB tables')

if __name__=='__main__':main()
