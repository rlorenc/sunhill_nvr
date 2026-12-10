"""Bounded HTTP concurrency based on configured camera inventory."""
from __future__ import annotations
import contextlib
import json
import os
import sqlite3
import stat
import tempfile
import subprocess
import logging
from pathlib import Path
from urllib.parse import quote
from . import database

MARKER = Path('/run/sunhill-web/capacity.json')
DEFAULT_MAX = 32
MEDIA_MARKER = Path('/run/sunhill-media/capacity.json')
MEDIA_MAX = 64


def thread_count(cameras: int, maximum: int = DEFAULT_MAX, *, media: bool = False) -> int:
    if type(cameras) is not int or cameras < 0 or type(maximum) is not int or not 4 <= maximum <= 128:
        raise ValueError('invalid web capacity')
    return min(maximum, 4 + cameras * (2 if media else 1))


def inventory(path: Path) -> int:
    uri = 'file:' + quote(str(path), safe='/') + '?mode=ro'
    with contextlib.closing(database.open_readonly(path,timeout=5)) as db:
        return db.execute('SELECT count(*) FROM cameras').fetchone()[0]


def publish(threads: int, maximum: int, marker: Path = MARKER) -> None:
    fd,name=tempfile.mkstemp(prefix='.capacity-',dir=marker.parent)
    temporary=Path(name)
    try:
        with os.fdopen(fd,'w',encoding='ascii') as handle:
            json.dump({'threads': threads, 'maximum': maximum}, handle)
        temporary.replace(marker)
    finally:
        temporary.unlink(missing_ok=True)


def reconcile(db, *, marker: Path = MARKER, run=subprocess.run, media: bool = False) -> bool:
    """Ask systemd for graceful HUP only when the effective capacity changes.

    The marker is unprivileged input: never follow links or read unbounded data.
    It cannot select the command or service, only suppress/request this reload.
    """
    try:
        fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):return False
            raw = handle.read(257)
        if len(raw) > 256:return False
        state = json.loads(raw)
        if not isinstance(state, dict):return False
        desired = thread_count(db.execute('SELECT count(*) FROM cameras').fetchone()[0], state['maximum'], media=media)
        if type(state['threads']) is not int or desired == state['threads']:return False
        result = run(['/usr/bin/systemctl', 'reload', 'sunhill-media.service' if media else 'sunhill-web.service'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=10)
        return result.returncode == 0
    except (OSError, ValueError, KeyError, TypeError, *database.DB_ERRORS, subprocess.SubprocessError):
        logging.debug('Web capacity reconciliation unavailable')
        return False
