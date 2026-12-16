#!/usr/bin/env python3
"""Ask every FasterMP server on this host for the listing it advertises.

The server answers a UDP "sixm-near?1 *" with "sixm-near!1 {json}". That is
the honest way to confirm that a name or description is live: it is the entry
a player's server browser (F8) receives. /api/status only shows what the
dashboard read back from server.toml.

The near ports are a shared pool, 30111-30118 (crates/larp-net/src/nearby.rs,
PORTS): a server takes the first FREE one when it starts, so the port an
instance answers on is not fixed - it depends on what else is running. With
two servers up the second one answers one port later than it would alone.
This therefore scans the whole pool and prints every answer, each identified
by the game port carried in the listing itself (30120, 30121, ...).

    near-probe.py             every server that answers
    near-probe.py 30121       only the instance whose game port is 30121
    near-probe.py --json      the same, machine-readable

Exit status is 1 when nothing (or nothing matching) answered.
"""
import json
import socket
import sys

NEAR_PORTS = range(30111, 30119)      # the pool, from nearby.rs PORTS
ASK = b"sixm-near?1 *"
PREFIX = "sixm-near!1 "
FIELDS = ("name", "description", "tags", "max_players", "players",
          "version", "fingerprint")


def ask(port):
    """One near port -> its listing dict, or None if nobody answered."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.6)
    try:
        s.sendto(ASK, ("127.0.0.1", port))
        data, _ = s.recvfrom(4096)
    except (socket.timeout, OSError):
        return None
    finally:
        s.close()
    text = data.decode("utf-8", "replace")
    if not text.startswith(PREFIX):
        return None
    try:
        return json.loads(text[len(PREFIX):])
    except ValueError:
        return None


def main(argv):
    as_json = "--json" in argv
    rest = [a for a in argv if a != "--json"]
    if len(rest) > 1 or (rest and not rest[0].isdigit()):
        print("usage: near-probe.py [game-port] [--json]", file=sys.stderr)
        return 2
    want = int(rest[0]) if rest else None

    found = []
    for port in NEAR_PORTS:
        entry = ask(port)
        if entry is None:
            continue
        if want is not None and entry.get("port") != want:
            continue
        found.append(dict(entry, near_port=port))

    if as_json:
        print(json.dumps(found, indent=1))
    else:
        for e in found:
            print("near %d -> game %s" % (e["near_port"], e.get("port")))
            for k in FIELDS:
                if k in e:
                    print("   %-12s %r" % (k, e[k]))
        if not found:
            print("no answer on %d-%d%s" % (
                NEAR_PORTS.start, NEAR_PORTS.stop - 1,
                "" if want is None else " for game port %d" % want),
                file=sys.stderr)
    return 0 if found else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
