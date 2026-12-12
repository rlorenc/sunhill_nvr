"""Opt-in bounded history maintenance, separate from recording retention.

Never remove backup identities, successful exports, files, pending messages,
manual protection or AI data. Audit and job retention are disabled by default.
"""
import argparse
import contextlib
import json
import time
from pathlib import Path
from . import sql_dialect as sql

POLICIES={
    'audit':('audit_log','created_at','authorization',''),
    'rotation':('rotation_history','created','authorization',''),
    'failed-export':('export_jobs','updated','export'," AND status='failed' AND result_name IS NULL AND worker IS NULL AND lease_until IS NULL"),
}
PAGE=128
PREFIX='history_retention_3_0_11:'


def value(db,key,default):
    row=db.execute('SELECT value FROM system_settings WHERE `key`=?',(key,)).fetchone()
    return row[0] if row else default


def days(db,name):
    if name not in POLICIES:raise ValueError('unknown history policy')
    n=int(value(db,PREFIX+name,0))
    if not 0<=n<=36500:raise ValueError('invalid history retention days')
    return n


def set_days(db,name,n):
    if name not in POLICIES or type(n) is not int or not 0<=n<=36500:raise ValueError('invalid history retention policy')
    with db:
        sql.begin_write(db,POLICIES[name][2])
        sql.settings_set(db,PREFIX+name,str(n))
        sql.settings_set(db,PREFIX+name+':cursor','0')
        sql.settings_set(db,PREFIX+name+':next','0')


def prune_one(db,name,*,now,should_stop=lambda:False):
    from . import workers
    if not days(db,name) or should_stop() or not workers.writes_permitted():return 0
    table,stamp,domain,condition=POLICIES[name]
    due=int(value(db,PREFIX+name+':next',0))
    if now<due<=now+3600:return 0
    with db:
        sql.begin_write(db,domain)
        n=days(db,name)
        if not n or should_stop() or not workers.writes_permitted():return 0
        due=int(value(db,PREFIX+name+':next',0))
        if now<due<=now+3600:return 0
        cursor=max(0,int(value(db,PREFIX+name+':cursor',0)))
        # Bounded primary-key pages, including ineligible rows. Recheck all
        # predicates at deletion; no global age sort or full-table DELETE.
        rows=db.execute(f'SELECT id FROM {table} WHERE id>? ORDER BY id LIMIT ?',(cursor,PAGE)).fetchall()
        count=0
        if rows:
            end=rows[-1][0]
            count=db.execute(f'DELETE FROM {table} WHERE id>? AND id<=? AND {stamp}<?'+condition,(cursor,end,now-n*86400)).rowcount
        if not workers.writes_permitted() or should_stop():raise RuntimeError('history maintenance interrupted')
        sql.settings_set(db,PREFIX+name+':cursor',str(rows[-1][0] if len(rows)==PAGE else 0))
        sql.settings_set(db,PREFIX+name+':next',str(0 if len(rows)==PAGE else now+3600))
        return count


def prune(db,*,now=None,should_stop=lambda:False):
    now=int(time.time()) if now is None else int(now)
    return {name:prune_one(db,name,now=now,should_stop=should_stop) for name in POLICIES}


def main(argv=None):
    from . import config,database,workers
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config',type=Path,default=Path('/opt/sunhill-nvr/config/config.json'))
    p.add_argument('--set',nargs=2,metavar=('POLICY','DAYS'),help='audit, rotation, failed-export; 0 disables')
    p.add_argument('--confirm',action='store_true',help='explicitly authorize permanent history deletion')
    args=p.parse_args(argv);cfg=config.load(args.config)
    if args.set and not args.confirm:p.error('--set requires --confirm')
    if args.set and not workers.writes_permitted():p.error('maintenance active')
    opener=database.open_db if args.set else database.open_readonly
    with contextlib.closing(opener(database.target(cfg))) as db:
        if args.set:set_days(db,args.set[0],int(args.set[1]))
        print(json.dumps({name:days(db,name) for name in POLICIES},indent=2))


if __name__=='__main__':main()
