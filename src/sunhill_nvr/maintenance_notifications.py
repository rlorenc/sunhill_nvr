"""Read-only worker view of planned upgrade downtime, written only by root."""
from __future__ import annotations
import json
import logging
import os
from pathlib import Path
import secrets
import stat
import time

FLAG=Path('/opt/sunhill-nvr/config/maintenance.flag')
GRACE=300


def marker(flag):return flag.with_name('maintenance-notifications.json')


def read(flag=FLAG):
    try:
        fd=os.open(marker(flag),os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode&0o022 or info.st_size>4096:return None
            data=json.load(f)
        if type(data.get('start')) is not int or data['start']<0:return None
        if data.get('end') is not None and (type(data['end']) is not int or data['end']<data['start']):return None
        return data
    except (OSError,ValueError,TypeError,AttributeError):return None


def quiet(now,flag=FLAG):
    try:flag.lstat();return True
    except FileNotFoundError:pass
    except OSError:return False
    data=read(flag)
    return bool(data and data.get('end') is not None and data['start']<=now<data['end']+GRACE)


def write(flag,*,end=False,now=None):
    """Atomic, fsynced sibling; diagnostic failure must not block recovery."""
    now=int(time.time()) if now is None else now
    target=marker(flag);temp=target.with_name('.maintenance-notifications-'+secrets.token_hex(12))
    try:
        old=read(flag)
        start=int(flag.stat().st_mtime)
        if old and old.get('end') is None:start=min(start,old['start'])
        data={'start':min(start,now),'end':now if end else None}
        fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o644)
        with os.fdopen(fd,'w') as f:
            os.fchmod(f.fileno(),0o644);json.dump(data,f);f.flush();os.fsync(f.fileno())
        os.replace(temp,target)
        fd=os.open(target.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)
    except (OSError,ValueError,TypeError):
        logging.warning('Cannot record maintenance notification window',exc_info=True)
    finally:
        try:temp.unlink(missing_ok=True)
        except OSError:pass
