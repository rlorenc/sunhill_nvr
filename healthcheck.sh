#!/bin/bash
set -euo pipefail
if (( $# != 0 )); then
    printf '%s\n' 'Uruchom bez argumentów: bash healthcheck.sh' >&2
    exit 2
fi
export PYTHONDONTWRITEBYTECODE=1
base="$(cd -- "$(dirname -- "$0")" && pwd)"
if [[ -f "$base/src/sunhill_nvr/system_audit.py" ]]; then
    export PYTHONPATH="$base/src"
elif [[ -f /opt/sunhill-nvr/current/app/sunhill_nvr/system_audit.py ]]; then
    export PYTHONPATH=/opt/sunhill-nvr/current/app
else
    printf '%s\n' 'FAIL: Brak modułu diagnostycznego Sunhill NVR. Uruchom skrypt z kompletnej paczki lub po instalacji NVR 3.0.17 lub nowszego.' >&2
    exit 2
fi
exec /usr/bin/python3 -m sunhill_nvr.system_audit --deep-db --probe-streams
