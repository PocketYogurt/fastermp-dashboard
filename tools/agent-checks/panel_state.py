#!/usr/bin/env python3
"""Print one panel's state through its own API. Read-only, no restart.

    python3 tools/agent-checks/panel_state.py --env /home/sixm/dash/.env --port 8095
    python3 tools/agent-checks/panel_state.py --env .../demo/dash/.env   # port from .env

What it shows: the build and whether the game server is up (public
/api/status), then - when the .env has an admin account - the update state,
the upgrade route and the resources the 195 release cares about.

Sign-in is the panel's own form POST: fields `user` and `password`, which
sets a session cookie. HTTP basic auth is read-only and is not used here.
"""
import argparse
import http.cookiejar
import json
import sys
import time
import urllib.parse
import urllib.request


def envof(path):
    env = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True, help="path to the instance's dash/.env")
    ap.add_argument("--port", default=None, help="panel port (default: SIXM_LISTEN_PORT)")
    ap.add_argument("--host", default="10.10.0.4")
    a = ap.parse_args()

    env = envof(a.env)
    port = a.port or env.get("SIXM_LISTEN_PORT", "8095")
    base = "http://%s:%s" % (a.host, port)
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def get(path):
        with opener.open(base + path, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    st = get("/api/status")
    print("panel      %s  build %s  online %s  players %s  console %ss ago"
          % (base, st.get("build"), st.get("online"), st.get("player_count"),
             st.get("console_seen_ago")))

    user, pw = env.get("SIXM_ADMIN_USER", ""), env.get("SIXM_ADMIN_PASSWORD", "")
    if not (user and pw):
        print("no admin account in this .env - public state only (that is the")
        print("first-run state of a customer instance; do not create one)")
        return 0

    data = urllib.parse.urlencode({"user": user, "password": pw}).encode()
    try:
        opener.open(base + "/admin/login", data=data, timeout=30).read()
    except Exception as exc:                      # report, do not crash
        print("login failed: %s" % exc)
        return 1

    # a check started by the request may still be in flight: the answer then
    # carries checking=True and no commits. Wait it out rather than print None.
    up = get("/api/admin/update?refresh=1")
    for _ in range(12):
        if not up.get("checking"):
            break
        time.sleep(1)
        up = get("/api/admin/update")
    route = up.get("route") or {}
    after = up.get("after") or {}
    print("update     installed %s build %s -> latest %s build %s  available=%s  channel=%s"
          % (up.get("installed_commit"), up.get("installed_build"),
             up.get("latest_commit"), up.get("latest_build"),
             up.get("available"), up.get("channel")))
    print("route      needed=%s %s -> %s  needs_review=%s  scripts=%s"
          % (route.get("needed"), route.get("from_build"), route.get("to_build"),
             route.get("needs_review"), route.get("scripts") or []))
    if after:
        print("after      to_build=%s dropped=%s handled=%s"
              % (after.get("to_build"), after.get("dropped"), after.get("handled")))

    res = get("/api/admin/resources")
    want = ("garage", "jobs", "progress", "online", "radio", "traffic-cleanup")
    rows = [r for r in res.get("resources", []) if r["name"] in want]
    print("resources  %s in %s" % (res.get("total"), res.get("dir")))
    for r in rows:
        print("             %-16s running=%s autostart=%s"
              % (r["name"], r.get("running"), r.get("autostart")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
