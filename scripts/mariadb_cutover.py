#!/usr/bin/env python3
"""Offline, explicitly confirmed MariaDB cutover candidate.

This never starts NVR services or overwrites the SQLite source. Existing
installations must be in persistent rescue mode with all managed units stopped.
A fresh installation can use the internal fresh path before units are installed.
After publishing the new config, rollback to SQLite is intentionally forbidden:
MariaDB may already contain data not present in the old source.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from mariadb_migration_source import prepare, open_readonly, inventory
from mariadb_migration_copy import copy_snapshot
from mariadb_schema import provision, provision_runtime_locks
from mariadb_prepare_lab import verify_runtime
from sunhill_nvr import config, database, upgrade_admin, recovery_units, units
from sunhill_nvr.upgrade_transaction import _sync_dir, _lock, _current_version, _link_version
from sunhill_nvr.recovery_migration import _exchange, _trusted_tree
from sunhill_nvr.release import stage_unsigned_tar, VERSION

DB_NAME = 'sunhill_nvr'
APP_USER = 'sunhill_nvr'
SOCKET = '/run/mysqld/mysqld.sock'
JOURNAL = 'mariadb-cutover'


def atomic_write(path, data, *, mode=0o600, gid=None):
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as out:
            if gid is not None: os.fchown(out.fileno(), 0, gid)
            os.fchmod(out.fileno(), mode)
            out.write(data); out.flush(); os.fsync(out.fileno())
        os.replace(temp, path); _sync_dir(path.parent)
    finally: temp.unlink(missing_ok=True)


def private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RuntimeError('untrusted cutover directory')


def read_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise RuntimeError('untrusted cutover file')
        return f.read()


def write_state(folder, phase, **fields):
    atomic_write(folder/'state.json', json.dumps({'phase': phase, **fields}, sort_keys=True).encode()+b'\n')


def root_connection(socket=SOCKET, name=None):
    import mariadb
    options={'database':name} if name is not None else {}
    return mariadb.connect(unix_socket=socket, user='root', autocommit=False, connect_timeout=3, **options)


def provision_account(conn, password):
    # Never use IF NOT EXISTS: an existing DB/user may belong to another app.
    # No password in process arguments or printed SQL.
    if len(password)!=64 or any(c not in '0123456789abcdef' for c in password):
        raise ValueError('invalid generated password')
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=?', (DB_NAME,))
        if cur.fetchone() is not None: raise RuntimeError('target database already exists')
        cur.execute('SELECT User FROM mysql.user WHERE User=? AND Host=?', (APP_USER, 'localhost'))
        if cur.fetchone() is not None: raise RuntimeError('target account already exists')
        cur.execute('CREATE DATABASE `sunhill_nvr` CHARACTER SET utf8mb4 COLLATE utf8mb4_bin')
        # The credential is generated from hex, not user input. Account DDL is
        # not supported by every connector in prepared statement mode.
        cur.execute("CREATE USER 'sunhill_nvr'@'localhost' IDENTIFIED BY '" + password + "'")
        cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON `sunhill_nvr`.* TO 'sunhill_nvr'@'localhost'")
    conn.commit()


def check_capacity(conn,source,state):
    # Conservative initial budget. Import/undo/redo/index growth is data
    # dependent, so this is a floor, not a guarantee of sufficient capacity.
    source=Path(source);info=source.lstat()
    if not stat.S_ISREG(info.st_mode):raise RuntimeError('invalid SQLite migration source')
    size=info.st_size
    wal=Path(str(source)+'-wal')
    if wal.exists():
        info=wal.lstat()
        if not stat.S_ISREG(info.st_mode):raise RuntimeError('invalid SQLite WAL')
        size+=info.st_size
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT @@datadir');datadir=Path(cur.fetchone()[0]).resolve(strict=True)
    required={}
    for path,budget in ((state,size+512*1024**2),(datadir,3*size+1024**3)):
        device=path.stat().st_dev
        prior=required.get(device,(path,0));required[device]=(path,prior[1]+budget)
    for path,budget in required.values():
        if shutil.disk_usage(path).free<budget:raise RuntimeError('insufficient free space for verified offline MariaDB import: '+str(path))


def import_source(source, folder, conn):
    snapshot = folder/'snapshot'
    manifest = prepare(source, snapshot)
    with contextlib.closing(open_readonly(snapshot/'source.sqlite')) as src:
        tables = provision(src, conn)
    copied = copy_snapshot(snapshot, conn)
    if (tables, copied['rows']) != (manifest['tables'], manifest['rows']):
        raise RuntimeError('import inventory mismatch')
    provision_runtime_locks(conn, production_candidate=True)
    highwater = verify_runtime(conn)
    return {**manifest, 'archive_recording_highwater': highwater}


def assert_unchanged(source, folder):
    # Check logical content, not SQLite file bytes, which may change on a WAL
    # checkpoint. Never publish a stale snapshot after unexpected source writes.
    expected = json.loads(read_private(folder/'snapshot'/'inventory.json'))
    with contextlib.closing(open_readonly(source)) as src:
        actual = inventory(src)
    if any(actual[k] != expected[k] for k in ('schema','tables')):
        raise RuntimeError('SQLite changed since snapshot; refuse stale cutover')


def check_runtime(cfg, *, connect=database.open_readonly):
    with contextlib.closing(connect(database.target(cfg))) as db:
        if getattr(db,'dialect',None) != 'mariadb': raise RuntimeError('not MariaDB runtime')
        if db.execute('SELECT COUNT(*) FROM schema_migrations').fetchone() != (19,):
            raise RuntimeError('schema history mismatch')
        if db.execute('SELECT id FROM archive_scan_state').fetchone() != (1,):
            raise RuntimeError('archive state missing')
        if db.execute('SELECT COUNT(*) FROM sunhill_runtime_locks').fetchone() != (4,):
            raise RuntimeError('runtime locks missing')


def verify_installed_code(root, source):
    # Existing installation must already contain the tested candidate runtime
    # and its compatible recovery manager. Never switch a 2.0.8 binary onto DB.
    for dest in (root/'current'/'app'/'sunhill_nvr', root/'recovery'/'app'/'sunhill_nvr'):
        for path in source.rglob('*'):
            if not path.is_file() or '__pycache__' in path.parts or path.suffix=='.pyc':continue
            relative = path.relative_to(source)
            target = dest/relative
            if target.is_symlink() or not target.is_file() or hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(path.read_bytes()).digest():
                raise RuntimeError('installed runtime/recovery does not match candidate: '+str(relative))


def migrate(config_path, folder, gid, *, socket=SOCKET, check_source=True, before_select=None, runtime_check=None):
    """One-way selection, only after a fully verified new DB and app read.

    If interrupted, the original config remains authoritative until the final
    atomic replace. No drop/delete on either DB, even on error. Recovery is an
    offline inspection, not an automatic switch back after successful activation.
    """
    cfg = config.load(config_path)
    if cfg.mariadb is not None: raise RuntimeError('already configured for MariaDB')
    if folder.exists() or folder.is_symlink(): raise RuntimeError('previous cutover journal exists; inspect it first')
    with contextlib.closing(root_connection(socket)) as conn:check_capacity(conn,cfg.database,folder.parent)
    folder.mkdir(mode=0o700); _sync_dir(folder.parent)
    private_directory(folder)
    original = config_path.read_bytes()
    atomic_write(folder/'sqlite-config.json', original)
    write_state(folder, 'preparing', source=str(cfg.database))
    secret_path = config_path.parent/'mariadb-password'
    if secret_path.exists() or secret_path.is_symlink(): raise RuntimeError('credential already exists')
    password = secrets.token_hex(32)
    # Root-owned, readable by service group only. Secret is not in the journal.
    atomic_write(secret_path, (password+'\n').encode(), mode=0o640, gid=gid)
    with contextlib.closing(root_connection(socket)) as conn: provision_account(conn, password)
    with contextlib.closing(root_connection(socket, DB_NAME)) as conn:
        report = import_source(cfg.database, folder, conn)
    raw = json.loads(original)
    raw['mariadb'] = {'unix_socket':socket,'database':DB_NAME,'user':APP_USER,'password_file':str(secret_path)}
    target = config.parse(raw)
    candidate = folder/'mariadb-config.json'
    atomic_write(candidate, json.dumps(raw, indent=2).encode()+b'\n')
    # Root reads using the application identity, not its administrative account.
    check_runtime(target)
    if runtime_check is not None:runtime_check(target)
    if check_source: assert_unchanged(cfg.database, folder)
    if config_path.read_bytes() != original: raise RuntimeError('instance config changed during cutover')
    write_state(folder,'verified',source=str(cfg.database),report=report)
    if before_select is not None:before_select(folder,target)
    if config_path.read_bytes()!=original:raise RuntimeError('instance config changed during deployment')
    # If process/power fails after replace but before the journal write, the
    # live config is the commit point. Do not retry or auto-restore it.
    atomic_write(config_path,candidate.read_bytes(),mode=0o640,gid=gid)
    write_state(folder,'selected',source=str(cfg.database),report=report)
    return report


def same_source(installed, source):
    wanted={p.relative_to(source) for p in source.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc'}
    actual={p.relative_to(installed) for p in installed.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc'}
    if actual!=wanted:raise RuntimeError('candidate source inventory differs')
    for relative in wanted:
        a,b=installed/relative,source/relative
        if a.is_symlink() or b.is_symlink() or hashlib.sha256(a.read_bytes()).digest()!=hashlib.sha256(b.read_bytes()).digest():
            raise RuntimeError('candidate source mismatch: '+str(relative))


def stage_deployment(adapter, folder, candidate, target):
    root=adapter.current.parent;versions=root/'releases';old=_current_version(versions,adapter.current)
    if candidate.name==old:raise RuntimeError('candidate is already current')
    old_recovery=root/'recovery';_trusted_tree(old_recovery)
    replacement=root/('recovery-mariadb-'+secrets.token_hex(16))
    replacement.mkdir(mode=0o755);os.chmod(replacement,0o755)
    shutil.copytree(candidate/'app',replacement/'app')
    _trusted_tree(replacement,sync=True);_sync_dir(root)
    old_units=folder/'old-units';new_units=folder/'new-units'
    old_units.mkdir(mode=0o700);new_units.mkdir(mode=0o700)
    names=adapter._managed_names();rendered=units.render(target)
    if set(names)!=set(rendered):raise RuntimeError('candidate changes managed unit set')
    for name in names:
        atomic_write(old_units/name,adapter._read_trusted(adapter.system_dir/name))
        atomic_write(new_units/name,rendered[name].encode())
    record={'old':old,'new':candidate.name,'recovery_backup':replacement.name,
            'old_inode':old_recovery.stat().st_ino,'new_inode':replacement.stat().st_ino,'units':names}
    # This journal is durable before the first change of code or systemd units.
    atomic_write(folder/'deployment.json',json.dumps(record,sort_keys=True).encode()+b'\n')
    apply_deployment(adapter,folder,select_new=True)


def apply_deployment(adapter,folder,*,select_new):
    private_directory(folder)
    record=json.loads(read_private(folder/'deployment.json'))
    import re
    if (set(record)!={'old','new','recovery_backup','old_inode','new_inode','units'}
        or any(not isinstance(record[k],str) or not VERSION.fullmatch(record[k]) for k in ('old','new'))
        or not re.fullmatch(r'recovery-mariadb-[a-f0-9]{32}',record['recovery_backup'])
        or record['units']!=adapter._managed_names()
        or any(type(record[k]) is not int or record[k]<=0 for k in ('old_inode','new_inode'))):
        raise RuntimeError('invalid MariaDB deployment journal')
    root=adapter.current.parent;versions=root/'releases';old_recovery=root/'recovery';replacement=root/record['recovery_backup']
    _trusted_tree(old_recovery);_trusted_tree(replacement)
    if {old_recovery.stat().st_ino,replacement.stat().st_ino}!={record['old_inode'],record['new_inode']}:
        raise RuntimeError('recovery trees changed during cutover')
    if _current_version(versions,adapter.current) not in (record['old'],record['new']):raise RuntimeError('current version changed during cutover')
    # Validate all units before changing any of them. Refuse external edits.
    desired={}
    for name in record['units']:
        previous=read_private(folder/'old-units'/name);following=read_private(folder/'new-units'/name)
        if adapter._read_trusted(adapter.system_dir/name) not in (previous,following):raise RuntimeError('managed unit changed during cutover')
        desired[name]=following if select_new else previous
    wanted=record['new_inode'] if select_new else record['old_inode']
    if old_recovery.stat().st_ino!=wanted:_exchange(old_recovery,replacement);_sync_dir(root)
    for name,data in desired.items():adapter._replace(adapter.system_dir/name,data)
    _link_version(versions,adapter.current,record['new' if select_new else 'old'])
    adapter._command(['/usr/bin/systemd-analyze','verify',*(str(adapter.system_dir/name) for name in record['units'])],timeout=120)
    adapter._command(['/usr/bin/systemctl','daemon-reload'])


def recover_deployment(adapter,folder):
    # The live config is the commit point, independent of the last phase
    # written to the journal. Never select SQLite after MariaDB was selected.
    original=read_private(folder/'sqlite-config.json')
    current=adapter.config_file.read_bytes()
    if current==original:select_new=False
    elif (folder/'mariadb-config.json').exists() and current==read_private(folder/'mariadb-config.json'):select_new=True
    else:raise RuntimeError('instance config no longer matches either cutover side')
    if (folder/'deployment.json').exists():apply_deployment(adapter,folder,select_new=select_new)
    if select_new:check_runtime(config.load(adapter.config_file))
    previous=json.loads(read_private(folder/'state.json')) if (folder/'state.json').exists() else {}
    fields={'source':str(config.load(adapter.config_file).database)}
    if 'report' in previous:fields['report']=previous['report']
    write_state(folder,'selected' if select_new else 'aborted',**fields)
    return select_new


def check_service_user(target, candidate_app):
    # Validate permission to read the actual credential as the NVR service
    # account, plus a real read-only connection using that identity.
    payload=json.dumps({'unix_socket':target.mariadb.unix_socket,'database':target.mariadb.database,
                        'user':target.mariadb.user,'password_file':target.mariadb.password_file})
    code=("import contextlib,json,sys; from sunhill_nvr.config import parse_mariadb; "
          "from sunhill_nvr.database import open_readonly; "
          "db=open_readonly(parse_mariadb(json.loads(sys.argv[1]))); "
          "assert db.execute('SELECT COUNT(*) FROM schema_migrations').fetchone()==(19,); db.close()")
    subprocess.run(['/usr/sbin/runuser','-u','sunhill','--','/usr/bin/env','-i','PATH=/usr/bin:/bin',
                    'PYTHONPATH='+str(candidate_app),'/usr/bin/python3','-c',code,payload],check=True,timeout=30)

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--confirm-unverified-offline-candidate',action='store_true',required=True)
    p.add_argument('--fresh',action='store_true',help=argparse.SUPPRESS)
    p.add_argument('--release',type=Path,help='root-owned candidate distribution tar.gz')
    p.add_argument('--recover',action='store_true',help='repair an interrupted offline cutover; config determines authoritative side')
    args=p.parse_args(argv)
    if os.geteuid()!=0: p.error('root required')
    if args.fresh and (args.release or args.recover):p.error('invalid fresh options')
    if args.recover and args.release:p.error('recovery does not take a release')
    if args.fresh:
        # Only the fresh installer, before publishing any NVR systemd unit.
        import grp
        if list(Path('/etc/systemd/system').glob('sunhill-*.service')): raise RuntimeError('not a fresh installation')
        cfg_path=upgrade_admin.CONFIG
        report=migrate(cfg_path,upgrade_admin.STATE/JOURNAL,grp.getgrnam('sunhill').gr_gid,
                       runtime_check=lambda target:check_service_user(target,upgrade_admin.CURRENT/'app'))
    else:
        adapter=upgrade_admin.context()
        manager=os.open(adapter.state/'manager.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        lock=None
        try:
            fcntl.flock(manager,fcntl.LOCK_EX|fcntl.LOCK_NB)
            lock=_lock(adapter.state)
            recovery_units._offline(adapter);recovery_units._clean_state(adapter)
            folder=adapter.state/JOURNAL
            if args.recover:
                selected=recover_deployment(adapter,folder)
                print('Recovered '+('MariaDB' if selected else 'SQLite')+' side; rescue mode unchanged')
                return 0
            source=Path(__file__).resolve().parents[1]/'src'/'sunhill_nvr'
            if args.release:
                upgrade_admin.trusted_file(args.release)
                candidate=stage_unsigned_tar(args.release,upgrade_admin.VERSIONS,reuse_existing=True)
                same_source(candidate/'app'/'sunhill_nvr',source)
                if candidate.name!='2.1.0':raise RuntimeError('expected 2.1.0 candidate')
                before=lambda folder,target:stage_deployment(adapter,folder,candidate,target)
                app=candidate/'app'
            else:
                verify_installed_code(upgrade_admin.ROOT,source)
                before=None;app=upgrade_admin.CURRENT/'app'
            try:
                report=migrate(adapter.config_file,folder,adapter.gid,before_select=before,
                               runtime_check=lambda target:check_service_user(target,app))
            except BaseException:
                if (folder/'deployment.json').exists():recover_deployment(adapter,folder)
                raise
        finally:
            if lock is not None:os.close(lock)
            os.close(manager)
    print(json.dumps(report,sort_keys=True))
    print('MariaDB selected. Keep rescue mode until manual checks; SQLite source retained.',file=sys.stderr)
    return 0

if __name__=='__main__':raise SystemExit(main())
