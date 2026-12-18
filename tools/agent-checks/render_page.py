#!/usr/bin/env python3
"""Write the admin page to a file, for the browser check to measure.

Two modes:

  served   the page this panel actually serves - log in and fetch /admin
    python3 tools/agent-checks/render_page.py --env /home/sixm/dash/.env \
            --port 8095 --out /tmp/agent-check/served.html

  old      the page a build WITHOUT some settings would show: render locally
           with those names removed from known_panel_fields()
    python3 tools/agent-checks/render_page.py --simulate-strip \
            cops,max_wanted,nameplates,anticheat,hide_cash \
            --out /tmp/agent-check/old.html

The second is a simulation of an older build's field set, not a second
instance: it exercises the same knownField()/known_panel_fields() path the
real page uses. Nothing here writes to server.toml or restarts anything.
"""
import argparse
import http.cookiejar
import os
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


def known_count(html):
    m = re.search(r"const KNOWN_FIELDS = (\[.*?\]|null);", html)
    if not m:
        return None
    return m.group(1).count('"') // 2 if m.group(1) != "null" else None


def served(env_path, port, host, out):
    env = envof(env_path)
    port = port or env.get("SIXM_LISTEN_PORT", "8095")
    base = "http://%s:%s" % (host, port)
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    user, pw = env.get("SIXM_ADMIN_USER", ""), env.get("SIXM_ADMIN_PASSWORD", "")
    if user and pw:
        data = urllib.parse.urlencode({"user": user, "password": pw}).encode()
        opener.open(base + "/admin/login", data=data, timeout=30).read()
    with opener.open(base + "/admin", timeout=30) as r:
        html = r.read().decode("utf-8", "replace")
    if "sign" in html[:4000].lower() and "password" in html[:4000].lower() \
            and "b195" not in html:
        print("warning: got the sign-in page, not the panel - check the .env account")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(html)
    print("served %s -> %s (%d bytes, %s known fields)"
          % (base + "/admin", out, len(html), known_count(html)))
    return 0


def old(strip_csv, out):
    here = os.path.dirname(os.path.abspath(__file__))
    dash = os.path.dirname(os.path.dirname(here))
    sys.path.insert(0, dash)
    import sixm_dash as d                                   # noqa: E402

    strip = {n.strip() for n in strip_csv.split(",") if n.strip()}
    real = d.known_panel_fields() or []
    missing = strip - set(real)
    if missing:
        print("note: not in this build's panel fields anyway: %s" % ", ".join(sorted(missing)))
    d.known_panel_fields = lambda: [n for n in real if n not in strip]
    page = d.render_page(d.ADMIN_HTML, user="agent-check", role="admin")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    print("simulated old build (%s stripped) -> %s (%d bytes, %s known fields)"
          % (len(strip), out, len(page), known_count(page)))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=None)
    ap.add_argument("--port", default=None)
    ap.add_argument("--host", default="10.10.0.4")
    ap.add_argument("--simulate-strip", default=None,
                    help="comma list of panel field names to hide, locally")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    if a.simulate_strip:
        return old(a.simulate_strip, a.out)
    if not a.env:
        ap.error("--env is required unless --simulate-strip is given")
    return served(a.env, a.port, a.host, a.out)


if __name__ == "__main__":
    sys.exit(main())
