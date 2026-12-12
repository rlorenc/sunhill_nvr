"""Bounded, oldest-first candidate reads; the filesystem is still authoritative."""
from datetime import datetime, timezone
from heapq import merge
from itertools import groupby
from pathlib import Path
import errno
import os
from .files import open_confined
from .fd_mount import MountBoundary
import time
from zoneinfo import ZoneInfo
from .rotation import recording_info, list_recordings
from .timeline import utc_candidates
from .pending_index import relative_path

PAGE = 64


def _rows(db, camera, column):
    # The existing (camera, UTC timestamp) index also contains the InnoDB
    # primary key. Use (timestamp, id) for keyset paging; sort only ties by
    # path in Python, rather than requesting a filesort of camera history.
    condition = 'utc_second IS NULL' if column == 'utc_first' else 'utc_second IS NOT NULL AND utc_first IS NOT NULL'
    cursor = None
    while True:
        params = [camera]
        keyset = ''
        if cursor is not None:
            keyset = f' AND ({column}>? OR ({column}=? AND id>?))'
            params.extend((cursor[0], cursor[0], cursor[1]))
        rows = db.execute(f'SELECT {column},id,relative_path FROM recordings WHERE camera=? AND {condition} AND {column} IS NOT NULL{keyset} ORDER BY {column},id LIMIT ?', (*params, PAGE)).fetchall()
        if not rows:
            return
        for stamp, rid, path in rows:
            if cursor is not None and (stamp, rid) <= cursor:
                raise RuntimeError('rotation candidate cursor did not advance')
            cursor = (stamp, rid)
            instant = datetime.fromisoformat(stamp)
            if instant.tzinfo is None or instant.astimezone(timezone.utc).isoformat() != stamp or instant.microsecond:
                raise ValueError('noncanonical UTC rotation candidate')
            yield stamp, path
        if len(rows) < PAGE:
            return


def _stream(db, camera, column):
    for stamp, rows in groupby(_rows(db,camera,column),key=lambda row:row[0]):
        # Preserve the original tie-break by relative path, including across
        # SQL page boundaries and the two possible legacy DST instants.
        for path in sorted(row[1] for row in rows):
            yield stamp,path


def candidates(db, root: Path, timezone_name, *, now=None):
    """Use index rows as hints, not permission to delete. Legacy unknown times,
    unindexed files, and inconsistent rows are handled by the fallback scan.
    """
    now = time.time() if now is None else now
    zone = ZoneInfo(timezone_name)
    slugs = [r[0] for r in db.execute('SELECT DISTINCT camera FROM recordings').fetchall()]
    try:
        streams = [_stream(db, slug, col) for slug in slugs for col in ('utc_first', 'utc_second')]
        for stamp, relative in merge(*streams):
            relative_path(relative)
            # The index may refer to a removed disk, a symlink or a nested
            # mount. Reject unsafe paths before they enter the deletion loop.
            try:
                fd, info = open_confined(root, relative)
            except (FileNotFoundError, MountBoundary, ValueError):
                continue
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    continue
                raise
            try:
                rec = recording_info(root, root / relative, strict=True)
                if rec is None or (rec.device,rec.inode,rec.size,rec.mtime_ns,rec.ctime_ns)!=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns) or now - rec.mtime_ns / 1e9 < 900:
                    continue
            finally:
                os.close(fd)
            times = (rec.utc_timestamp,) if rec.utc_timestamp is not None else utc_candidates(rec.timestamp, zone)
            if not times or times[-1].isoformat() != stamp:
                raise ValueError('rotation candidate time differs from filename')
            yield rec
    except (ValueError, TypeError, OverflowError):
        # Index anomalies are not permission to guess the ordering.
        import logging
        logging.warning('Indexed rotation candidates inconsistent; using filesystem fallback')
    # Reached only if the caller still needs space after exhausting the index
    # or a time inconsistency was detected. Already removed files are absent.
    yield from list_recordings(root, now=now, timezone_name=timezone_name)
