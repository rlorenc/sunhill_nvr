"""Continuous RTSP recorder supervisor and completed-segment publishing."""
from __future__ import annotations
import datetime as dt
import contextlib
from concurrent.futures import ThreadPoolExecutor
import fcntl
import logging
import errno
import json
import os
import re
import secrets
import subprocess
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo
from .media import probe,MediaError
from .recorder import SLUG,prepare_days,publish_closed_segment,recording_command,validate_staging_parts
from . import fd_mount,staging_cleanup,recording_quality
from .activity_rpc import ActivityUnavailable,ActivityPathUnavailable
from .retention import publication_gate
from .publication_probe import PublicationProbes,PENDING

def same_recording_mount(staging: Path, archive: Path) -> bool:
    flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW
    first=os.open(staging,flags)
    try:
        second=os.open(archive,flags)
        try:return fd_mount.identity(first)==fd_mount.identity(second)
        finally:os.close(second)
    finally:os.close(first)

@dataclass
class ProcessState:
    process: object
    session: str
    started_at: float
    audio: str = 'copy'
    stopping_at: float | None = None
    last_segment_at: float | None = None
    segment_seconds: int = 300
    hevc: bool = False
    planned_stop: bool = False
    timestamp_failures: int = 0

def probe_rtsp_codec(slug: str) -> str | None:
    """Bounded probe of the same local main alias; failure never blocks recording."""
    if not SLUG.fullmatch(slug):return None
    try:
        result=subprocess.run(['/usr/bin/ffprobe','-v','error','-rtsp_transport','tcp','-timeout','3000000',
                               '-analyzeduration','1000000','-probesize','1000000','-select_streams','v:0',
                               '-show_entries','stream=codec_name','-of','json',f'rtsp://127.0.0.1:8554/{slug}'],
                              stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=5,check=True)
        return json.loads(result.stdout)['streams'][0]['codec_name']
    except (OSError,subprocess.SubprocessError,ValueError,KeyError,IndexError,TypeError):return None

PUBLICATION_GRACE_SECONDS=30
PUBLICATION_LOCK_WAIT_SECONDS=0.5

class ArchivePublicationBusy(BlockingIOError):pass
class ArchiveLockUnavailable(RuntimeError):pass

class Supervisor:
    def __init__(self,staging: Path,archive: Path,*,timezone: str='Europe/Warsaw',
                 active: Callable[[Path],bool],spawn=None,inspect=None,archive_lock: Path | None = None,monotonic=None,
                 segment_watchdog_seconds: int = 1200, codec_probe=None, probe_workers: int=0):
        if staging.is_symlink() or archive.is_symlink() or not staging.is_dir() or not archive.is_dir():
            raise ValueError('recording roots must be available real directories')
        if not same_recording_mount(staging,archive):
            raise ValueError('staging and archive must be on same filesystem')
        self.staging=staging;self.archive=archive;self.zone=ZoneInfo(timezone);self.active=active
        self.spawn=spawn or (lambda command:subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,env={'PATH':'/usr/bin:/bin','TZ':timezone,'LANG':'C.UTF-8'}))
        self.inspect=inspect or probe
        self.codec_probe=codec_probe
        self.untagged_retry=set()
        self.timestamp_retry=set()
        self.archive_lock=archive_lock
        self.monotonic=monotonic or time.monotonic
        if type(segment_watchdog_seconds) is not int or segment_watchdog_seconds < 30:
            raise ValueError('invalid segment watchdog interval')
        self.segment_watchdog_seconds=segment_watchdog_seconds
        self.next_staging_cleanup=self.monotonic()+3600
        self.probe_failures=OrderedDict()
        self.publish_failures=OrderedDict()
        self.publication_deferrals={}
        self.publication_log_at={}
        self.corrupt_cameras=set()
        self.blocked_cameras=set()
        self.notification_blocked_cameras=set()
        self.preparation_failures=set()
        self.process_failures=set()
        self.audio_observations={}
        self.notification_observations=OrderedDict()
        self.running={};self.next_attempt={};self.failures={};self.audio_modes={}
        self.last_tick_wall=None
        self.publication_probes=PublicationProbes(self.inspect,workers=probe_workers) if probe_workers else None

    def tick(self,cameras: set[str],now: float, *, configured_cameras: set[str] | None=None, segment_seconds: int=300, on_published=None, mount_check=None) -> None:
        from .recording_settings import SEGMENT_SECONDS
        def require_mount():
            if mount_check is not None and not mount_check():
                raise RuntimeError('recording storage changed')
        require_mount()
        if type(segment_seconds) is not int or segment_seconds not in SEGMENT_SECONDS:raise ValueError('invalid segment duration')
        if any(not isinstance(s,str) or not SLUG.fullmatch(s) for s in cameras):raise ValueError('invalid camera')
        configured_cameras=cameras if configured_cameras is None else configured_cameras
        if not isinstance(configured_cameras,set) or not cameras.issubset(configured_cameras) or any(not isinstance(s,str) or not SLUG.fullmatch(s) for s in configured_cameras):raise ValueError('invalid configured cameras')
        if (self.staging.is_symlink() or self.archive.is_symlink() or not self.staging.is_dir() or
            not self.archive.is_dir() or not same_recording_mount(self.staging,self.archive)):
            raise RuntimeError('recording storage changed')
        # A backward NTP correction must not postpone process restart or kill
        # deadlines by the size of the clock adjustment. Calendar paths still
        # use the corrected wall clock.
        if self.last_tick_wall is not None and now<self.last_tick_wall:
            shift=now-self.last_tick_wall
            for slug in self.next_attempt:self.next_attempt[slug]+=shift
            for state in self.running.values():
                state.started_at+=shift
                if state.stopping_at is not None:state.stopping_at+=shift
        self.last_tick_wall=now
        today=dt.datetime.fromtimestamp(now,self.zone).date()
        self.preparation_failures.intersection_update(cameras)
        self.process_failures.intersection_update(configured_cameras)
        for slug,state in list(self.running.items()):
            if (slug not in cameras or state.segment_seconds!=segment_seconds) and state.process.poll() is None and state.stopping_at is None:
                try:state.process.terminate()
                except ProcessLookupError:pass
                state.stopping_at=now
                state.planned_stop=True
            if state.stopping_at is not None and state.process.poll() is None and now-state.stopping_at>=10:
                try:state.process.kill()
                except ProcessLookupError:pass
            code=state.process.poll()
            if code is not None:
                del self.running[slug]
                if slug in cameras and state.stopping_at is None:self.process_failures.add(slug)
                # Some cameras send audio codecs that MP4 cannot mux directly.
                # Alternate strategies after an early failure; video always remains
                # stream-copied and a successful long-running strategy is retained.
                if slug in cameras and state.stopping_at is None and code!=0 and now-state.started_at<60:
                    if state.hevc:self.untagged_retry.add(slug)
                    else:self.audio_modes[slug]='aac' if state.audio=='copy' else 'copy'
                if state.planned_stop:
                    self.next_attempt.pop(slug,None)
                else:
                    self.failures[slug]=min(self.failures.get(slug,0)+1,8)
                    self.next_attempt[slug]=now+min(300,2**self.failures[slug])
            elif state.stopping_at is None:
                try:
                    require_mount()
                    prepare_days(self.staging,slug,today,days=3,session=state.session)
                    self.preparation_failures.discard(slug)
                except (OSError,ValueError,fd_mount.MountBoundary):
                    # A broken camera directory must not stop other recorders.
                    # Stop this process before it encounters an unsafe path.
                    self.preparation_failures.add(slug)
                    try:state.process.terminate()
                    except ProcessLookupError:pass
                    state.stopping_at=now
        self.untagged_retry.intersection_update(configured_cameras)
        self.timestamp_retry.intersection_update(configured_cameras)
        starting=sorted(slug for slug in cameras if slug not in self.running and now>=self.next_attempt.get(slug,0))
        hints={}
        to_probe=[slug for slug in starting if slug not in self.untagged_retry]
        if self.codec_probe is not None and to_probe:
            with ThreadPoolExecutor(max_workers=min(8,len(to_probe))) as pool:
                def safe_codec(slug):
                    try:return self.codec_probe(slug)
                    except Exception as error:
                        logging.warning('Camera codec probe failed: camera=%s error=%s',slug,type(error).__name__)
                        return None
                hints=dict(zip(to_probe,pool.map(safe_codec,to_probe)))
        for slug in starting:
            require_mount()
            session=secrets.token_hex(16)
            try:
                prepare_days(self.staging,slug,today,days=3,session=session)
            except (OSError,ValueError,fd_mount.MountBoundary):
                self.preparation_failures.add(slug)
                self.failures[slug]=min(self.failures.get(slug,0)+1,8)
                self.next_attempt[slug]=now+min(300,2**self.failures[slug])
                continue
            self.preparation_failures.discard(slug)
            audio=self.audio_modes.get(slug,'copy')
            hevc=hints.get(slug)=='hevc'
            command=recording_command(slug,self.staging,session=session,audio=audio,segment_seconds=segment_seconds,hevc=hevc,generate_pts=slug in self.timestamp_retry)
            require_mount()
            try:
                process=self.spawn(command)
            except OSError:
                self.process_failures.add(slug)
                self.failures[slug]=min(self.failures.get(slug,0)+1,8)
                self.next_attempt[slug]=now+min(300,2**self.failures[slug])
                continue
            self.untagged_retry.discard(slug)
            self.running[slug]=ProcessState(process,session,now,audio,last_segment_at=self.monotonic(),segment_seconds=segment_seconds,hevc=hevc)
        # Only configured camera staging trees are visited. Stale sessions survive
        # service crashes and are processed after the file-activity check succeeds.
        require_mount()
        staged={p.name for p in self.staging.iterdir() if p.is_dir() and not p.is_symlink() and SLUG.fullmatch(p.name)}
        unseen=set(self.probe_failures)|set(self.publish_failures)
        corrupt=set();blocked=set();watchdog_blocked=set();waiting={}
        alert_blocked=set()
        def current_session(slug,candidate):
            state=self.running.get(slug)
            parts=candidate.relative_to(self.staging).parts
            return state is not None and len(parts)==6 and parts[1]==state.session
        def mark_blocked(slug,candidate):
            blocked.add(slug)
            state=self.running.get(slug)
            failure=self.publish_failures.get(candidate)
            if current_session(slug,candidate):
                watchdog_blocked.add(slug)
                if slug in cameras and not state.planned_stop:alert_blocked.add(slug)
            elif failure and failure[3]:
                watchdog_blocked.add(slug)
        def defer(slug,candidate,signature,reason):
            # A still-growing segment whose activity cannot be checked is
            # not evidence of failed publication. Time only unchanged files.
            prior=self.publication_deferrals.get(candidate)
            timestamp=self.monotonic()
            first=prior[1] if prior and prior[0]==signature else timestamp
            elapsed=timestamp-first
            waiting[candidate]=(signature,first,reason)
            if current_session(slug,candidate):watchdog_blocked.add(slug)
            if elapsed>=PUBLICATION_GRACE_SECONDS:
                mark_blocked(slug,candidate)
                if not prior or prior[2]!=reason or slug not in self.blocked_cameras:
                    logging.error('Recording publication delayed: camera=%s file=%s reason=%s elapsed=%.1fs',slug,candidate.name,reason,elapsed)
            elif timestamp-self.publication_log_at.get(slug,float('-inf'))>=60:
                self.publication_log_at[slug]=timestamp
                logging.warning('Recording publication deferred: camera=%s file=%s reason=%s',slug,candidate.name,reason)
        def failed(slug,candidate,signature,previous,error):
            shared=isinstance(error,ArchiveLockUnavailable) or getattr(error,'errno',None) in (
                errno.ENOSPC,errno.EDQUOT,errno.EROFS,errno.EIO,errno.ESTALE,errno.ENODEV,errno.EMFILE,errno.ENFILE)
            logging.error('Recording publication failed: camera=%s file=%s error=%s: %s',slug,candidate.name,type(error).__name__,error)
            failures=min((previous[1] if previous and previous[0]==signature else 0)+1,8)
            self.publish_failures[candidate]=(signature,failures,self.monotonic()+min(900,15*2**(failures-1)),shared)
            mark_blocked(slug,candidate)
            self.publish_failures.move_to_end(candidate)
            if len(self.publish_failures)>4096:self.publish_failures.popitem(last=False)
        def observe_segment(slug,candidate,signature,good,audio=None):
            # Alert evidence only: old or removed sessions are still recovered
            # exactly as before, but cannot create a fresh camera alarm.
            state=self.running.get(slug)
            if slug not in cameras or state is None or state.planned_stop:return
            parts=candidate.relative_to(self.staging).parts
            if len(parts)!=6 or parts[1]!=state.session:return
            key=(slug,str(candidate.relative_to(self.staging)))
            self.notification_observations[key]=(signature[3],good,audio)
            self.notification_observations.move_to_end(key)
            if len(self.notification_observations)>4096:self.notification_observations.popitem(last=False)
        candidates=[]
        for slug in sorted(staged):
            base=self.staging/slug
            if base.is_symlink() or not base.is_dir():continue
            for candidate in base.rglob('*.mp4'):
                if candidate.is_symlink() or not candidate.is_file():continue
                unseen.discard(candidate)
                try:
                    validate_staging_parts(candidate.relative_to(self.staging).parts)
                    info=candidate.stat();signature=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)
                    previous=self.probe_failures.get(candidate)
                    publish_failure=self.publish_failures.get(candidate)
                    if publish_failure and publish_failure[0]==signature and self.monotonic()<publish_failure[2]:
                        mark_blocked(slug,candidate);continue
                    if previous and previous[0]==signature and self.monotonic()<previous[2]:
                        corrupt.add(slug);continue
                    candidates.append((slug,candidate,info,signature,previous,publish_failure))
                except (OSError,ValueError,MediaError):continue
        def pending_probe(slug,candidate,signature,previous,publish_failure):
            if current_session(slug,candidate):watchdog_blocked.add(slug)
            if previous:corrupt.add(slug)
            if publish_failure:mark_blocked(slug,candidate)
            prior=self.publication_deferrals.get(candidate)
            if prior and prior[0]==signature:defer(slug,candidate,signature,prior[2])
        if self.publication_probes is not None:
            self.publication_probes.retain({item[1]:(*item[3],item[2].st_ctime_ns) for item in candidates})
            # The privileged helper sees our own FFprobe child as an opener.
            # Do not cancel an in-flight probe because of its own descriptor.
            # Recheck activity only after the subprocess has completed.
            ready=[]
            for item in candidates:
                slug,candidate,_,signature,previous,publish_failure=item
                task=self.publication_probes.tasks.get(candidate)
                if task is not None and not task[2].done():
                    pending_probe(slug,candidate,signature,previous,publish_failure)
                else:ready.append(item)
            candidates=ready
            # Collect finished work before submitting more candidates.
            candidates.sort(key=lambda item:item[1] not in self.publication_probes.tasks)
        # One fresh snapshot per bounded group; a second individual check
        # under the archive lock is still mandatory before publication.
        batch=getattr(self.active,'batch',None)
        helper_failed=None
        def checked_batch(paths):
            try:
                states=batch(paths)
                if len(states)!=len(paths) or any(type(value) is not bool for value in states):
                    raise ActivityUnavailable('invalid activity batch response')
                return states
            except ActivityPathUnavailable as error:
                # Isolate a single invalid path without discarding the other
                # cameras or reverting every valid file to a separate /proc scan.
                if len(paths)==1:return [error]
                mid=len(paths)//2
                return checked_batch(paths[:mid])+checked_batch(paths[mid:])
        for offset in range(0,len(candidates),64):
            group=candidates[offset:offset+64]
            states=None
            if batch is not None and helper_failed is None:
                try:states=checked_batch([item[1] for item in group])
                except ActivityUnavailable as error:helper_failed=str(error)
            for i,(slug,candidate,info,signature,previous,publish_failure) in enumerate(group):
                try:
                    if helper_failed is not None:
                        if previous:corrupt.add(slug)
                        if publish_failure:mark_blocked(slug,candidate)
                        defer(slug,candidate,signature,helper_failed);continue
                    active=states[i] if states is not None else self.active(candidate)
                    if isinstance(active,ActivityPathUnavailable):raise active
                    if active:
                        if self.publication_probes is not None:self.publication_probes.discard(candidate)
                        if previous:corrupt.add(slug)
                        if publish_failure:mark_blocked(slug,candidate)
                        continue
                    current=candidate.stat()
                    if (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns)!=signature:continue
                    try:
                        if self.publication_probes is None:inspection=self.inspect(candidate)
                        else:
                            inspection=self.publication_probes.request(slug,candidate,(*signature,current.st_ctime_ns))
                            if inspection is PENDING:
                                pending_probe(slug,candidate,signature,previous,publish_failure)
                                continue
                    except (OSError,ValueError,MediaError):
                        corrupt.add(slug)
                        observe_segment(slug,candidate,signature,False)
                        failures=min((previous[1] if previous and previous[0]==signature else 0)+1,8)
                        self.probe_failures[candidate]=(signature,failures,self.monotonic()+min(900,15*2**(failures-1)))
                        self.probe_failures.move_to_end(candidate)
                        if len(self.probe_failures)>4096:self.probe_failures.popitem(last=False)
                        continue
                    with self.shared_archive_lock():
                        require_mount()
                        if self.active(candidate):continue
                        current=candidate.stat()
                        if ((current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns)!=signature or
                                (self.publication_probes is not None and current.st_ctime_ns!=info.st_ctime_ns)):
                            self.probe_failures.pop(candidate,None)
                            continue
                        require_mount()
                        try:published=publish_closed_segment(self.staging,self.archive,slug,candidate,expected=signature)
                        except (OSError,ValueError) as error:
                            try:
                                current=candidate.stat()
                                if (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns)!=signature:continue
                            except OSError:continue
                            failed(slug,candidate,signature,publish_failure,error)
                            continue
                        if on_published is not None:
                            try:on_published(published,signature,inspection)
                            except Exception as error:
                                # Publication already succeeded. The normal indexer
                                # will reconcile this file; do not stop recording.
                                logging.error('Immediate RTSP index failed: %s',type(error).__name__)
                    self.probe_failures.pop(candidate,None)
                    self.publish_failures.pop(candidate,None)
                    # An old staged segment does not prove that the restarted
                    # process is working. Clear only after its own live session
                    # has produced and published a verified segment.
                    current_process=self.running.get(slug)
                    parts=candidate.relative_to(self.staging).parts
                    if current_process and len(parts)==6 and parts[1]==current_process.session and current_process.process.poll() is None:
                        anomaly=recording_quality.publication_anomaly(candidate.name,signature[3],inspection,now=now,segment_seconds=current_process.segment_seconds)
                        if anomaly is None:
                            current_process.last_segment_at=self.monotonic()
                            current_process.timestamp_failures=0
                            self.process_failures.discard(slug)
                            self.failures[slug]=0
                        else:
                            current_process.timestamp_failures+=1
                            if current_process.timestamp_failures==1:
                                logging.warning('Recording timestamp overrun: camera=%s container=%.3fs wall=%.3fs; original retained',slug,anomaly['container'],anomaly['wall'])
                            if current_process.timestamp_failures>=2 and current_process.stopping_at is None:
                                self.timestamp_retry.add(slug)
                                if anomaly['audio_tail']:self.audio_modes[slug]='aac'
                                self.process_failures.add(slug)
                                logging.warning('Restarting recorder after repeated timestamp overruns: camera=%s',slug)
                                try:current_process.process.terminate()
                                except ProcessLookupError:pass
                                current_process.stopping_at=now
                    streams=inspection.get('streams') if isinstance(inspection,dict) else None
                    audio=any(item.get('codec_type')=='audio' for item in streams) if isinstance(streams,list) and all(isinstance(item,dict) for item in streams) else None
                    observe_segment(slug,candidate,signature,True,audio)
                    if slug in cameras and isinstance(streams,list) and all(isinstance(item,dict) for item in streams):
                        has_audio=any(item.get('codec_type')=='audio' for item in streams)
                        prior=self.audio_observations.get(slug)
                        if prior is None or info.st_mtime_ns>=prior[0]:self.audio_observations[slug]=(info.st_mtime_ns,has_audio)
                except ArchiveLockUnavailable as error:
                    failed(slug,candidate,signature,publish_failure,error)
                    continue
                except ArchivePublicationBusy:
                    watchdog_blocked.add(slug)
                    if publish_failure:mark_blocked(slug,candidate)
                    defer(slug,candidate,signature,'archive lock busy')
                    continue
                except ActivityUnavailable as error:
                    if previous:corrupt.add(slug)
                    if publish_failure:mark_blocked(slug,candidate)
                    if not isinstance(error,ActivityPathUnavailable):helper_failed=str(error)
                    defer(slug,candidate,signature,str(error))
                    continue
                except (OSError,ValueError,MediaError):
                    # Invalid/incomplete files are retained for diagnosis/recovery.
                    continue
        self.publication_deferrals=waiting
        self.publication_log_at={slug:at for slug,at in self.publication_log_at.items() if slug in staged}
        for candidate in unseen:
            self.probe_failures.pop(candidate,None);self.publish_failures.pop(candidate,None)
        # RTSP read timeouts do not catch streams that remain connected but
        # never deliver a usable video segment (for example audio-only traffic).
        # Use monotonic time and restart only the affected recorder. A known
        # storage/publication failure must not trigger pointless recorder restarts.
        for slug,state in self.running.items():
            if (slug not in cameras or slug in watchdog_blocked or helper_failed is not None or state.stopping_at is not None
                or state.process.poll() is not None or state.last_segment_at is None):
                continue
            if self.monotonic()-state.last_segment_at >= max(self.segment_watchdog_seconds, state.segment_seconds+120 if state.segment_seconds>300 else 0):
                self.process_failures.add(slug)
                try:state.process.terminate()
                except ProcessLookupError:pass
                state.stopping_at=now
        self.corrupt_cameras=corrupt
        self.blocked_cameras=blocked
        self.notification_blocked_cameras=alert_blocked
        if self.monotonic()>=self.next_staging_cleanup:
            self.next_staging_cleanup=self.monotonic()+3600
            require_mount()
            try:
                staging_cleanup.prune(self.staging,{(slug,state.session) for slug,state in self.running.items()},now=now)
            except (OSError,fd_mount.MountUnavailable):
                # Cleanup is optional and must not interrupt ongoing recording.
                pass

    def stop_all(self) -> None:
        """Terminate recorders together and use a shared bounded deadline."""
        if self.publication_probes is not None:self.publication_probes.invalidate()
        states=list(self.running.values())
        for state in states:
            if state.process.poll() is None:
                try:state.process.terminate()
                except ProcessLookupError:pass
        deadline=time.monotonic()+10
        for state in states:
            if state.process.poll() is not None:continue
            try:state.process.wait(timeout=max(0,deadline-time.monotonic()))
            except subprocess.TimeoutExpired:break
            except ProcessLookupError:pass
        # A blocked process must not extend the grace period for every camera.
        for state in states:
            if state.process.poll() is None:
                try:state.process.kill()
                except ProcessLookupError:pass
        deadline=time.monotonic()+5
        for state in states:
            try:state.process.wait(timeout=max(0,deadline-time.monotonic()))
            except ProcessLookupError:pass
            except subprocess.TimeoutExpired as exc:
                # Keep references and let systemd terminate the service group.
                raise RuntimeError('recording process did not stop') from exc
        self.running.clear()

    def close(self):
        if self.publication_probes is not None:self.publication_probes.close()

    @contextlib.contextmanager
    def shared_archive_lock(self):
        if self.archive_lock is None:
            yield
            return
        # Treat permissions/I/O errors opening or locking the coordination
        # files as real publication faults, not temporary lock contention.
        with contextlib.ExitStack() as locks:
            try:
                fd=os.open(self.archive_lock,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
                locks.callback(os.close,fd)
                gate=os.open(publication_gate(self.archive_lock),os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
                try:
                    deadline=time.monotonic()+PUBLICATION_LOCK_WAIT_SECONDS
                    try:fcntl.flock(gate,fcntl.LOCK_SH|fcntl.LOCK_NB)
                    except BlockingIOError as error:raise ArchivePublicationBusy() from error
                    # Give the current deletion a bounded chance to finish.
                    # No new rotation can acquire the exclusive archive lock
                    # while the publisher holds the intent gate.
                    while True:
                        try:fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB);break
                        except BlockingIOError as error:
                            remaining=deadline-time.monotonic()
                            if remaining<=0:raise ArchivePublicationBusy() from error
                            time.sleep(min(0.02,remaining))
                finally:os.close(gate)
            except ArchivePublicationBusy:raise
            except OSError as error:raise ArchiveLockUnavailable(str(error)) from error
            yield
