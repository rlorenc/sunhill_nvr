#!/usr/bin/env python3
"""Console-only, offline MariaDB CHECK/ANALYZE. No repair or table rebuild."""
from __future__ import annotations
import argparse
import contextlib
import fcntl
import json
import os
from sunhill_nvr import config,mariadb_snapshot,recovery_units,upgrade_admin
from sunhill_nvr.upgrade_transaction import _lock


def run_checks(conn,operation):
    if operation not in ('check','analyze'):raise ValueError('invalid maintenance operation')
    schema=mariadb_snapshot.schema_for(conn);conn.commit();results=[]
    with contextlib.closing(conn.cursor()) as cur:
        for name in sorted(schema):
            identifier=mariadb_snapshot.ident(name)
            cur.execute(('CHECK TABLE '+identifier+' QUICK') if operation=='check' else ('ANALYZE LOCAL TABLE '+identifier))
            rows=cur.fetchall()
            ok=bool(rows) and rows[-1][2:] == ('status','OK') and not any(r[2] in ('error','warning') for r in rows)
            results.append({'table':name,'ok':ok})
    return results


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation',choices=('check','analyze'));parser.add_argument('--confirm-offline',action='store_true',required=True)
    args=parser.parse_args(argv);adapter=upgrade_admin.context()
    fd=os.open(adapter.state/'manager.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600);lock=None
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);lock=_lock(adapter.state)
        recovery_units._offline(adapter);recovery_units._clean_state(adapter);recovery_units.require_ready(adapter)
        with contextlib.closing(mariadb_snapshot.open_native(config.load(adapter.config_file))) as conn:
            results=run_checks(conn,args.operation)
        print(json.dumps(results));return 0 if all(r['ok'] for r in results) else 1
    finally:
        if lock is not None:os.close(lock)
        os.close(fd)

if __name__=='__main__':raise SystemExit(main())
