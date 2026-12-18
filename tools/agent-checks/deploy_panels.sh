#!/bin/bash
# Deploy this dashboard to every instance on the host, then check each one.
#
#   bash tools/agent-checks/deploy_panels.sh
#
# What it does, per instance: refuse a checkout with tracked edits, pull the
# newest commit, kill the running sixm_dash.py, start it again through the
# instance's own dash-start.sh, and finally ask /api/status.
#
# It restarts PANELS only - never a game server, so nobody is dropped. The
# panel reads sixm_dash.py at start, so a pull without this restart changes
# nothing on the running panel.
set -u

HOST=10.10.0.4
roots=()
for d in /home/sixm /home/sixm/instances/*; do
  [ -f "$d/dash/sixm_dash.py" ] && roots+=("$d")
done

dirty=0
for r in "${roots[@]}"; do
  if [ -n "$(git -C "$r/dash" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    echo "DIRTY  $r/dash - commit or stash first"
    dirty=1
  fi
done
[ "$dirty" = 1 ] && { echo "nothing done"; exit 1; }

for r in "${roots[@]}"; do
  name=$(basename "$r")
  printf '%-9s ' "$name"
  git -C "$r/dash" pull -q 2>&1 | tail -1
  printf '%-9s ' ""
  git -C "$r/dash" log --oneline -1
done

for r in "${roots[@]}"; do
  for pid in $(pgrep -f "^/usr/bin/python3 $r/dash/sixm_dash.py" 2>/dev/null); do
    kill "$pid" 2>/dev/null
  done
done
sleep 3
for r in "${roots[@]}"; do
  printf '%-9s ' "$(basename "$r")"
  bash "$r/dash-start.sh" 2>&1 | tail -1
done

sleep 8
echo
fail=0
for r in "${roots[@]}"; do
  name=$(basename "$r")
  port=$(grep -E '^SIXM_LISTEN_PORT=' "$r/dash/.env" 2>/dev/null | cut -d= -f2)
  code=$(curl -s -o /dev/null -w '%{http_code}' "http://$HOST:${port}/api/status")
  build=$(curl -s "http://$HOST:${port}/api/status" | sed -n 's/.*"build": *\([0-9]*\).*/\1/p' | head -1)
  printf '%-9s port %-5s status %s build %s\n' "$name" "$port" "$code" "$build"
  [ "$code" = 200 ] || fail=1
done
echo
echo "dash processes: $(pgrep -f 'sixm_das[h].py' | wc -l)  supervisors: $(pgrep -f 'console-superviso[r]' | wc -l)"
exit "$fail"
