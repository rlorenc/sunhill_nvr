"""Root-approved ordinary CLI update with an atomic recovery code refresh.

The candidate is loaded from a manifest-verified private staging tree, never
from an in-place replacement of the currently executing recovery package.
"""
from __future__ import annotations
import argparse
import fcntl
import os
from pathlib import Path
from . import upgrade_admin as admin
from .release import ReleaseError, stage_unsigned_tar
from .upgrade_transaction import _current_version, _version_key, activate
from .recovery_migration import migrate


def apply(adapter, archive, *, root=admin.ROOT, versions=admin.VERSIONS, current=admin.CURRENT):
    fd=os.open(adapter.state/'manager.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        old=_current_version(versions,current)
        admin.trusted_file(archive)
        staged=stage_unsigned_tar(archive,versions,reuse_existing=True)
        if _version_key(staged.name)<=_version_key(old):raise ReleaseError('release is not newer than the installed version')
        from . import __version__
        if staged.name!=__version__:raise ReleaseError('candidate recovery version mismatch')
        adapter._runtime()
        previous=migrate(adapter,root,versions,current,admin.PUBLIC_KEY,archive,None,prepare_next=True)
        print('Recovery refreshed to '+staged.name+'; previous tree: '+str(previous),flush=True)
        # No supersede flag: an unfinished transaction is never bypassed.
        activate(versions,current,adapter.state,staged.name,adapter.operations())
    finally:os.close(fd)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('archive',type=Path)
    args=parser.parse_args();apply(admin.context(),args.archive)
    return 0

if __name__=='__main__':raise SystemExit(main())
