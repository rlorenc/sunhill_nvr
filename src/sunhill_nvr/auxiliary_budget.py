"""Lightweight admission control for auxiliary jobs; no sampling database or disk scans."""
from __future__ import annotations
from dataclasses import dataclass
import os
from pathlib import Path
from .storage import space_for

@dataclass(frozen=True)
class Pressure:
    cpus: int
    load: float
    memory_fraction: float | None
    io_wait: float | None

@dataclass(frozen=True)
class Budget:
    backup: int
    export: int


def sample() -> Pressure:
    try:cpus=max(1,len(os.sched_getaffinity(0)))
    except (AttributeError,OSError):cpus=max(1,os.cpu_count() or 1)
    try:load=os.getloadavg()[0]/cpus
    except (AttributeError,OSError):load=1.0
    memory=None;io=None
    try:
        fields={line.split(':',1)[0]:int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith(('MemTotal:','MemAvailable:'))}
        memory=fields['MemAvailable']/fields['MemTotal']
    except (OSError,ValueError,KeyError,ZeroDivisionError):pass
    try:
        line=next(line for line in Path('/proc/pressure/io').read_text().splitlines() if line.startswith('some '))
        io=float(next(part.split('=')[1] for part in line.split() if part.startswith('avg10=')))
    except (OSError,ValueError,StopIteration,IndexError):pass
    return Pressure(cpus,load,memory,io)


def calculate(free: int, minimum: int, buffer: int, pressure: Pressure) -> Budget:
    """Reserve comes from live panel settings. Technical concurrency ceilings
    bound resources; they are not byte or recording-count limits.
    Backup retains one slot under pressure to release protected originals.
    Exports (which consume local disk) wait below the configured minimum.
    Missing telemetry permits conservative operation, never extra parallelism.
    """
    headroom=free-minimum
    severe=pressure.load>=1 or (pressure.memory_fraction is not None and pressure.memory_fraction<.10) or (pressure.io_wait is not None and pressure.io_wait>=20)
    moderate=severe or pressure.load>=.65 or pressure.memory_fraction is None or pressure.memory_fraction<.20 or pressure.io_wait is None or pressure.io_wait>=8
    reserve_low=buffer>0 and headroom<buffer/2
    if headroom<=0 or severe:return Budget(1,0)
    if reserve_low or moderate:return Budget(min(2,max(1,pressure.cpus)),1)
    return Budget(min(4,max(1,pressure.cpus)),2 if pressure.cpus>=4 else 1)


def current(config,db) -> Budget:
    from .workers import storage_limits
    minimum,buffer=storage_limits(db,config)
    try:free=space_for(config.archive).free_for_service
    except OSError:return Budget(1,0)
    return calculate(free,minimum,buffer,sample())


def historical_workers(pressure: Pressure) -> int:
    """Reserve capacity for live recording and priority rotation. Missing PSI
    or RAM telemetry never enables extra workers. Re-evaluate each dispatch."""
    if (pressure.cpus<4 or pressure.load>=.65 or pressure.memory_fraction is None
            or pressure.memory_fraction<.20 or pressure.io_wait is None or pressure.io_wait>=8):return 1
    if pressure.cpus>=8 and pressure.load<.35 and pressure.memory_fraction>=.30 and pressure.io_wait<3:return 3
    return 2
