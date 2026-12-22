"""Durable deletion intents stored in the existing MariaDB settings namespace.

Persist before unlink. An intent does not authorize metadata deletion: retry
only under the archive/index guard, with the original storage directory and
verified absence of the file. The index removal and cleanup are idempotent.
"""
import hashlib
import json
import logging
import math
import os
import time
from . import metadata_retention, retention, sql_dialect as sql
from .files import open_confined
from .pending_index import relative_path

PREFIX = 'rotation-metadata:'
PAGE = 64
SCOPE_CURSOR = "rotation-scoped-cursor-3_0_14"


def storage_token(root, marker):
    # mount IDs can change across reboot; preserve device and directory inode.
    return [str(root), marker.device, marker.inode]


def remember(db, root, marker, relative):
    relative_path(relative)
    row = db.execute('SELECT id,camera,utc_first,utc_second,duration FROM recordings WHERE relative_path=?', (relative,)).fetchone()
    if row is None:
        raise RuntimeError('rotation candidate lost index before unlink')
    rid, slug, first, second, duration = row
    scope = metadata_retention.intervals([(first, second, duration)])
    if not scope:
        # Do not authorize deletion with uncertain timing. Full verified scan
        # retains the existing conservative reconciliation semantics.
        return
    due = max(0, math.ceil(scope[-1][1] / 1000) + metadata_retention.PUBLISH_GRACE)
    key = PREFIX + f'{due:020d}:' + hashlib.sha256(f'{rid}:{relative}'.encode()).hexdigest()
    value = json.dumps([storage_token(root, marker), relative, rid, slug, first, second, duration], separators=(',', ':'), allow_nan=False)
    with db:
        sql.settings_set(db, key, value)


def _ack(db, key, value):
    with db:
        db.execute('DELETE FROM system_settings WHERE `key`=? AND value=?', (key, value))


def drain(db, root, marker, *, guard, lock, now=None, budget=3.0, monotonic=time.monotonic, allow_metadata=True, scope_proof=None, suspended=lambda:False):
    """Retry due intents even when no rotation is necessary. A busy archive
    keeps its intents; a new recording at the same path cancels the old intent.
    Budget applies between intents and SQL batches, not to video retention.
    """
    if not allow_metadata and scope_proof is None:return 0  # Preserve intents until verified coverage.
    now = time.time() if now is None else now
    deadline = monotonic() + budget
    lower = PREFIX
    upper = PREFIX + f'{max(0, int(now)):020d}:~'
    completed = 0
    scoped = not allow_metadata
    if scoped:
        row=db.execute('SELECT value FROM system_settings WHERE `key`=?',(SCOPE_CURSOR,)).fetchone()
        try:
            token,saved=json.loads(row[0]) if row else (None,None)
            if token==storage_token(root,marker) and isinstance(saved,str) and PREFIX<saved<=upper:lower=saved
        except (ValueError,TypeError):pass
    def finish(cursor):
        if scoped:
            with db:sql.settings_set(db,SCOPE_CURSOR,json.dumps([storage_token(root,marker),cursor],separators=(',',':')))
        return completed
    while monotonic() < deadline:
        rows = db.execute('SELECT `key`,value FROM system_settings WHERE `key`>? AND `key`<=? ORDER BY `key` LIMIT ?', (lower, upper, PAGE)).fetchall()
        if not rows:
            return finish(PREFIX)
        for key, value in rows:
            if monotonic() >= deadline or suspended():
                return finish(lower)
            lower = key
            try:
                storage, relative, rid, slug, first, second, duration = json.loads(value)
                relative_path(relative)
                if storage != storage_token(root, marker):
                    # No authorization to act on a different archive. Full
                    # reconciliation on the current disk is independent.
                    continue
                if relative.split('/')[0] != slug or type(rid) is not int:
                    raise ValueError('invalid rotation metadata intent')
                spans = metadata_retention.intervals([(first, second, duration)])
                if not spans or spans[-1][1] > (now - metadata_retention.PUBLISH_GRACE) * 1000:
                    continue
                with lock():
                    if not guard():
                        raise RuntimeError('archive changed before rotation metadata retry')
                    try:
                        fd, _ = open_confined(root, relative)
                    except FileNotFoundError:
                        current = db.execute('SELECT id,camera,utc_first,utc_second,duration FROM recordings WHERE relative_path=?', (relative,)).fetchone()
                        if current is not None:
                            # Crash after unlink but before removal of its index.
                            # A changed/recreated entry is not ours to remove.
                            if tuple(current) != (rid, slug, first, second, duration):
                                _ack(db, key, value); completed += 1; continue
                            with db:
                                if not guard():raise RuntimeError('archive changed before index cleanup')
                                db.execute('DELETE FROM recordings WHERE id=? AND relative_path=?', (rid, relative))
                        if not allow_metadata and not scope_proof(slug,spans,lambda:monotonic()>=deadline or suspended()):
                            continue  # Keep durable intent, never delete from incomplete coverage.
                        metadata_retention.reconcile(db, guard=guard, removed=[(slug, first, second, duration)], camera=slug, now=now, batch_size=metadata_retention.ROTATION_DELETE_BATCH, should_stop=lambda:monotonic()>=deadline or suspended())
                    else:
                        os.close(fd)
                        # Crash before unlink, or a replacement appeared. A
                        # subsequent verified rotation creates a new intent.
                    if not guard():raise RuntimeError('archive changed before metadata acknowledgement')
                    _ack(db, key, value)
                    completed += 1
            except (retention.RetentionBusy, metadata_retention.ReconcileDeferred):
                return finish(lower)
            except (ValueError, TypeError, OverflowError) as error:
                logging.warning('Invalid durable rotation metadata intent: %s (%s)', key, type(error).__name__)
        if len(rows) < PAGE:
            return finish(PREFIX)
    return finish(lower)
