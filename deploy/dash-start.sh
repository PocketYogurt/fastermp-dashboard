#!/bin/bash
# Start everything the dashboard needs, detached and idempotent.
#
# Two processes:
#   console-supervisor.sh  the single long-lived docker attach (see its header -
#                          attaching per query would kill the console for good)
#   sixm_dash.py           the status page, the admin panel and the API
#
# Run it from cron @reboot, from the systemd units in deploy/, or by hand.
# Run it twice and nothing happens the second time.
#
# Settings come from the .env beside this repo (SIXM_APP_DIR, SIXM_CONTAINER,
# SIXM_DASH_PY, SIXM_PYTHON). Only those few keys are read here, and read as
# plain text - the .env is NOT sourced, so a password with a $ or a quote in it
# cannot be mangled by the shell.
set -u

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# the directory this script was called from, before symlinks are resolved - the
# supervisor may have been started through that path (a symlink at the instance
# root) rather than the resolved one, and both have to count as "ours"
CALLED="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || true)"
ENVFILE="$HERE/../.env"

envval() {  # key, default - plain first match in .env, no shell expansion
  local key="$1" def="${2:-}" line
  [ -f "$ENVFILE" ] || { printf '%s' "$def"; return; }
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$ENVFILE" 2>/dev/null | tail -1)"
  [ -n "$line" ] || { printf '%s' "$def"; return; }
  line="${line#*=}"
  line="${line%$'\r'}"
  line="${line%\"}"; line="${line#\"}"
  line="${line%\'}"; line="${line#\'}"
  printf '%s' "$line"
}

APP="${SIXM_APP_DIR:-$(envval SIXM_APP_DIR /home/sixm)}"
DASH="${SIXM_DASH_PY:-$(envval SIXM_DASH_PY "$(cd "$HERE/.." && pwd)/sixm_dash.py")}"
SUP="$HERE/console-supervisor.sh"
PY="${SIXM_PYTHON:-$(command -v python3 || echo /usr/bin/python3)}"

# The guards are this instance's own script paths, never a bare file name: on a
# host running two FasterMP instances, `pgrep -f sixm_dash\.py` matches the OTHER
# instance's process and this one is silently never started.
ere() {  # a literal path, escaped for pgrep -f (which takes an ERE)
  printf '%s' "$1" | sed 's/[][\\.^$*+?(){}|]/\\&/g'
}

SUPERVISOR_PAT="$(ere "$SUP")"
if [ -n "$CALLED" ] && [ "$CALLED" != "$HERE" ]; then
  SUPERVISOR_PAT="$SUPERVISOR_PAT|$(ere "$CALLED/console-supervisor.sh")"
fi

start_one() {  # name, pattern, command...
  local name="$1" pat="$2"; shift 2
  if pgrep -f "$pat" >/dev/null 2>&1; then
    echo "$name already running"
    return 0
  fi
  setsid nohup "$@" >> "$APP/$name.log" 2>&1 < /dev/null &
  sleep 1
  if pgrep -f "$pat" >/dev/null 2>&1; then
    echo "$name STARTED"
  else
    echo "$name FAILED - see $APP/$name.log" >&2
    return 1
  fi
}

start_one console-supervisor "$SUPERVISOR_PAT" /bin/bash "$SUP"
start_one dash "$(ere "$DASH")" "$PY" "$DASH"

exit 0
