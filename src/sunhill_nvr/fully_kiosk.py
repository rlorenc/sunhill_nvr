"""Bounded Fully Kiosk snapshot input; a single encoder is owned by go2rtc.

The private database stores a typed source URI. Only a slug and configuration
fingerprint enter the process command line; credentials never enter argv.
"""
from __future__ import annotations

import contextlib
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


class SourceError(ValueError):
    pass


def _integer(value, minimum, maximum):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,5}', value):
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        raise SourceError('Nieprawidłowy port lub FPS Fully Kiosk.')
    return value


def build(ip, password, port=2323, fps=5):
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


def fetch_jpeg(source, *, connection=http.client.HTTPConnection):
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


def probe(source):
    jpeg = fetch_jpeg(source)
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
            '-g', str(fps * 2), '-keyint_min', str(fps), '-sc_threshold', '0', '-crf', '25',
            '-mpegts_flags', '+resend_headers', '-muxdelay', '0', '-muxpreload', '0', '-f', 'mpegts', 'pipe:1']


def encode(source, *, output=None, fetch=fetch_jpeg, stop=lambda: False, max_frames=None):
    """Poll once per interval, never catch up in bursts or repeat old frames.

    FFmpeg timestamps actual arrivals; a failed fetch closes the source rather
    than pretending to record a frozen image. The ordinary recorder reconnects.
    """
    _, _, _, fps = parse(source)
    process = subprocess.Popen(encoder_command(fps), stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL, bufsize=0)
    count = 0
    try:
        while not stop() and (max_frames is None or count < max_frames):
            start = time.monotonic()
            jpeg = fetch(source)
            if stop():
                break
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
        with contextlib.suppress(OSError):
            process.stdin.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    if process.returncode:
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
