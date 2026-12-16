#!/bin/bash
# Keep exactly ONE long-lived `docker attach` on the FasterMP server's console.
#
# WHY: the server reads console commands from stdin on a thread started once at
# boot. When the attach's stdin reaches EOF that thread ends, the server sets its
# `console` flag false and NEVER reads the console again for the rest of that run
# - the only way back is restarting the container. So attaching per query is not
# possible: one attach has to stay open for the whole lifetime of the container,
# and every consumer (the dashboard) goes through the FIFO instead.
#
# Recovery: if the attach ends while the SAME container run is still going, our
# own EOF has just killed the console, so the container is restarted to get it
# back. If the container was restarted by something else (an update, a manual
# restart) StartedAt changes and we simply re-attach to the fresh one.
#
# Settings from the .env beside this repo (read as plain text, not sourced):
#   SIXM_APP_DIR    where console.in / console.out live   [default /home/sixm]
#   SIXM_CONTAINER  the server's docker container name    [default sixm-server]
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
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
C="${SIXM_CONTAINER:-$(envval SIXM_CONTAINER sixm-server)}"
IN="$APP/console.in"
OUT="$APP/console.out"

mkdir -p "$APP"
touch "$OUT"

while true; do
  BEFORE="$(docker inspect -f '{{.State.StartedAt}}' "$C" 2>/dev/null || true)"

  # A stale FIFO would block writers forever; recreate one per attach.
  rm -f "$IN"
  mkfifo "$IN"
  exec 9<>"$IN"          # keep the write end open so attach never sees EOF

  script -qec "docker attach --sig-proxy=false $C" /dev/null \
    < "$IN" >> "$OUT" 2>&1

  exec 9<&-

  sleep 3
  AFTER="$(docker inspect -f '{{.State.StartedAt}}' "$C" 2>/dev/null || true)"
  RUNNING="$(docker inspect -f '{{.State.Running}}' "$C" 2>/dev/null || true)"

  if [ "$RUNNING" != "true" ]; then
    echo "$(date -Is) container not running; waiting for it to come back"
    sleep 5
  elif [ "$BEFORE" != "$AFTER" ]; then
    echo "$(date -Is) container was restarted (StartedAt changed); re-attaching"
  else
    echo "$(date -Is) attach ended on the same container run - console is now dead, restarting $C"
    docker restart -t 15 "$C" >/dev/null 2>&1
    sleep 8
  fi
done
