"""Cross-process handoff from alarm admission to one physical unlink."""
import contextlib
import json
import logging
from pathlib import Path
import time
import threading

from . import retention, sql_dialect as sql

KEY = 'retention:alarm'
PAUSE = 300


def gates(lock):
    return lock.with_name(lock.name+'.alarm-waiters'), lock.with_name(lock.name+'.unlink')


@contextlib.contextmanager
def admission(lock, timeout=1.5):
    """Announce priority first. All applicants can enter together."""
    waiting, unlink = gates(lock)
    started = time.monotonic()
    with contextlib.ExitStack() as stack:
        for gate in (waiting, unlink):
            while True:
                try:
                    stack.enter_context(retention.shared_archive_lock(gate))
                    break
                except retention.RetentionBusy:
                    if time.monotonic()-started >= timeout:
                        raise
                    time.sleep(.005)
        yield round((time.monotonic()-started)*1000, 1)


@contextlib.contextmanager
def deletion(lock):
    """Never queue behind an alarm. Release the waiter probe before unlink."""
    waiting, unlink = gates(lock)
    with retention.exclusive_worker_lock(unlink):
        with retention.exclusive_worker_lock(waiting):
            pass
        yield


@contextlib.contextmanager
def final_check(lock, db):
    # A dying admission process can drop flock while MariaDB is still
    # completing COMMIT. Fence that transaction on its last written row.
    # No writer takes a file gate after writing this row.
    with deletion(lock), contextlib.ExitStack() as stack:
        if not db.in_transaction:
            stack.enter_context(db)
            db.begin()
        db.execute('SELECT value FROM system_settings WHERE `key`=? LOCK IN SHARE MODE', (KEY,)).fetchone()
        yield


def clocks():
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    return boot, time.clock_gettime(time.CLOCK_BOOTTIME), time.time()


def read(db):
    row = next(iter(db.execute('SELECT value FROM system_settings WHERE `key`=?', (KEY,))), None)
    return json.loads(row[0]) if row else None


def remaining(state, clock):
    if not state:
        return 0
    boot, ticks, wall = clock
    delta = state['until_tick']-ticks if state['boot']==boot else state['until']-wall
    return min(PAUSE, max(0, delta))


def paused(db):
    state = read(db)
    return bool(state and remaining(state, clocks()))


def preparation_stop(db, stop):
    """Probe threads can only observe cancellation. SQL stays on its owner."""
    owner = threading.get_ident()
    cancelled = threading.Event()
    def check():
        if stop() or cancelled.is_set():
            return True
        if threading.get_ident()==owner and paused(db):
            cancelled.set()
        return cancelled.is_set()
    return check


def extend(db):
    # Caller holds the backup domain through commit. An identical event never
    # reaches this function. CLOCK_BOOTTIME includes suspend but ignores NTP.
    clock = clocks()
    boot, ticks, wall = clock
    previous = read(db)
    duration = PAUSE
    state = dict(boot=boot, until_tick=ticks+duration, until=wall+duration)
    sql.settings_set(db, KEY, json.dumps(state))
    return 'extended' if remaining(previous, clock) else 'started', state['until']


def refresh(db):
    """Called by retention. Rebase once on reboot, clear once on expiry."""
    state = read(db)
    if not state:
        return False
    clock = clocks()
    if state['boot']==clock[0] and remaining(state, clock):
        return True
    with db:
        sql.begin_write(db, 'backup')
        state = read(db)
        clock = clocks()
        if not state:
            return False
        left = remaining(state, clock)
        if left:
            if state['boot']!=clock[0]:
                state.update(boot=clock[0], until_tick=clock[1]+left, until=clock[2]+left)
                sql.settings_set(db, KEY, json.dumps(state))
            return True
        db.execute('DELETE FROM system_settings WHERE `key`=?', (KEY,))
    logging.info('Alarm retention resumed')
    return False


def summary(db):
    state = read(db)
    left = remaining(state, clocks()) if state else 0
    return dict(paused=bool(left), remaining_seconds=round(left, 1),
                resume_at=int(time.time()+left) if left else None)
