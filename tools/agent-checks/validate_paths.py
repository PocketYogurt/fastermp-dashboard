#!/usr/bin/env python3
"""Prove bad values are refused before anything is written. No restart.

    python3 tools/agent-checks/validate_paths.py --env /home/sixm/dash/.env --port 8095

These are the safe lanes of the settings form: an out-of-range number, a
select value that is not one of its options, a value that is not true/false,
and a field the panel does not know. Each must come back ok=false with an
error, and the save counter (`config_seq`) must not move - a refused save
never writes server.toml and never restarts the game server.

Only fields this build has are tried; the list comes from the page's own
KNOWN_FIELDS, so the same script is meaningful on any build.
"""
import argparse
import http.cookiejar
import json
import re
import sys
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
    ap.add_argument("--env", required=True)
    ap.add_argument("--port", default=None)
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

    def post(path, payload):
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    user, pw = env.get("SIXM_ADMIN_USER", ""), env.get("SIXM_ADMIN_PASSWORD", "")
    if not (user and pw):
        print("this .env has no admin account - nothing to test (customer instance)")
        return 2
    opener.open(base + "/admin/login", timeout=30,
                data=urllib.parse.urlencode({"user": user, "password": pw}).encode()).read()

    page = opener.open(base + "/admin", timeout=30).read().decode("utf-8", "replace")
    m = re.search(r"const KNOWN_FIELDS = (\[.*?\]|null);", page)
    known = set(re.findall(r'"([a-z_0-9]+)"', m.group(1))) if m and m.group(1) != "null" else set()

    seq0 = get("/api/admin/config").get("seq")

    cases = [("max_wanted", "7", "number out of range"),
             ("max_wanted", "abc", "not a number"),
             ("anticheat", "ban", "not one of the options"),
             ("cops", "maybe", "not true/false"),
             ("name", "", "empty name"),
             ("nosuchfield", "x", "a field the panel does not know")]

    failed = 0
    tried = 0
    for field, value, why in cases:
        if field != "nosuchfield" and known and field not in known:
            print("skip   %-12s %-6r  (this build has no such setting)" % (field, value))
            continue
        tried += 1
        j = post("/api/admin/action", {"action": "save_details", "args": [{field: value}]})
        ok, err = j.get("ok"), j.get("error") or ""
        good = (ok is False and bool(err))
        print("%s  %-12s %-6r  %-26s -> %s"
              % ("PASS" if good else "FAIL", field, value, why,
                 err[:70] if err else "(accepted!)"))
        if not good:
            failed += 1

    seq1 = get("/api/admin/config").get("seq")
    moved = seq1 != seq0
    print("%s  config_seq %s -> %s  %s"
          % ("FAIL" if moved else "PASS", seq0, seq1,
             "a refused save moved the counter" if moved else "nothing was written"))
    return 1 if (failed or moved) else 0


if __name__ == "__main__":
    sys.exit(main())
