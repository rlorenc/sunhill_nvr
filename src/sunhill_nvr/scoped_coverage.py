"""Conservative proof for one removed interval, independent of other cameras.

Use exclusive archive access for rotation. Full-scan cleanup separately checks
directory identities for concurrent publication under the index stability lock.
The supported archive layout bounds local offsets to <24 h and valid indexed
recordings to <=24 h. Inspect all potentially overlapping date directories,
including both DST candidates. Unknown paths/identities defer cleanup.
"""
from datetime import datetime, timedelta, timezone
import contextlib
import os
import stat
import math
from zoneinfo import ZoneInfo
from .timeline import utc_candidates
from . import fd_mount, metadata_retention, rotation
from .files import open_confined


def days_for(spans):
    if not spans:return ()
    lo=min(a for a,_ in spans);hi=max(b for _,b in spans)
    # Start of an overlapping recording can precede lo by one maximum
    # duration; its local date can differ from UTC by up to one more day.
    start=datetime.fromtimestamp(lo/1000,timezone.utc).date()-timedelta(days=2)
    end=datetime.fromtimestamp(hi/1000,timezone.utc).date()+timedelta(days=1)
    count=(end-start).days+1
    if not 1<=count<=7:raise ValueError('invalid scoped coverage window')
    return tuple(start+timedelta(days=i) for i in range(count))


def prove(db,root,slug,spans,*,guard,timezone_name="Europe/Warsaw",should_stop=lambda:False,overlaps_only=False):
    if not rotation.CAMERA.fullmatch(slug) or not spans:return False
    if should_stop() or not guard():return False
    flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW
    page={}
    def flush():
        if should_stop() or not guard():return False
        if page:
            rows=db.execute('SELECT r.relative_path,r.camera,r.utc_first,r.utc_second,r.duration,r.file_size,r.mtime_ns,i.device,i.inode,i.ctime_ns FROM recordings r JOIN recording_identity i ON r.relative_path=i.relative_path WHERE r.relative_path IN ('+','.join('?' for _ in page)+')',list(page)).fetchall()
            if len(rows)!=len(page):return False
            for path,camera,first,second,duration,size,mtime,device,inode,ctime in rows:
                info,expected=page[path]
                if camera!=slug or not math.isfinite(duration) or not 0<duration<=metadata_retention.MAX_INDEX_DURATION:return False
                if (size,mtime,device,inode,ctime)!=(info.st_size,info.st_mtime_ns,str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns)):return False
                if (first,second)!=expected:return False
        page.clear();return True
    try:
        dates=days_for(spans);zone=ZoneInfo(timezone_name)
        with contextlib.ExitStack() as root_stack:
            base=os.open(root,flags);root_stack.callback(os.close,base)
            mount=fd_mount.identity(base)
            for day in dates:
                if should_stop():return False
                parts=(slug,*day.strftime('%Y/%m/%d').split('/'))
                with contextlib.ExitStack() as stack:
                    current=base
                    try:
                        for part in parts:
                            current=os.open(part,flags,dir_fd=current);stack.callback(os.close,current)
                            fd_mount.require_same(mount,current)
                    except FileNotFoundError:continue
                    with os.scandir(current) as entries:
                        for entry in entries:
                            if should_stop():return False
                            # Unknown nested directories and symlink MP4s
                            # invalidate the proof rather than being ignored.
                            if entry.is_symlink() or entry.is_dir(follow_symlinks=False):return False
                            if not entry.name.lower().endswith('.mp4'):continue
                            relative='/'.join((*parts,entry.name))
                            rec=rotation.recording_info(root,root/relative,strict=True)
                            if rec is None:return False
                            times=(rec.utc_timestamp,) if rec.utc_timestamp is not None else utc_candidates(rec.timestamp,zone)
                            if not times:return False
                            if overlaps_only and all(t.timestamp()*1000>=hi or
                                (t.timestamp()+metadata_retention.MAX_INDEX_DURATION)*1000<=lo
                                for t in times for lo,hi in spans):
                                continue
                            fd,info=open_confined(root,relative)
                            try:
                                if not stat.S_ISREG(info.st_mode) or info.st_size<=0:return False
                                if (rec.device,rec.inode,rec.size,rec.mtime_ns,rec.ctime_ns)!=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns):return False
                            finally:os.close(fd)
                            expected=(times[0].isoformat(),times[1].isoformat() if len(times)>1 else None)
                            page[relative]=(info,expected)
                            if len(page)>=64 and not flush():return False
            if not flush():return False
        # All surviving valid candidates must have interpretable timing. A
        # missing or malformed indexed timestamp cannot establish absence.
        for lo,hi in spans:
            if metadata_retention.coverage_for_scope(db,slug,lo,hi) is None:return False
        return not should_stop() and guard()
    except (OSError,ValueError,TypeError,OverflowError,fd_mount.MountBoundary,fd_mount.MountUnavailable):
        return False


class HistoryProof:
    """Verify only UTC days with actual deletion candidates, once per camera.

    A finished unit may receive another file during a long scan or a restart.
    Check directory versions around physical verification and each delete,
    including creation of previously missing directories. The shared archive
    guard allows recording to continue and the index stays locked.
    """
    DAY=86_400_000

    def __init__(self,db,config,slug,cutoff,guard,should_stop):
        self.db=db
        self.config=config
        self.slug=slug
        self.cutoff=cutoff
        self.guard=guard
        self.should_stop=should_stop
        self.checked=set()
        self.versions={}

    def stable(self):
        for path,prior in self.versions.items():
            try:
                info=path.lstat()
                current=(info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns)
            except FileNotFoundError:current=None
            except OSError:return False
            if prior!=current:return False
        return True

    def verify(self,lo,hi):
        if not rotation.CAMERA.fullmatch(self.slug):return False
        for day in range(lo//self.DAY,hi//self.DAY+1):
            if day in self.checked:continue
            if self.should_stop():return False
            spans=[(day*self.DAY,min((day+1)*self.DAY,self.cutoff))]
            try:
                for date in days_for(spans):
                    path=self.config.archive/self.slug/date.strftime('%Y/%m/%d')
                    if path in self.versions:continue
                    try:
                        info=path.lstat()
                        version=(info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns)
                    except FileNotFoundError:version=None
                    self.versions[path]=version
            except (OSError,ValueError,OverflowError):return False
            if not prove(self.db,self.config.archive,self.slug,spans,guard=self.guard,
                         timezone_name=self.config.timezone,should_stop=self.should_stop,
                         overlaps_only=True):return False
            self.checked.add(day)
        return True
