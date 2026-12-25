#!/bin/sh
# ALIS | Reza Safarzadeh Fallahhesar | helloalis.com
set -eu
cd -- "$(dirname -- "$0")"
if ! command -v python3 >/dev/null 2>&1 || ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3,10))'; then
  printf '%s\n' 'Python 3.10 or newer is required. Install it from https://www.python.org/downloads/ and reopen this launcher.'
  printf '%s' 'Press Enter to close: '; read _answer || true
  exit 1
fi
exec python3 agent_control.py "$@"
