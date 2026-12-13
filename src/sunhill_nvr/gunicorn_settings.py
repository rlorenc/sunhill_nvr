"""Gunicorn reads this file again on HUP; do not use a cached Python module."""
import os
from pathlib import Path
from sunhill_nvr.config import load
from sunhill_nvr import web_capacity, database

media = os.environ.get('SUNHILL_WEB_ROLE') == 'media'
workers = 1 if media else 2
bind = '127.0.0.1:8089' if media else '127.0.0.1:8088'
worker_class = 'gthread'
# Gunicorn 25.1+ adds a control socket incompatible with our read-only sandbox.
from gunicorn.config import KNOWN_SETTINGS
if any(setting.name == 'control_socket_disable' for setting in KNOWN_SETTINGS):
    control_socket_disable = True
maximum = int(os.environ.get('SUNHILL_MEDIA_MAX_THREADS' if media else 'SUNHILL_WEB_MAX_THREADS', str(web_capacity.MEDIA_MAX if media else web_capacity.DEFAULT_MAX)))
_instance = load(Path(os.environ.get('SUNHILL_CONFIG', '/opt/sunhill-nvr/config/config.json')))
threads = web_capacity.thread_count(web_capacity.inventory(database.target(_instance)), maximum, media=media)


def _publish(server):
    web_capacity.publish(server.cfg.threads, maximum, web_capacity.MEDIA_MARKER if media else web_capacity.MARKER)


def on_ready(server):
    _publish(server)


def on_reload(server):
    _publish(server)
