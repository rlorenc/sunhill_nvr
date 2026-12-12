"""Cross-process admission for auxiliary jobs using short, local flock slots.

The state directory is already shared and writable by both Sunhill services.
The OS releases all slots on exit; no stale DB lease or PID cleanup is needed.
Never take these locks while holding a database write transaction.
"""
from __future__ import annotations
import contextlib
import fcntl
import os
import stat

SLOTS=4


def _open(path):
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_uid!=os.geteuid() or info.st_mode&0o077:
            raise ValueError('unsafe auxiliary slot file')
        return fd
    except BaseException:
        os.close(fd);raise


def capacity(budget):
    # Keep one dedicated backup slot if exports are admitted. On a single CPU,
    # one backup + one export remain possible as in 3.0.12; kernel weights apply.
    return min(SLOTS,max(budget.backup,2 if budget.export else 1))


@contextlib.contextmanager
def acquire(state, kind, requested, maximum):
    if kind not in ('backup','export') or type(requested) is not int or type(maximum) is not int or not 1<=requested<=SLOTS or not 1<=maximum<=SLOTS:
        raise ValueError('invalid auxiliary admission')
    with contextlib.ExitStack() as held:
        # Serializes only slot selection, never an actual transfer/encoder.
        gate=_open(state/'auxiliary-admission.lock')
        available=[];busy=0
        try:
            fcntl.flock(gate,fcntl.LOCK_EX)
            with contextlib.ExitStack() as opened:
                for index in range(SLOTS):
                    fd=_open(state/f'auxiliary-slot-{index}.lock');opened.callback(os.close,fd)
                    try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    except BlockingIOError:busy+=1;continue
                    available.append((index,fd))
                chosen=[]
                # Slot zero is reserved for backup. If a budget has shrunk
                # while exports run, backup can still use that one slot.
                for index,fd in available:
                    if len(chosen)>=requested:break
                    if kind=='export' and index==0:continue
                    if busy+len(chosen)>=maximum and not (kind=='backup' and index==0):continue
                    # dup holds the same flock even after opened closes its FD.
                    duplicate=os.dup(fd);held.callback(os.close,duplicate);chosen.append(index)
        finally:os.close(gate)
        yield len(chosen)
