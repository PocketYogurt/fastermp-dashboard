#!/usr/bin/env python3
"""Ask the SixM server for the listing it advertises (what the F8 browser shows).

The server answers a UDP "sixm-near?1 *" on one of ports 30111-30118 with
"sixm-near!1 {json}". That is the honest way to confirm that a name or
description is live: it is the entry a player's server browser receives.
"""
import json
import socket
import sys

ASK = b"sixm-near?1 *"
found = False

for port in range(30111, 30119):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.0)
    try:
        s.sendto(ASK, ("127.0.0.1", port))
        data, _ = s.recvfrom(4096)
    except (socket.timeout, OSError):
        continue
    finally:
        s.close()

    text = data.decode("utf-8", "replace")
    if not text.startswith("sixm-near!1 "):
        continue
    entry = json.loads(text[len("sixm-near!1 "):])
    print("port %d answered; listing:" % port)
    for k in ("name", "description", "tags", "max_players", "port", "version"):
        if k in entry:
            print("   %-12s %r" % (k, entry[k]))
    found = True
    break

if not found:
    print("no answer on 30111-30118")
    sys.exit(1)
