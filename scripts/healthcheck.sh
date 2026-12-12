#!/bin/bash
set -euo pipefail
exec /bin/bash "$(cd -- "$(dirname -- "$0")/.." && pwd)/healthcheck.sh" "$@"
