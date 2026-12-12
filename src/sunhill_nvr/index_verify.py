"""Read-only bounded-page comparison of disk identities and indexed paths."""
from collections import defaultdict
from datetime import date
import os
import time
from . import pending_index,rotation,workers
from .files import open_confined

PAGE=64


def verify(config,db,*,camera=None,day=None,sample_limit=20,now=None):
    now=time.time() if now is None else now
    guard=workers.storage_guard(db,config.archive)
    if not guard():raise RuntimeError('archive unavailable')
    counts=defaultdict(lambda:{'physical':0,'matched':0,'unindexed_or_changed':0,'invalid':0,'vanished_during_scan':0,'indexed_rows':0,'index_missing_file':0,'index_unverifiable_file':0,'samples':[]})
    def issue(slug,key,path):
        c=counts[slug];c[key]+=1
        if len(c['samples'])<sample_limit:c['samples'].append({'reason':key,'path':path})
    def invalid(path):
        relative=str(path.relative_to(config.archive));issue(relative.split('/')[0],'invalid',relative)
    page={}
    def check_page():
        if not guard():raise RuntimeError('archive changed during verification')
        known=pending_index.indexed_many(db,page)
        for path,observed in page.items():
            slug=path.split('/')[0];c=counts[slug]
            # Rotation/publication remain live; distinguish disappeared/changed
            # paths from an actual mismatch in a stable observed file.
            try:
                current=(config.archive/path).lstat()
                if (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns,current.st_ctime_ns)!=(observed.st_dev,observed.st_ino,observed.st_size,observed.st_mtime_ns,observed.st_ctime_ns):
                    issue(slug,'vanished_during_scan',path);continue
            except FileNotFoundError:issue(slug,'vanished_during_scan',path);continue
            if path in known:c['matched']+=1
            else:issue(slug,'unindexed_or_changed',path)
        page.clear()
    for rec in rotation.iter_recordings(config.archive,min_age_seconds=30,now=now,dates={day} if day else None,timezone_name=config.timezone,camera=camera,on_invalid=invalid):
        relative=str(rec.path.relative_to(config.archive));slug=relative.split('/')[0];counts[slug]['physical']+=1
        try:
            fd,info=open_confined(config.archive,relative);os.close(fd)
        except FileNotFoundError:issue(slug,'vanished_during_scan',relative);continue
        except (OSError,ValueError,RuntimeError):issue(slug,'invalid',relative);continue
        page[relative]=info
        if len(page)==PAGE:check_page()
    if page:check_page()
    # Reverse direction: check that indexed paths exist and have safe identities.
    # Keyset pagination never loads the entire recordings table.
    last=0
    filters='';params=[]
    if camera:filters+=' AND camera=?';params.append(camera)
    if day:
        prefix=day.strftime('%Y/%m/%d/')
        if camera:filters+=" AND relative_path LIKE ? ESCAPE '!'";params.append(camera.replace('!','!!').replace('_','!_').replace('%','!%')+'/'+prefix+'%')
        else:filters+=' AND relative_path LIKE ?';params.append('%/'+prefix+'%')
    while True:
        if not guard():raise RuntimeError('archive changed during verification')
        rows=db.execute('SELECT id,camera,relative_path FROM recordings WHERE id>?'+filters+' ORDER BY id LIMIT ?',(last,*params,PAGE)).fetchall()
        if not rows:break
        for rid,slug,path in rows:
            counts[slug]['indexed_rows']+=1
            try:fd,_=open_confined(config.archive,path);os.close(fd)
            except FileNotFoundError:issue(slug,'index_missing_file',path)
            except (OSError,ValueError,RuntimeError):issue(slug,'index_unverifiable_file',path)
        last=rows[-1][0]
    if not guard():raise RuntimeError('archive changed during verification')
    if camera:counts[camera]
    return {'as_of':now,'camera':camera,'day':day.isoformat() if day else None,'cameras':dict(sorted(counts.items())),
            'note':'Live read-only observations, not atomic snapshot or authorization to delete. Physical scan excludes files younger than 30s and noncanonical layouts; reverse scan may race rotation.'}


def main(argv=None):
    import argparse,contextlib,json
    from pathlib import Path
    from . import config,database,index_control
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--config',type=Path,default=Path('/opt/sunhill-nvr/config/config.json'))
    p.add_argument('--camera');p.add_argument('--date',type=date.fromisoformat);p.add_argument('--sample-limit',type=int,default=20)
    p.add_argument('--all',action='store_true',help='explicitly authorize full archive read-only scan')
    args=p.parse_args(argv)
    if not (args.camera or args.date or args.all):p.error('choose --camera, --date or --all')
    if not 0<=args.sample_limit<=100:p.error('invalid sample limit')
    cfg=config.load(args.config)
    with contextlib.closing(database.open_readonly(database.target(cfg))) as db:
        if args.camera and not db.execute('SELECT 1 FROM cameras WHERE slug=?',(args.camera,)).fetchone():p.error('unknown camera')
        result=verify(cfg,db,camera=args.camera,day=args.date,sample_limit=args.sample_limit)
        result['index_state']=index_control.read(db).get('state')
        print(json.dumps(result,indent=2))


if __name__=='__main__':main()
