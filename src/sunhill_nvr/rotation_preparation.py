"""Bounded priority index work spanning retention ticks, not deletion authority."""
from __future__ import annotations
import contextlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from . import database, priority_index, workers


class RotationPreparation:
    """One speculative page, one independently owned DB session.

    Never wait on it in a normal retention cycle. Fresh physical candidates and
    all ordinary deletion guards are still mandatory. Emergency rotation can
    use its existing synchronous verification instead of waiting for a future.
    """
    def __init__(self):
        self._stop=threading.Event()
        self._pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='rotation-preparation')
        self._future=None

    def poll(self):
        if self._future is None or not self._future.done():return False
        future,self._future=self._future,None
        try:future.result()
        except Exception as exc:
            logging.warning('Rotation preparation deferred: %s',type(exc).__name__)
        return True

    def request(self,config,marker,page):
        self.poll()
        if self._stop.is_set() or self._future is not None or not page:return False
        snapshot=tuple(page)
        if len(snapshot)>16:raise ValueError('invalid rotation preparation page')
        self._future=self._pool.submit(self._prepare,config,marker,snapshot)
        return True

    def _prepare(self,config,marker,page):
        if self._stop.is_set() or not workers.rotation_permitted():return 0
        with contextlib.closing(database.open_db(database.target(config))) as db:
            check=workers.storage_guard(db,config.archive)
            from . import alarm_retention
            def stop():return self._stop.is_set() or not workers.rotation_permitted()
            def guard():return not stop() and check() and workers.identify(config.archive)==marker
            if not guard() or alarm_retention.paused(db):return 0
            # prefetch pins each file, checks its current fingerprint/activity,
            # and commits only through the ordinary index mutation guard.
            return priority_index.prefetch(config,db,page,guard=guard,activity=workers.detector(config,'archive'),should_stop=alarm_retention.preparation_stop(db,stop))

    def close(self):
        self._stop.set()
        self._pool.shutdown(wait=True,cancel_futures=True)
        self.poll()

    def __enter__(self):return self
    def __exit__(self,*_):self.close()
