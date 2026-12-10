#!/usr/bin/env python3
"""Synthetic scale/migration benchmark, ONLY on an isolated laboratory VM.

No production files or schema are used. Synthetic metadata/recording index only,
not physical video. Keep the source, verified snapshot and JSON report on disk.
Retain the randomly named MariaDB schema/account on failure for diagnostics.
"""
from __future__ import annotations
import argparse
import contextlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import time
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from sunhill_nvr import archive, database, jobs, metadata_retention, object_analytics, security, sql_dialect, workers
from sunhill_nvr.config import MariaDBTarget
from mariadb_acceptance import require_isolated
from mariadb_prepare_lab import prepare_lab

GIB=1024**3
MIB=1024**2
BASE=1577836800  # 2020-01-01 UTC, deterministic historical timestamps
CAMERAS=11
GAP=600
SEGMENT=300
BATCH=2048


def iso(stamp):return datetime.fromtimestamp(stamp,timezone.utc).isoformat()

def objects(tick,camera):
    # Valid, camera-native observation shape; varying IDs and geometry prevent
    # repeated identical JSON from representing an unrealistically tiny workload.
    return [{'id':f'{camera}-{tick}-{i}','kind':('person','vehicle','animal')[i%3],
             'box':[round((tick%50+i)/100,3),round(i/100,3),.12,.15]}
            for i in range(12)]


def create_source(path, target_bytes, *, batch=BATCH, progress=None):
    """Generate a representative schema-19 SQLite fixture to >=target_bytes.

    This is a lower-bound target, not a byte-for-byte production replica.
    The recording index has a deliberate initial gap; no MP4 files are created.
    """
    if target_bytes<1 or batch<1:raise ValueError('invalid fixture size')
    path=Path(path)
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600);os.close(fd)
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        security.initialize(db);database.migrate(db);archive.initialize(db);jobs.initialize(db)
        security.create_user(db,'scale_admin','lab-only-'+secrets.token_hex(16),'admin')
        with db:
            for cam in range(1,CAMERAS+1):
                db.execute('INSERT INTO cameras VALUES(?,?,?,1)',(cam,f'cam-{cam}',f'Camera {cam}'))
                db.execute('INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(?,?,?)', (cam,f'rtsp://192.0.2.{cam}/main','rtsp'))
            db.execute("INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source) VALUES(1,?,?,'person','home_assistant')",(BASE,BASE))
        def size():return db.execute('PRAGMA page_count').fetchone()[0]*db.execute('PRAGMA page_size').fetchone()[0]
        count=0;next_report=0
        # At least GAP + 1 samples per camera so even a tiny test exercises
        # both deleted and preserved history.
        while size()<target_bytes or count<(GAP+1)*CAMERAS:
            frames=[];events=[]
            for seq in range(count,count+batch):
                tick,cam=divmod(seq,CAMERAS);cam+=1;stamp=BASE+tick
                frames.append((cam,stamp*1000,json.dumps(objects(tick,cam),separators=(',',':')),'native:lab'))
                if tick%3==0:events.append((cam,stamp,stamp,'person','camera-object',stamp))
            with db:
                db.executemany('INSERT INTO camera_metadata_history(camera_id,stamp_ms,objects_json,session) VALUES(?,?,?,?)',frames)
                db.executemany('INSERT INTO event_markers(camera_id,started_at,ended_at,event_type,source,last_seen) VALUES(?,?,?,?,?,?)',events)
            count+=batch
            if progress is not None:
                current=size()
                if current>=next_report:
                    progress(current,count);next_report=current+256*MIB
        last=BASE+(count-1)//CAMERAS
        with db:
            records=[];rid=0
            for cam in range(1,CAMERAS+1):
                slug=f'cam-{cam}'
                for stamp in range(BASE+GAP,last+1,SEGMENT):
                    rid+=1;dt=datetime.fromtimestamp(stamp,timezone.utc)
                    relative=f'{slug}/{dt:%Y/%m/%d}/{dt:%Y%m%dT%H%M%S}.mp4'
                    records.append((rid,relative,slug,dt.strftime('%Y-%m-%dT%H:%M:%S'),iso(stamp),None,float(SEGMENT),100000000,stamp*10**9,1))
                    if len(records)>=batch:
                        db.executemany('INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?,?,?)',records);records=[]
            if records:db.executemany('INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?,?,?)',records)
        return {'source_bytes':size(),'metadata_rows':count,'recordings':rid,'last_stamp':last,'camera_count':CAMERAS}


def check_space(work_parent, datadir, target_bytes):
    """Conservative minimum, not a guarantee of InnoDB/undo/temp usage."""
    work_parent=Path(work_parent);datadir=Path(datadir)
    same=work_parent.stat().st_dev==datadir.stat().st_dev
    if same:
        if shutil.disk_usage(work_parent).free<5*target_bytes:raise RuntimeError('need >=5x target free space on shared filesystem')
    else:
        if shutil.disk_usage(work_parent).free<2.5*target_bytes:raise RuntimeError('need >=2.5x target free space for source/snapshot')
        if shutil.disk_usage(datadir).free<2.5*target_bytes:raise RuntimeError('need >=2.5x target free space on MariaDB filesystem')


def exercise(target, fixture):
    """Operate only on the migrated synthetic schema with application rights."""
    def conn():return contextlib.closing(database.open_db(target))
    def timed(fn):
        start=time.monotonic();result=fn();return result,round(time.monotonic()-start,6)
    last=fixture['last_stamp'];probe_stamp=(last+1)*1000
    def independent():
        with conn() as db:
            def index():
                with db:
                    sql_dialect.begin_write(db,'archive')
                    rid=db.execute('SELECT highwater FROM archive_recording_sequence WHERE id=1').fetchone()[0]+1
                    archive.store_recording(db,rid,('cam-11/probe.mp4','cam-11',iso(last+1),iso(last+1),None,1.0,1024,probe_stamp*1000000,1),False)
                return rid
            rid,archive_seconds=timed(index)
            job,export_seconds=timed(lambda:jobs.enqueue(db,1,11,{'start':last,'end':last+1},now=last+1))
            ok,metadata_seconds=timed(lambda:object_analytics.snapshot(db,11,'rtsp://192.0.2.11/main',probe_stamp,objects(last,11),'native:lab',received=probe_stamp))
            if not ok:raise RuntimeError('other camera observation rejected')
            return {'archive_seconds':archive_seconds,'export_seconds':export_seconds,'metadata_seconds':metadata_seconds,'recording_id':rid,'export_job_id':job}
    # Hold a real row write lock on camera 1 history while unrelated application
    # operations finish on another connection. Never hold the lock in production.
    with ThreadPoolExecutor(max_workers=1) as pool,conn() as db:
        db.begin()
        try:
            if db.execute('UPDATE camera_metadata_history SET session=? WHERE camera_id=1 AND stamp_ms=?',('native:locked',BASE*1000)).rowcount!=1:
                raise RuntimeError('missing row for contention test')
            concurrency=pool.submit(independent).result(timeout=30)
        finally:db.rollback()
    result=verify_retention(target,fixture)
    return {**concurrency,**result}

def verify_retention(target,fixture, *, estimate_size=True):
    last=fixture['last_stamp']
    with contextlib.closing(database.open_db(target)) as db:
        start=time.monotonic()
        before=db.execute('SELECT COUNT(*) FROM camera_metadata_history').fetchone()[0]
        if before!=fixture['metadata_rows']+1:raise RuntimeError('metadata count after concurrent write differs')
        # This is a synthetic stable index, not a real archive. Test production
        # retention algorithm against the deliberate gap without file operations.
        with patch.object(workers,'writes_permitted',return_value=True):
            removed=metadata_retention.reconcile(db,guard=lambda:True,complete=True,now=last+metadata_retention.PUBLISH_GRACE+SEGMENT)
        retention_seconds=round(time.monotonic()-start,6)
        after=db.execute('SELECT COUNT(*) FROM camera_metadata_history').fetchone()[0]
        if before-after!=CAMERAS*GAP:raise RuntimeError('retention deleted unexpected metadata rows')
        if db.execute("SELECT COUNT(*) FROM event_markers WHERE source='home_assistant'").fetchone()[0]!=1:raise RuntimeError('retention removed HA event')
        for cam in range(1,CAMERAS+1):
            if db.execute('SELECT MIN(stamp_ms) FROM camera_metadata_history WHERE camera_id=?',(cam,)).fetchone()[0]!=(BASE+GAP)*1000:raise RuntimeError('retention boundary differs')
        size=db.execute("SELECT COALESCE(SUM(DATA_LENGTH+INDEX_LENGTH),0) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()").fetchone()[0] if estimate_size else None
    return {'retention_seconds':retention_seconds,'deleted_metadata_rows':before-after,'deleted_total_rows':removed,'remaining_metadata_rows':after,'innodb_estimated_bytes':int(size) if size is not None else None}


def run(work, gib, socket):
    require_isolated()
    import mariadb
    work=Path(work).absolute()
    if not work.parent.is_dir() or work.exists() or work.is_symlink():raise ValueError('work directory must be new, existing parent required')
    def root(**kwargs):return mariadb.connect(unix_socket=socket,user='root',connect_timeout=3,**kwargs)
    with contextlib.closing(root(autocommit=True)) as admin,contextlib.closing(admin.cursor()) as cur:
        cur.execute('SELECT VERSION(),@@datadir');version,datadir=cur.fetchone()
        if 'MariaDB' not in version:raise RuntimeError('actual MariaDB required')
        check_space(work.parent,datadir,gib*GIB)
    work.mkdir(mode=0o700)
    suffix=secrets.token_hex(6);name='sunhill_test_scale_'+suffix;user='sunhill_scale_'+suffix;password=secrets.token_hex(32)
    report={'target_gib':gib,'server':version,'schema':name,'account':user,'status':'started'}
    def persist():
        tmp=work/'report.tmp';tmp.write_text(json.dumps(report,indent=2)+'\n');os.replace(tmp,work/'report.json')
    persist()
    try:
        start=time.monotonic()
        def progress(size,rows):
            print(f'Generated {size/GIB:.2f} GiB / {gib} GiB; {rows} metadata rows',file=sys.stderr,flush=True)
        fixture=create_source(work/'source.sqlite',gib*GIB,progress=progress)
        report.update(fixture=fixture,source_generation_seconds=round(time.monotonic()-start,3));persist()
        with contextlib.closing(root(autocommit=True)) as admin,contextlib.closing(admin.cursor()) as cur:
            cur.execute(f'CREATE DATABASE `{name}`')
            cur.execute(f"CREATE USER '{user}'@'localhost' IDENTIFIED BY '{password}'")
            cur.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{name}`.* TO '{user}'@'localhost'")
        secret=work/'password';fd=os.open(secret,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'w') as stream:stream.write(password)
        print('Provisioning and verifying migrated InnoDB data',file=sys.stderr,flush=True)
        start=time.monotonic()
        with contextlib.closing(root(database=name,autocommit=False)) as raw:
            report['migration']=prepare_lab(work/'source.sqlite',work/'snapshot',raw,expected_database=name)
        report['migration_seconds']=round(time.monotonic()-start,3);persist()
        print('Testing concurrent writes and retention',file=sys.stderr,flush=True)
        report['workload']=exercise(MariaDBTarget(socket,name,user,str(secret)),fixture)
        with contextlib.closing(root(autocommit=True)) as admin,contextlib.closing(admin.cursor()) as cur:
            cur.execute(f"DROP USER '{user}'@'localhost'");cur.execute(f'DROP DATABASE `{name}`')
        secret.unlink();report['status']='passed_synthetic_scale_only';persist()
    except BaseException as exc:
        report.update(status='failed',error_type=type(exc).__name__);persist();raise
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--confirm-isolated-vm',action='store_true',required=True)
    p.add_argument('--size-gib',type=int,choices=(3,10,50),required=True);p.add_argument('--work-dir',type=Path,required=True);p.add_argument('--socket',default='/run/mysqld/mysqld.sock');args=p.parse_args()
    if not Path(args.socket).is_absolute():p.error('socket must be absolute')
    print(json.dumps(run(args.work_dir,args.size_gib,args.socket),indent=2))
