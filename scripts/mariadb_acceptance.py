#!/usr/bin/env python3
"""Run actual MariaDB integration tests on a disposable, isolated VM.

Does not install packages, use production data, or select a backend.
Only explicit --two-hour-server-outage stops MariaDB on a GitHub-hosted VM. Creates five randomly named empty schemas and one restricted account.
Deletes only these resources on success, leaves them for diagnosis on failure.
"""
from __future__ import annotations
import argparse
import contextlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
MANDATORY=('test_provision_and_verified_copy','test_migration_archive_queue_backup_concurrency',
           'test_full_preparation_preserves_archive_highwater','test_real_connector_outage_and_innodb_replay',
           'test_real_scale_smoke_migration_and_retention')


def require_isolated():
    if os.geteuid()!=0:raise RuntimeError('run as root on an isolated laboratory VM')
    for binary in ('ffmpeg','ffprobe','systemctl'):
        if shutil.which(binary) is None:raise RuntimeError('missing '+binary)
    result=subprocess.run(['systemctl','list-units','--all','--type=service','--state=active,activating,reloading,deactivating','--no-legend','--plain','sunhill-*'],capture_output=True,text=True,check=True)
    if result.stdout.strip():raise RuntimeError('active Sunhill service detected; use an isolated VM without running NVR')


def run(socket,*,two_hour_server_outage=False):
    require_isolated()
    if two_hour_server_outage and (os.environ.get('GITHUB_ACTIONS')!='true' or os.environ.get('RUNNER_ENVIRONMENT')!='github-hosted'):
        raise RuntimeError('actual server shutdown requires disposable GitHub-hosted VM')
    os.environ['SUNHILL_TEST_MARIADB_SERVER_OUTAGE_SECONDS']='7200' if two_hour_server_outage else '0'
    import mariadb
    suffix=secrets.token_hex(6);base='sunhill_test_'+suffix
    names={key:base+'_'+key.lower() for key in ('SCHEMA','RUNTIME','LAB','OUTAGE','SCALE')}
    user='sunhill_lab_'+suffix;password=secrets.token_hex(32)
    def root():return mariadb.connect(unix_socket=socket,user='root',autocommit=True,connect_timeout=3)
    # Randomly chosen names, no IF NOT EXISTS and no cleanup of pre-existing objects.
    created=[];user_created=False
    with contextlib.closing(root()) as conn,contextlib.closing(conn.cursor()) as cur:
        cur.execute('SELECT VERSION()');version=cur.fetchone()[0]
        if 'MariaDB' not in version:raise RuntimeError('requires actual MariaDB')
        for name in names.values():
            cur.execute('CREATE DATABASE `'+name+'`');created.append(name)
        cur.execute("CREATE USER '"+user+"'@'localhost' IDENTIFIED BY '"+password+"'");user_created=True
        for key in ('LAB','OUTAGE','SCALE'):
            cur.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON `'+names[key]+"`.* TO '"+user+"'@'localhost'")
    print('MariaDB',version,'isolated schemas:',', '.join(created),flush=True)
    env={'SUNHILL_TEST_MARIADB_SOCKET':socket,'SUNHILL_TEST_MARIADB_USER':'root','SUNHILL_TEST_MARIADB_PASSWORD':'',
         'SUNHILL_TEST_MARIADB_DATABASE':names['SCHEMA']}
    for key in ('RUNTIME','LAB','OUTAGE','SCALE'):env['SUNHILL_TEST_MARIADB_'+key+'_DATABASE']=names[key]
    for key in ('LAB','OUTAGE','SCALE'):
        env['SUNHILL_TEST_MARIADB_'+key+'_APP_USER']=user
        env['SUNHILL_TEST_MARIADB_'+key+'_APP_PASSWORD']=password
    os.environ.update(env);sys.path.insert(0,str(ROOT/'src'))
    suite=unittest.defaultTestLoader.discover(str(ROOT/'tests'),pattern='test_mariadb*.py')
    def test_ids(s):
        for item in s:
            if isinstance(item,unittest.TestSuite):yield from test_ids(item)
            else:yield item.id().rsplit('.',1)[-1]
    ids=set(test_ids(suite))
    if not set(MANDATORY)<=ids:raise RuntimeError('mandatory real tests missing; disposable schemas retained')
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or result.skipped:
        print('FAILED or skipped tests: disposable schemas retained for diagnosis',file=sys.stderr)
        return 1
    with contextlib.closing(root()) as conn,contextlib.closing(conn.cursor()) as cur:
        if user_created:cur.execute("DROP USER '"+user+"'@'localhost'")
        for name in created:cur.execute('DROP DATABASE `'+name+'`')
    print('PASS: all laboratory tests executed, none skipped. Not production acceptance.',flush=True)
    return 0


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--confirm-isolated-vm',action='store_true',required=True);p.add_argument('--socket',default='/run/mysqld/mysqld.sock');p.add_argument('--two-hour-server-outage',action='store_true');args=p.parse_args()
    if not Path(args.socket).is_absolute():p.error('socket must be absolute')
    raise SystemExit(run(args.socket,two_hour_server_outage=args.two_hour_server_outage))
