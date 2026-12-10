"""Bounded, asynchronous fast path for already published recordings.

The published MP4 is the durable source of truth. The existing independent
index worker reconciles the archive after failures or process restarts. This
queue is an acceleration only: it never owns or deletes a recording.
"""
from __future__ import annotations
import contextlib
import logging
import queue
import sqlite3
import threading
from . import archive, database, retention, workers, pending_index


class DeferredIndex:
    def __init__(self, config, *, capacity=256):
        self.config = config
        self.items = queue.Queue(maxsize=capacity)
        self.stop = threading.Event()
        self.durable = database.is_mariadb_target(database.target(config))
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self._run, name='recorder-index', daemon=True)
        self.thread.start()

    def submit(self, path, signature, inspection):
        if self.durable:
            try:pending_index.remember(self.config,path,signature,inspection)
            except (OSError,ValueError,TypeError,KeyError):
                logging.exception('Cannot persist pending index hint; archive scan will reconcile')
            self.wake.set()
            return
        try:
            self.items.put_nowait((path, signature, inspection))
        except queue.Full:
            # Files already exist in the archive; the independent scan will
            # reconcile them. Never block the supervisor on the queue.
            logging.warning('Immediate RTSP index queue full; archive scan will reconcile')

    def _run(self):
        cfg = self.config
        if self.durable:
            self._run_durable();return
        while not self.stop.is_set():
            try:
                item = self.items.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                if self.stop.is_set() or not workers.writes_permitted():
                    continue
                with contextlib.closing(database.open_db(database.target(cfg),250)) as db:
                    if not database.is_mariadb_target(database.target(cfg)):db.execute('PRAGMA busy_timeout=250')
                    guard = workers.storage_guard(db, cfg.archive)
                    with retention.index_write_guard(cfg.archive_lock):
                        if workers.writes_permitted():
                            archive.index_published(db, cfg.archive, item[0], cfg.timezone,
                                                    item[1], item[2], mount_check=guard)
            except (retention.RetentionBusy, *database.DB_ERRORS) as error:
                logging.warning('Immediate RTSP index deferred: %s', error)
            except Exception:
                logging.exception('Immediate RTSP index failed; archive scan will reconcile')
            finally:
                self.items.task_done()

    def _run_durable(self):
        cfg=self.config
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if workers.writes_permitted():
                    pending=pending_index.entries(cfg)
                    if pending:
                        with contextlib.closing(database.open_db(database.target(cfg),250)) as db:
                            for entry in pending:
                                if self.stop.is_set() or not workers.writes_permitted():break
                                try:pending_index.replay(cfg,db,entry)
                                except FileNotFoundError:continue
                                except retention.RetentionBusy:raise
                                except (ValueError,OSError,RuntimeError) as error:
                                    if isinstance(error,database.DB_ERRORS):raise
                                    logging.warning('Pending index hint not replayed: %s (%s)',entry.name,type(error).__name__)
            except (retention.RetentionBusy,*database.DB_ERRORS) as error:
                logging.warning('Durable RTSP index deferred: %s',type(error).__name__)
            except Exception:
                logging.exception('Durable RTSP index recovery deferred')
            self.wake.wait(5)

    def close(self):
        self.stop.set()
        self.wake.set()
        # Do not delay termination of the recorder for a database outage.
        self.thread.join(timeout=0.5)
