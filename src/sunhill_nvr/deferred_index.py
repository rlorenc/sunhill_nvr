"""Bounded, asynchronous fast path for already published recordings.

The published MP4 is the durable source of truth. Independent thread-owned
sessions replay camera-disjoint pages of durable hints. Shared archive and
per-camera locks preserve the global reconciliation contract. The sequence
reservation commits separately before the recording batch.
"""
from __future__ import annotations
import contextlib
import logging
import threading
from . import database, retention, workers, pending_index


def camera_partitions(pending, parallelism):
    """Keep a camera on one worker within each bounded window.

    Marker names are path hashes, so naive interleaving sends the same camera
    to multiple workers and needlessly contends on its InnoDB lock. Read the
    small hint for routing only; replay reopens and validates it. Invalid or
    vanished hints stay eligible for the existing recovery path.
    """
    if not pending:return []
    groups={}
    for entry in pending:
        try:camera=pending_index.read(entry)[0].split('/',1)[0];key=('camera',camera)
        except (OSError,ValueError,TypeError,KeyError):key=('invalid',str(entry))
        groups.setdefault(key,[]).append(entry)
    queues=[[] for _ in range(min(parallelism,len(groups)))]
    for key,items in sorted(groups.items(),key=lambda item:(-len(item[1]),item[0])):
        min(queues,key=len).extend(items)
    return [queue for queue in queues if queue]


class DeferredIndex:
    def __init__(self, config, *, capacity=256, parallelism=2):
        if type(capacity) is not int or capacity<1 or type(parallelism) is not int or not 1<=parallelism<=4:
            raise ValueError('invalid deferred index limits')
        self.config = config
        self.capacity = capacity
        self.parallelism = parallelism
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._run, name='recorder-index', daemon=True)
        self.thread.start()

    def submit(self, path, signature, inspection):
        try:pending_index.remember(self.config,path,signature,inspection)
        except (OSError,ValueError,TypeError,KeyError):
            logging.exception('Cannot persist pending index hint; archive scan will reconcile')
        self.wake.set()

    def _partition(self, pending):
        cfg=self.config
        try:
            with contextlib.closing(database.open_db(database.target(cfg),250)) as db:
                for offset in range(0,len(pending),16):
                    if self.stop.is_set() or not workers.writes_permitted():break
                    try:pending_index.replay_batch(cfg,db,pending[offset:offset+16])
                    except retention.RetentionBusy:
                        # Other pages remain independent. Hints are durable;
                        # an unsuccessfully committed page is never acked.
                        continue
        except (*database.DB_ERRORS,):
            logging.warning('Durable RTSP index database deferred',exc_info=True)
        except Exception:
            logging.exception('Durable RTSP index recovery deferred')

    def _run(self):
        cfg=self.config
        cursor=0
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if workers.writes_permitted():
                    pending=pending_index.entries(cfg)
                    if pending:
                        # Bounded rotating windows avoid starving later hints
                        # when an invalid entry persists at the start.
                        start=cursor%len(pending)
                        window=(pending[start:]+pending[:start])[:self.capacity]
                        cursor=(start+len(window))%len(pending)
                        partitions=camera_partitions(window,self.parallelism)
                        threads=[threading.Thread(target=self._partition,args=(part,),name=f'recorder-index-{i}',daemon=True) for i,part in enumerate(partitions)]
                        for thread in threads:thread.start()
                        for thread in threads:
                            while thread.is_alive() and not self.stop.is_set():thread.join(timeout=0.2)
            except Exception:
                logging.exception('Durable RTSP index recovery deferred')
            self.wake.wait(5)

    def close(self):
        self.stop.set()
        self.wake.set()
        # Do not delay termination of the recorder for a database outage.
        self.thread.join(timeout=0.5)
