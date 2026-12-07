"""Bounded Fully Kiosk snapshot input; a single encoder is owned by go2rtc.

The private database stores a typed source URI. Only a slug and configuration
fingerprint enter the process command line; credentials never enter argv.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import tempfile
import hashlib
import http.client
import ipaddress
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

SCHEME = 'fullykiosk'
FPS = (1, 2, 3, 5, 10)
NETWORKS = tuple(map(ipaddress.ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')))
MAX_JPEG = 4 * 1024 * 1024
COOLDOWN = 30.0
LOCK_TIMEOUT = 3.0
DEFAULT_FPS = 1


class SourceError(ValueError):
    pass


def _integer(value, minimum, maximum):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,5}', value):
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise SourceError('Nieprawidłowy port lub FPS Fully Kiosk.')
    return value


def build(ip, password, port=2323, fps=DEFAULT_FPS):
    try:
        if not isinstance(ip, str):
            raise ValueError()
        addr = ipaddress.IPv4Address(ip)
        if not any(addr in net for net in NETWORKS) or addr.packed[-1] in (0, 255):
            raise ValueError()
    except ValueError:
        raise SourceError('Podaj prywatny adres IPv4 tabletu.') from None
    port = _integer(port, 1, 65535)
    fps = _integer(fps, 1, 10)
    if fps not in FPS:
        raise SourceError('Nieprawidłowa liczba FPS Fully Kiosk.')
    if not isinstance(password, str) or not 1 <= len(password) <= 512 or any(ord(c) < 32 or ord(c) == 127 for c in password):
        raise SourceError('Podaj hasło Remote Admin Fully Kiosk.')
    try:
        return f'{SCHEME}://{addr}:{port}/?' + urlencode({'password': password, 'fps': fps})
    except UnicodeError:
        raise SourceError('Nieprawidłowe hasło Fully Kiosk.') from None


def is_source(value):
    return isinstance(value, str) and value.startswith(SCHEME + ':')


def parse(value):
    try:
        if not is_source(value) or len(value) > 8192:
            raise ValueError()
        p = urlsplit(value)
        q = parse_qs(p.query, strict_parsing=True, keep_blank_values=True, max_num_fields=2)
        if set(q) != {'password', 'fps'} or any(len(v) != 1 for v in q.values()) or p.fragment or p.path != '/' or p.username is not None or p.password is not None:
            raise ValueError()
        if build(p.hostname, q['password'][0], p.port, q['fps'][0]) != value:
            raise ValueError()
        return p.hostname, p.port, q['password'][0], int(q['fps'][0])
    except (ValueError, TypeError, UnicodeError):
        raise SourceError('Nieprawidłowa konfiguracja Fully Kiosk.') from None


def public(value):
    ip, port, _, fps = parse(value)
    return {'ip': ip, 'port': port, 'fps': fps, 'password_configured': True}


def fingerprint(value):
    parse(value)
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def gateway_source(slug, value):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', slug):
        raise ValueError('invalid camera')
    return f'exec:/usr/bin/python3 -m sunhill_nvr.fully_kiosk {slug} {fingerprint(value)}#killsignal=15#killtimeout=6'


def _request_jpeg(source, *, connection=http.client.HTTPConnection):
    ip, port, password, _ = parse(source)
    conn = connection(ip, port, timeout=3)
    try:
        # Never follow redirects, never use a proxy, never include the URI in errors.
        conn.request('GET', '/?' + urlencode({'cmd': 'getCamshot', 'password': password}), headers={'Accept': 'image/jpeg', 'Cache-Control': 'no-cache', 'Connection': 'close'})
        response = conn.getresponse()
        if response.status != 200 or response.getheader('Content-Type', '').split(';', 1)[0].strip().lower() not in ('image/jpeg', 'image/jpg'):
            raise SourceError('Fully Kiosk nie zwrócił JPEG. Sprawdź Remote Admin, hasło i Camshot.')
        length = response.getheader('Content-Length')
        if length is not None and (not length.isdecimal() or not 4 <= int(length) <= MAX_JPEG):
            raise SourceError('Nieprawidłowy rozmiar zdjęcia Fully Kiosk.')
        data = response.read(MAX_JPEG + 1)
        if (length is not None and len(data) != int(length)) or not 4 <= len(data) <= MAX_JPEG or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
            raise SourceError('Nieprawidłowe zdjęcie Fully Kiosk.')
        return data
    except (OSError, http.client.HTTPException):
        raise SourceError('Nie można pobrać obrazu Fully Kiosk.') from None
    finally:
        conn.close()



def _state_dir():
    from .config import load
    return load(Path(os.environ['SUNHILL_CONFIG'])).database.parent / 'fully-kiosk-poll'


def _boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def _save_state(path, state):
    # Separate lock inode: replacing the state must never replace the lock.
    fd, name = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(state, f, separators=(',', ':'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def _lower(fps):
    return max((n for n in FPS if n < fps), default=1)


def _read_state(path, boot, now, fps):
    initial = dict(boot=boot, requested=fps, cap=max(FPS), last_at=0.0, next_at=0.0, cooldown=0.0, active=False)
    try:
        with path.open() as f:
            state = json.load(f)
        if (state['requested'] not in FPS or state['cap'] not in FPS or
                type(state['active']) is not bool or
                any(type(state[k]) not in (int, float) or not math.isfinite(state[k]) or state[k] < 0 for k in ('last_at','next_at','cooldown'))):
            raise ValueError()
        if state['boot'] != boot or state['active']:
            # Unclean termination (including SIGKILL) could leave an HTTP
            # request executing remotely. Quarantine before another request.
            state = dict(initial, requested=state['requested'], cap=_lower(min(state['requested'],state['cap'])), cooldown=now+COOLDOWN)
            _save_state(path, state)
        return state
    except FileNotFoundError:
        return initial
    except (ValueError, KeyError, TypeError):
        state = dict(initial, cap=1, cooldown=now+COOLDOWN)
        _save_state(path, state)
        return state


@contextlib.contextmanager
def _poll_lock(ip, state_dir, clock, sleep):
    directory = Path(state_dir) if state_dir is not None else _state_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / (ip + '.lock')).open('a+b') as lock:
        deadline = clock() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() >= deadline:
                    raise SourceError('Fully Kiosk: inne pobieranie jest w toku.') from None
                sleep(min(0.05, max(0, deadline-clock())))
        yield directory / (ip + '.json')


def reset_rate(source, *, state_dir=None, clock=time.monotonic, sleep=time.sleep):
    """Explicit administrator FPS edit; does not issue HTTP or clear cooldown."""
    ip, _, _, fps = parse(source)
    with _poll_lock(ip, state_dir, clock, sleep) as path:
        state = _read_state(path, _boot_id(), clock(), fps)
        state.update(cap=fps)
        _save_state(path, state)


def fetch_jpeg(source, *, connection=http.client.HTTPConnection, state_dir=None,
               probe_only=False, clock=time.monotonic, sleep=time.sleep):
    """One request at a time per tablet IP, across processes and probes.

    State uses a monotonic clock scoped to the current Linux boot. An in-flight
    marker survives a killed producer. No request can bypass an active cooldown.
    Only an explicit administrator FPS edit raises a reduced cap; aliases and
    reconnects cannot reset it. The next interval starts after the last response.
    """
    ip, _, _, fps = parse(source)
    with _poll_lock(ip, state_dir, clock, sleep) as path:
        state = _read_state(path, _boot_id(), clock(), fps)
        if clock() < state['cooldown']:
            raise SourceError('Fully Kiosk: przerwa ochronna po błędzie pobierania.')
        effective = min(fps, state['cap'], 1 if probe_only else fps)
        delay = max(state['next_at'], state['last_at']+1/effective) - clock()
        if delay > 0:
            sleep(delay)
        state.update(active=True, requested=min(fps,state['cap']))
        _save_state(path, state)
        try:
            data = _request_jpeg(source, connection=connection)
        except BaseException:
            # Do not hide signals; the state also protects against SIGKILL.
            state.update(active=False, cap=_lower(min(fps, state['cap'])), cooldown=clock()+COOLDOWN)
            _save_state(path, state)
            print(f'Fully Kiosk: błąd pobierania; limit {state["cap"]} FPS; przerwa {COOLDOWN:.0f} s.', file=sys.stderr)
            raise
        now = clock()
        state.update(active=False, cooldown=0.0, last_at=now, next_at=now+1/effective)
        _save_state(path, state)
        return data

def probe(source, *, state_dir=None):
    jpeg = fetch_jpeg(source, state_dir=state_dir, probe_only=True)
    try:
        result = subprocess.run(['/usr/bin/ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-f', 'image2pipe', '-c:v', 'mjpeg', '-i', 'pipe:0', '-frames:v', '1', '-abort_on', 'empty_output', '-f', 'null', '-'], input=jpeg, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        if result.returncode:
            raise SourceError('Nie można zdekodować zdjęcia Fully Kiosk.')
    except (OSError, subprocess.SubprocessError):
        raise SourceError('Nie można zdekodować zdjęcia Fully Kiosk.') from None


def encoder_command(fps):
    return ['/usr/bin/ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
            '-f', 'image2pipe', '-framerate', str(fps), '-use_wallclock_as_timestamps', '1',
            '-probesize', '32', '-analyzeduration', '0', '-c:v', 'mjpeg', '-threads', '1', '-i', 'pipe:0',
            '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p', '-fps_mode', 'vfr',
            '-an', '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency', '-threads', '1',
            '-g', str(fps * 2), '-keyint_min', '1', '-sc_threshold', '0',
            '-force_key_frames', 'expr:gte(t,n_forced*2)', '-crf', '25',
            '-mpegts_flags', '+resend_headers', '-muxdelay', '0', '-muxpreload', '0', '-f', 'mpegts', 'pipe:1']


def encode(source, *, output=None, fetch=fetch_jpeg, stop=lambda: False, max_frames=None):
    """Poll once per interval, never catch up in bursts or repeat old frames.

    FFmpeg timestamps actual arrivals; a failed fetch closes the source rather
    than pretending to record a frozen image. The persisted guard controls
    reconnect attempts across producer restarts.
    """
    _, _, _, fps = parse(source)
    process = None
    count = 0
    try:
        while not stop() and (max_frames is None or count < max_frames):
            start = time.monotonic()
            jpeg = fetch(source)
            if stop():
                break
            if process is None:
                process = subprocess.Popen(encoder_command(fps), stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL, bufsize=0)
            view = memoryview(jpeg)
            while view:
                n = process.stdin.write(view)
                if not n:
                    raise BrokenPipeError()
                view = view[n:]
            count += 1
            delay = 1 / fps - (time.monotonic() - start)
            if delay > 0 and not stop() and (max_frames is None or count < max_frames):
                time.sleep(delay)
    finally:
        if process is not None:
            with contextlib.suppress(OSError):
                process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    if process is not None and process.returncode:
        raise SourceError('Kodowanie Fully Kiosk zakończyło się błędem.')
    return count


def load_source(slug, expected):
    from .config import load
    cfg = load(Path(os.environ['SUNHILL_CONFIG']))
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', slug) or not re.fullmatch(r'[a-f0-9]{64}', expected):
        raise SourceError('Nieprawidłowe źródło Fully Kiosk.')
    with contextlib.closing(sqlite3.connect(cfg.database.as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
        row = db.execute('SELECT d.main_url FROM camera_details d JOIN cameras c ON c.id=d.camera_id WHERE c.slug=? AND c.enabled=1', (slug,)).fetchone()
    if not row or fingerprint(row[0]) != expected:
        raise SourceError('Konfiguracja Fully Kiosk nie jest aktualna.')
    return row[0]


def main():
    stopping = False
    def stop(_signal, _frame):
        nonlocal stopping
        stopping = True
        # Interrupt a blocked pipe write or network request; finally reaps encoder.
        raise InterruptedError()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        if len(sys.argv) != 3:
            raise SourceError('Nieprawidłowe źródło Fully Kiosk.')
        encode(load_source(*sys.argv[1:]), stop=lambda: stopping)
    except (SourceError, OSError, sqlite3.Error, KeyError, ValueError):
        if not stopping:
            print('Fully Kiosk: źródło niedostępne lub zmienione.', file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
