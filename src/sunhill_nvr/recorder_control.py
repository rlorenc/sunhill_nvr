"""Database-independent recorder control for the experimental MariaDB runtime.

The main supervisor never opens a DB connection. The background controller
publishes a validated configuration and retains a private, durable last-known
snapshot. The archive is still the authoritative source of published files.
"""
from __future__ import annotations
import contextlib
from collections import OrderedDict
import hashlib
import json
import logging
import os
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from . import database, workers, storage_paths, sql_dialect
from .cameras import SLUG
from .recording_settings import SEGMENT_SECONDS, segment_seconds

MAX_CACHE_BYTES=1024*1024


@dataclass(frozen=True)
class Snapshot:
    cameras: frozenset[str]
    duration: int
    minimum: int
    location: Path | None


def identity(cfg):
    # Bind cache to configuration, storage paths and actual backend identity.
    # Credentials themselves are deliberately not included.
    t=database.target(cfg)
    values=[str(cfg.database),str(cfg.archive),str(cfg.staging),str(cfg.control_state),cfg.timezone,cfg.hostname,
            t.unix_socket,t.database,t.user,t.password_file]
    return hashlib.sha256(json.dumps(values,separators=(',',':')).encode()).hexdigest()


def decode_snapshot(cfg, raw, *, offline=False):
    if not isinstance(raw,dict) or set(raw)!={'version','identity','cameras','duration','minimum','location'}:
        raise ValueError('invalid recorder cache')
    if raw['version']!=1 or raw['identity']!=identity(cfg):raise ValueError('recorder cache identity mismatch')
    cameras=raw['cameras'];duration=raw['duration'];minimum=raw['minimum'];location=raw['location']
    if (not isinstance(cameras,list) or len(cameras)>10000 or any(not isinstance(s,str) or not SLUG.fullmatch(s) for s in cameras)
        or len(set(cameras))!=len(cameras)):raise ValueError('invalid cached cameras')
    if type(duration) is not int or duration not in SEGMENT_SECONDS:raise ValueError('invalid cached segment duration')
    if type(minimum) is not int or not 1<=minimum<=10_000_000_000:raise ValueError('invalid cached reserve')
    if location is not None:
        if not isinstance(location,str):raise ValueError('invalid cached location')
        path=Path(location)
        if not path.is_absolute() or path==Path('/') or str(path)!=location or '..' in path.parts or (path!=cfg.archive and path not in cfg.archive.parents):
            raise ValueError('invalid cached mount location')
        location=path
    elif offline:
        # Never cold-start on an unregistered/ambiguous mount without DB.
        raise ValueError('offline startup requires enrolled data mount')
    return Snapshot(frozenset(cameras),duration,minimum,location)


def cache_path(cfg):return cfg.database.parent/'recorder-control.json'


def load_cache(cfg):
    fd=os.open(cache_path(cfg),os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as file:
        info=os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.geteuid() or info.st_nlink!=1 or info.st_mode&0o077:
            raise ValueError('unsafe recorder cache')
        raw=file.read(MAX_CACHE_BYTES+1)
    if len(raw)>MAX_CACHE_BYTES:raise ValueError('recorder cache too large')
    return decode_snapshot(cfg,json.loads(raw),offline=True)


def _sync_parent(path):
    fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)


def remove_cache(cfg):
    path=cache_path(cfg)
    path.unlink(missing_ok=True)
    _sync_parent(path)


def save_cache(cfg,snapshot):
    path=cache_path(cfg)
    if snapshot.location is None:
        remove_cache(cfg);return
    raw={'version':1,'identity':identity(cfg),'cameras':sorted(snapshot.cameras),'duration':snapshot.duration,
         'minimum':snapshot.minimum,'location':str(snapshot.location)}
    decode_snapshot(cfg,raw,offline=True)
    data=json.dumps(raw,separators=(',',':')).encode('utf-8')
    if len(data)>MAX_CACHE_BYTES:raise ValueError('recorder cache too large')
    fd,name=tempfile.mkstemp(prefix='.recorder-control-',dir=path.parent)
    temp=Path(name)
    try:
        with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
        os.replace(temp,path);_sync_parent(path)
    finally:temp.unlink(missing_ok=True)


def read_config(cfg,db):
    # One consistent snapshot; no database lock in the recorder thread.
    with db:
        sql_dialect.begin_read(db)
        cameras=workers.selected_recorders(db)
        duration=segment_seconds(db)
        minimum=workers.recording_minimum_free(db,cfg)
        location=storage_paths.required_location(db,cfg.archive)
        faults={name.split(':',1)[1] for (name,) in db.execute("SELECT name FROM system_health WHERE SUBSTR(name,1,17)='recorder_process:' AND state='recording_process_error'") if name.split(':',1)[1] in cameras}
    snap=decode_snapshot(cfg,{'version':1,'identity':identity(cfg),'cameras':sorted(cameras),'duration':duration,
                               'minimum':minimum,'location':str(location) if location is not None else None})
    return snap,faults


class RecorderControl:
    def __init__(self,cfg,*,start=True):
        self.cfg=cfg;self.lock=threading.Lock();self.stop=threading.Event()
        self.snapshot=None;self.generation=0;self.epoch=0;self.restored=None
        self.health=None;self.health_at=None;self.audio={};self.notifications=OrderedDict();self.paused=False
        if workers.writes_permitted():
            try:self.snapshot=load_cache(cfg)
            except (OSError,ValueError,TypeError):pass
        self.thread=threading.Thread(target=self._run,name='recorder-control',daemon=True)
        if start:self.thread.start()

    def current(self):
        with self.lock:return self.snapshot,self.generation,self.restored

    def pause(self):
        with self.lock:
            if not self.paused:
                self.epoch+=1;self.snapshot=None;self.restored=None;self.health=None;self.health_at=None;self.audio.clear();self.notifications.clear();self.paused=True
                try:remove_cache(self.cfg)
                except OSError:logging.exception('Cannot invalidate recorder cache during maintenance')

    def resume(self):
        with self.lock:self.paused=False

    def observations(self,worker,*,process_known):
        # Replace last-value health snapshots, but retain latest audio per camera
        # until successfully written. Never share mutable supervisor objects.
        with self.lock:
            if self.paused:return
            self.health=(set(worker.corrupt_cameras),set(worker.blocked_cameras),set(worker.preparation_failures),
                         set(worker.process_failures) if process_known else None,set(worker.notification_blocked_cameras))
            self.health_at=int(time.time())
            for slug,value in worker.audio_observations.items():
                if slug not in self.audio or value[0]>=self.audio[slug][0]:self.audio[slug]=value
            worker.audio_observations.clear()
            for key,value in worker.notification_observations.items():
                self.notifications[key]=value
                self.notifications.move_to_end(key)
                if len(self.notifications)>4096:self.notifications.popitem(last=False)
            worker.notification_observations.clear()

    def refresh(self):
        with self.lock:
            if self.paused:return
            epoch=self.epoch
        if not workers.writes_permitted():self.pause();return
        try:
            with contextlib.closing(database.open_db(database.target(self.cfg),1000)) as db:
                snap,faults=read_config(self.cfg,db)
                with self.lock:
                    if self.paused or epoch!=self.epoch or self.stop.is_set() or not workers.writes_permitted():return
                    # Check actual enrolled mount before making an offline cache.
                    # No DB calls in main recorder loop; a valid empty camera set
                    # must override any previous non-empty snapshot immediately.
                    if snap!=self.snapshot or self.generation==0:
                        try:
                            storage_paths.check_location(self.cfg.archive,snap.location)
                            save_cache(self.cfg,snap)
                        except (OSError,ValueError,RuntimeError):
                            try:remove_cache(self.cfg)
                            except OSError:logging.exception('Cannot remove stale recorder cache')
                            logging.warning('Cannot persist recorder configuration; using validated live settings')
                    self.snapshot=snap;self.generation+=1
                    if self.restored is None:self.restored=frozenset(faults)
                    health=self.health;health_at=self.health_at;audio=dict(self.audio);notifications=dict(self.notifications)
                if health is not None and workers.writes_permitted():
                    try:
                        workers.update_recorder_faults(db,health[0],blocked=health[1],staging=health[2],process=health[3],observed_at=health_at,notification_blocked=health[4])
                        workers.update_recorder_audio(db,audio)
                        workers.update_recorder_notifications(db,notifications)
                    except Exception as error:
                        logging.warning('Recorder health write deferred: %s',type(error).__name__)
                    else:
                        with self.lock:
                            for slug,value in audio.items():
                                if self.audio.get(slug)==value:self.audio.pop(slug,None)
                            for key,value in notifications.items():
                                if self.notifications.get(key)==value:self.notifications.pop(key,None)
        except database.DB_ERRORS as error:
            # Keep the last validated snapshot. Do not retry a transaction on
            # the same failed/unknown-outcome connection.
            logging.warning('Recorder control database unavailable: %s',type(error).__name__)
        except Exception:
            logging.exception('Recorder control configuration failure')
            with self.lock:
                if epoch==self.epoch:
                    self.snapshot=None
                    try:remove_cache(self.cfg)
                    except OSError:logging.exception('Cannot invalidate recorder cache')

    def _run(self):
        while not self.stop.is_set():
            self.refresh();self.stop.wait(5)

    def close(self):
        self.stop.set()
        if self.thread.is_alive():self.thread.join(timeout=.5)
