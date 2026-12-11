"""Unprivileged, backend-specific snapshots for the upgrade coordinator."""
from __future__ import annotations

import argparse
from pathlib import Path
from . import mariadb_snapshot,recorder_control
from .config import load


def backup(config, destination: Path) -> None:
    mariadb_snapshot.backup(config,destination)


def restore(config, source: Path, *, invalidate_sessions: bool=False) -> None:
    recorder_control.remove_cache(config)
    mariadb_snapshot.restore(config,source,invalidate_sessions=invalidate_sessions)


def main(argv=None) -> int:
    parser=argparse.ArgumentParser(prog='sunhill-upgrade-database')
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('command',choices=('backup','restore','restore-retained'))
    parser.add_argument('file',type=Path)
    args=parser.parse_args(argv);config=load(args.config)
    if args.command=='backup':backup(config,args.file)
    else:restore(config,args.file,invalidate_sessions=args.command=='restore-retained')
    return 0


if __name__=='__main__':raise SystemExit(main())
