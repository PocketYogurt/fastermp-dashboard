#!/usr/bin/env python3
"""
FasterMP dashboard - a public status page plus an admin control panel.

Where the data comes from
------------------------
sixm-server has no HTTP interface. Its only live interface is its console:
it reads lines from stdin and prints replies. `docker attach` is how that is
reached, and a detached attach is FATAL to the console (stdin EOF makes the
server stop reading it for the rest of the run), so this service never attaches.

Instead console-supervisor.sh holds exactly one attach open on a FIFO, and this
service writes commands into the FIFO and reads replies from the log the
supervisor appends to. One writer, one reader, no extra attaches.

Endpoints
---------
  GET  /                     public status page
  GET  /api/status           public JSON: name, uptime, players, join info
  GET  /logo                 the logo set in the panel (404 if none)
  GET  /health               liveness
  GET  /admin                admin panel (HTTP basic auth, see below)
  POST /api/admin/action     run a console command (HTTP basic auth)
  GET/POST /api/admin/branding   panel logo, links and title (HTTP basic auth)
  GET  /api/admin/host       host + container utilisation (HTTP basic auth)
  GET  /api/admin/chat       the game's chat, as the console printed it
  GET  /api/admin/console    the console output (tail), POST to send a command
  GET  /api/admin/console/search   search the whole console log
  GET  /api/admin/moderation bans, whitelist and invitations (from the console)
  GET/POST /api/admin/restarts  the daily restart schedule
  GET/POST /api/admin/history   player visits, playtime, notes (SQLite)
  GET/POST /api/admin/users  accounts and roles (admin only)
  GET/POST /api/admin/backups    snapshots of the server data directory
  GET/POST /api/admin/appearance  accent colour, text size and typeface
  GET/POST /api/admin/watchdog   the hang watchdog
  GET/POST /api/admin/resources  server resources: status, enable/disable
  GET/POST /api/admin/autoupdate  scheduled updates (HTTP basic auth)

Auth is in THIS file, not in a reverse proxy. /admin signs in with a form and
keeps a signed session cookie (so "sign out" really signs out and lands on the
public page); /api/admin/* accepts that cookie or HTTP basic auth for scripts.
Both are checked against SIXM_ADMIN_USER / SIXM_ADMIN_PASSWORD from the .env
beside this script (or the environment). Nothing is open if they are unset - the
panel answers 503 rather than pretending to be protected. /, /api/status and
/health stay public. Put it behind TLS.

Everything about the deployment - where the server lives, how to reach it - is
environment (or .env) configuration; see CONFIG below and .env.example.
"""
import base64
import errno
import hashlib
import hmac
import html
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

# ---------------------------------------------------------------- config ---
#
# Everything about the deployment is configuration, so this file can be run
# unmodified on any machine. Each value is read from the environment first,
# then from the .env beside this script, then falls back to the default.
# See .env.example / README.md.

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")


def read_env_file(path):
    """KEY=VALUE lines. '#' comments, optional surrounding quotes. No
    expansion of any kind - a value is exactly what is written."""
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                if key.startswith("export "):
                    key = key[7:].strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                out[key] = value
    except OSError:
        pass
    return out


ENV = read_env_file(ENV_FILE)


def cfg(key, default=""):
    """Environment first, then .env, then the default."""
    value = os.environ.get(key)
    if value:
        return value
    value = ENV.get(key)
    return value if value else default


# Where the FasterMP server checkout lives. The console FIFO the supervisor holds
# open is <APP_DIR>/console.in, and its log <APP_DIR>/console.out.
APP = cfg("SIXM_APP_DIR", "/home/sixm")
CONSOLE_IN = os.path.join(APP, "console.in")
CONSOLE_OUT = os.path.join(APP, "console.out")
CONTAINER = cfg("SIXM_CONTAINER", "sixm-server")

# The server checkout: server.toml (what the panel edits), the build number and
# the certificate come from here, or from the explicit overrides below.
SRC_DIR = cfg("SIXM_SRC_DIR", os.path.join(APP, "src"))
SERVER_DATA = cfg("SIXM_SERVER_DATA",
                  os.path.join(SRC_DIR, "apps", "sixm-server", "docker", "data"))
SERVER_TOML = cfg("SIXM_SERVER_TOML", os.path.join(SERVER_DATA, "server.toml"))
CERT_FILE = cfg("SIXM_CERT_FILE", os.path.join(SERVER_DATA, "sixm-server.cert"))
BUILD_FILE = cfg("SIXM_BUILD_FILE", os.path.join(SRC_DIR, "crates", "larp-net",
                                                  "src", "lib.rs"))
UPDATE_SCRIPT = cfg("SIXM_UPDATE_SCRIPT", os.path.join(APP, "update.sh"))
RESOURCES_DIR = cfg("SIXM_RESOURCES_DIR", os.path.join(SERVER_DATA, "resources"))
# Which release to run: empty (follow origin/main) or a git tag such as
# p11.196. update.sh reads it, so the pin holds for every path into it.
VERSION_FILE = cfg("SIXM_VERSION_FILE", os.path.join(APP, "version"))

# Where the panel keeps its own data (logo, links). Not the server's.
DATA_DIR = cfg("SIXM_DATA_DIR", os.path.join(BASE_DIR, "data"))

# What the listener binds to, and how players reach the game.
LISTEN = (cfg("SIXM_LISTEN_HOST", "0.0.0.0"), int(cfg("SIXM_LISTEN_PORT", "8095")))
GAME_PORT = int(cfg("SIXM_GAME_PORT", "30120"))
# The address shown on the public page. Blank: taken from the request's Host
# header, which is right whenever the panel is behind a web server or proxy.
PUBLIC_HOST = cfg("SIXM_PUBLIC_HOST", "")

# ------------------------------------------------------------------ auth ---

ADMIN_USER = ""
ADMIN_PASSWORD = ""
_env_mtime = None
_auth_lock = threading.Lock()


def load_credentials(force=False):
    """(user, password), re-read whenever the .env changes on disk.

    Environment variables win over the file, so a container can pass them in
    without writing a file at all.
    """
    global ADMIN_USER, ADMIN_PASSWORD, _env_mtime
    with _auth_lock:
        try:
            mtime = os.path.getmtime(ENV_FILE)
        except OSError:
            mtime = None
        if force or mtime != _env_mtime or not (ADMIN_USER and ADMIN_PASSWORD):
            env = read_env_file(ENV_FILE)
            global ENV
            ENV = env
            ADMIN_USER = (os.environ.get("SIXM_ADMIN_USER")
                          or env.get("SIXM_ADMIN_USER") or "")
            ADMIN_PASSWORD = (os.environ.get("SIXM_ADMIN_PASSWORD")
                              or env.get("SIXM_ADMIN_PASSWORD") or "")
            _env_mtime = mtime
            if ADMIN_USER and ADMIN_PASSWORD:
                print("admin login: user %r (%s) - session cookie, basic "
                      "auth on /api/admin/*" % (ADMIN_USER, ENV_FILE),
                      flush=True)
            else:
                print("admin auth: NOT CONFIGURED - /admin and /api/admin/* "
                      "answer 503. Set SIXM_ADMIN_USER and SIXM_ADMIN_PASSWORD "
                      "in %s" % ENV_FILE, flush=True)
        return ADMIN_USER, ADMIN_PASSWORD


def check_basic_auth(header):
    """True/False for the Authorization header, None if no login is configured."""
    user, password = load_credentials()
    if not user or not password:
        return None
    if not header:
        return False
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "basic" or not token.strip():
        return False
    try:
        raw = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except Exception:
        return False
    got_user, sep, got_password = raw.partition(":")
    if not sep:
        return False
    # compare bytes: compare_digest refuses non-ASCII str, and both halves
    # are compared so timing does not say which one was wrong
    ok_user = hmac.compare_digest(got_user.encode("utf-8"), user.encode("utf-8"))
    ok_password = hmac.compare_digest(got_password.encode("utf-8"),
                                      password.encode("utf-8"))
    return ok_user and ok_password


# --------------------------------------------------------------- accounts ---
#
# Several people can sign in, each with a role. Accounts live in
# <DATA_DIR>/users.json; the password is stored as a pbkdf2-hmac-sha256 hash
# with a per-account salt, never in the clear.
#
# First run: with no accounts yet, /admin/login offers to create the first one,
# and that account is an admin. SIXM_ADMIN_USER / SIXM_ADMIN_PASSWORD in .env
# keep working as a bootstrap admin (also with no accounts yet), so an existing
# install is never locked out.

USERS_FILE = os.path.join(DATA_DIR, "users.json")
ROLES = ("viewer", "moderator", "admin")
ROLE_RANK = {"viewer": 1, "moderator": 2, "admin": 3}
PBKDF2_ROUNDS = 200_000
_users_lock = threading.Lock()

# which actions a moderator may run - everything else needs an admin
MODERATOR_ACTIONS = {"announce", "kick", "ban", "unban", "whitelist",
                     "notice", "warn"}


def _load_users():
    try:
        with open(USERS_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        return {}
    users = stored.get("users") if isinstance(stored, dict) else None
    return users if isinstance(users, dict) else {}


def _write_users(users):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = USERS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"users": users}, fh, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, USERS_FILE)
    except OSError as exc:
        return "could not write %s: %s" % (USERS_FILE, exc)
    return ""


def _hash_password(password, salt_hex=None):
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                                 PBKDF2_ROUNDS)
    return salt.hex(), digest.hex()


def user_names():
    with _users_lock:
        return sorted(_load_users())


def user_role(username):
    """The role of a stored account, or None."""
    with _users_lock:
        entry = _load_users().get(username or "")
    return entry.get("role") if isinstance(entry, dict) else None


def has_accounts():
    return bool(user_names())


def check_account(username, password):
    """The role if the username/password match a stored account, else None."""
    with _users_lock:
        entry = _load_users().get(username or "")
    if not isinstance(entry, dict) or not entry.get("hash"):
        return None
    salt, want = _hash_password(password or "", entry.get("salt"))
    if not hmac.compare_digest(want, entry.get("hash", "")):
        return None
    return entry.get("role") if entry.get("role") in ROLES else "admin"


def save_account(username, password=None, role=None):
    """Create or change an account. (ok, error)."""
    name = str(username or "").strip()
    if not re.match(r"^[A-Za-z0-9_.-]{1,32}$", name):
        return False, "a username is 1-32 letters, digits, dot, dash or underscore"
    with _users_lock:
        users = _load_users()
        entry = dict(users.get(name) or {})
        if role is not None:
            if role not in ROLES:
                return False, "role must be one of: %s" % ", ".join(ROLES)
            entry["role"] = role
        elif "role" not in entry:
            entry["role"] = "viewer"
        if password is not None:
            if len(password) < 10:
                return False, "a password needs at least 10 characters"
            entry["salt"], entry["hash"] = _hash_password(password)
        if not entry.get("hash"):
            return False, "a password is needed for a new account"
        if entry.get("role") != "admin":
            admins = [u for u, e in users.items()
                      if isinstance(e, dict) and e.get("role") == "admin"
                      and u != name]
            if not admins:
                if not users:
                    return False, ("the first account has to be an admin - "
                                   "add one to begin with")
                return False, "there has to be at least one admin"
        users[name] = entry
        error = _write_users(users)
        return (not error), error


def delete_account(username):
    name = str(username or "").strip()
    with _users_lock:
        users = _load_users()
        if name not in users:
            return False, "no such account"
        left = [u for u, e in users.items() if u != name]
        if left and not [u for u in left
                         if isinstance(users[u], dict)
                         and users[u].get("role") == "admin"]:
            return False, "there has to be at least one admin"
        del users[name]
        error = _write_users(users)
        return (not error), error


# ----------------------------------------------------------------- tokens ---
#
# Long-lived API tokens for scripts: `Authorization: Bearer <token>`. Only a
# sha256 of each token is kept, in <DATA_DIR>/tokens.json (0600), so a copy of
# that file cannot be used to sign in and a token is shown once, when it is
# made. A token is bound to an account - the role is read from the account on
# every request, so a role change applies at once and deleting the account
# stops its tokens - or to the .env login ("user" empty).

TOKENS_FILE = os.path.join(DATA_DIR, "tokens.json")
TOKEN_PREFIX = "sixm_"
_tokens_lock = threading.Lock()


def _load_tokens():
    try:
        with open(TOKENS_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        return {}
    tokens = stored.get("tokens") if isinstance(stored, dict) else None
    return tokens if isinstance(tokens, dict) else {}


def _write_tokens(tokens):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = TOKENS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"tokens": tokens}, fh, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, TOKENS_FILE)
    except OSError as exc:
        return "could not write %s: %s" % (TOKENS_FILE, exc)
    return ""


def env_admin_configured():
    """True when the .env (or the environment) carries the admin login."""
    env = read_env_file(ENV_FILE)
    user = os.environ.get("SIXM_ADMIN_USER") or env.get("SIXM_ADMIN_USER") or ""
    password = (os.environ.get("SIXM_ADMIN_PASSWORD")
                or env.get("SIXM_ADMIN_PASSWORD") or "")
    return bool(user and password)


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_public():
    """What the panel may see: label and times, never the token or its hash."""
    with _tokens_lock:
        stored = _load_tokens()
    rows = []
    for tid, row in stored.items():
        if not isinstance(row, dict):
            continue
        user = str(row.get("user") or "")
        if user:
            role = user_role(user) or "account gone"
        else:
            role = "admin" if env_admin_configured() else "no .env login"
        rows.append({"id": tid, "label": row.get("label") or "",
                     "user": user, "role": role,
                     "created": row.get("created") or 0,
                     "last_used": row.get("last_used") or 0})
    rows.sort(key=lambda r: -r["created"])
    return rows


def create_token(label="", user=""):
    """Mint a token: (token, entry, error). The token is only returned here."""
    label = re.sub(r"\s+", " ", str(label or "").strip())[:60] or "api token"
    user = str(user or "").strip()
    with _tokens_lock:
        tokens = _load_tokens()
        if user:
            role = user_role(user)
            if not role:
                return "", None, "no such account: %s" % user
        else:
            role = "admin"
            if not env_admin_configured():
                return "", None, ("the .env login is not set - pick an account "
                                  "for this token")
        token = (TOKEN_PREFIX + base64.urlsafe_b64encode(os.urandom(32))
                 .decode("ascii").rstrip("="))
        tid = os.urandom(4).hex()
        while tid in tokens:
            tid = os.urandom(4).hex()
        entry = {"hash": token_hash(token), "label": label, "user": user,
                 "created": int(time.time()), "last_used": 0}
        tokens[tid] = entry
        error = _write_tokens(tokens)
    if error:
        return "", None, error
    return token, {"id": tid, "label": label, "user": user, "role": role,
                   "created": entry["created"], "last_used": 0}, ""


def revoke_token(tid):
    tid = str(tid or "").strip()
    with _tokens_lock:
        tokens = _load_tokens()
        if tid not in tokens:
            return False, "no such token"
        del tokens[tid]
        error = _write_tokens(tokens)
    return (not error), error


def check_bearer(token):
    """(user, role) for a live bearer token, or None. Updates last_used."""
    token = (token or "").strip()
    if not token.startswith(TOKEN_PREFIX):
        return None
    digest = token_hash(token)
    with _tokens_lock:
        tokens = _load_tokens()
        for tid, row in tokens.items():
            if not isinstance(row, dict):
                continue
            if not hmac.compare_digest(str(row.get("hash") or ""), digest):
                continue
            user = str(row.get("user") or "")
            if user:
                role = user_role(user)          # the account's live role
                if not role:
                    return None                 # the account is gone
            else:
                if not env_admin_configured():
                    return None
                user, role = load_credentials()[0], "admin"
            now = int(time.time())
            if now - int(row.get("last_used") or 0) > 60:
                row["last_used"] = now
                tokens[tid] = row
                _write_tokens(tokens)
            return user, role
    return None



# ----------------------------------------------------------------- session ---

SESSION_COOKIE = "sixm_session"
SESSION_TTL = 7 * 24 * 3600
SESSION_KEY_FILE = os.path.join(DATA_DIR, "session.key")


def _session_key():
    """The HMAC key for session cookies: a random secret kept in DATA_DIR.

    A file, not a derivation of a password, so changing one account's password
    does not sign everybody else out.
    """
    try:
        with open(SESSION_KEY_FILE, "rb") as fh:
            key = fh.read()
        if len(key) >= 32:
            return key
    except OSError:
        pass
    key = os.urandom(32)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SESSION_KEY_FILE, "wb") as fh:
            fh.write(key)
        os.chmod(SESSION_KEY_FILE, 0o600)
    except OSError:
        pass
    return key


def make_session(username, role, now=None):
    """A signed, expiring cookie value: "<user>.<role>.<expiry>.<hmac>"."""
    expiry = int((now or time.time()) + SESSION_TTL)
    message = ("%s|%s|%d" % (username, role, expiry)).encode("utf-8")
    signature = hmac.new(_session_key(), message, hashlib.sha256).hexdigest()
    return "%s.%s.%d.%s" % (username, role, expiry, signature)


def session_from_cookie(cookie_header, now=None):
    """"(user, role)" for a valid cookie, or None.

    The role is taken from the account when it exists, so changing a role takes
    effect at the next request; the role in the cookie is only used for the
    bootstrap .env login.
    """
    if not cookie_header:
        return None
    now = now or time.time()
    for part in cookie_header.split(";"):
        name, _, value = part.strip().partition("=")
        if name != SESSION_COOKIE:
            continue
        bits = value.split(".")
        if len(bits) != 4:
            return None
        user, role, expiry, signature = bits
        if not expiry.isdigit() or int(expiry) < now:
            return None
        message = ("%s|%s|%s" % (user, role, expiry)).encode("utf-8")
        want = hmac.new(_session_key(), message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, want):
            return None
        live = user_role(user)
        if live:
            return user, live               # the role always comes from the file
        if has_accounts():
            # no such account. The .env login is the break-glass admin: it keeps
            # working while the .env has credentials, so making the first
            # account does not sign the operator out.
            env_user, env_pass = load_credentials()
            if env_user and env_pass and user == env_user:
                return user, "admin"
            return None
        env_user, env_pass = load_credentials()
        if env_user and env_pass and user == env_user:
            return user, "admin"
        return None
    return None


def check_session(cookie_header, now=None):
    return session_from_cookie(cookie_header, now) is not None


def role_rank(role):
    return ROLE_RANK.get(role or "", 0)


def is_admin_page(path):
    """/admin and /admin/* - except the sign-in form and the sign-out link."""
    if path in ("/admin/login", "/admin/logout"):
        return False
    return path == "/admin" or path.startswith("/admin/")


def is_admin_api(path):
    return path == "/api/admin" or path.startswith("/api/admin/")


def needs_admin(path):
    """/admin, /admin/*, /api/admin, /api/admin/* - nothing else."""
    return is_admin_page(path) or is_admin_api(path)


# ---------------------------------------------------------------- console ---

_console_lock = threading.Lock()


def console_ask(cmd, want=None, timeout=9.0):
    """Send one console command and return the reply, or None.

    Replies are printed as "<HH:MM:SS> <text>"; the pty also echoes the command
    we typed, so that echo is dropped. `want` is an optional substring to wait
    for, for replies that arrive a moment later than a simple round trip.
    """
    with _console_lock:
        try:
            start = os.path.getsize(CONSOLE_OUT)
        except OSError:
            start = 0
        fd = None
        open_deadline = time.time() + 5.0
        while time.time() < open_deadline:
            try:
                # O_NONBLOCK: a FIFO with no reader raises ENXIO rather than
                # blocking. The supervisor recreates the FIFO on re-attach, and
                # a blocking open on the replaced inode would never return.
                fd = os.open(CONSOLE_IN, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as exc:
                if exc.errno in (errno.ENXIO, errno.ENOENT):
                    time.sleep(0.15)
                    continue
                return "ERR %s" % exc
        if fd is None:
            return None
        try:
            os.write(fd, (cmd + "\n").encode())
        except OSError as exc:
            return "ERR %s" % exc
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.2)
            try:
                with open(CONSOLE_OUT, "rb") as fh:
                    fh.seek(start)
                    raw = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            raw = raw.replace("\x00", "")
            lines = [ln.rstrip("\r") for ln in raw.splitlines()]
            # the [stats] lines the stats resource streams are not part of any
            # answer - drop them so a reply is what the command said
            body = [ln for ln in lines
                    if ln.strip() and ln.strip() != cmd.strip()
                    and "[stats] STATS" not in ln]
            stamped = [ln for ln in body if re.match(r"^\d\d:\d\d:\d\d ", ln)]
            if not stamped:
                continue
            # want may be one substring or several: any line matching any
            wants = (want,) if isinstance(want, str) else (want or ())
            if wants and not any(w in ln for ln in body for w in wants):
                continue
            return "\n".join(body)
    return None


PLAYER_RE = re.compile(r"#(\d+)\s+(.+?)\s+\(([0-9a-f]+)\)")


def status_json(reply):
    """The object a `<command> --json` reply carries, or None.

    FasterMP 192 answers `players --json` and `resources --json` with one line:
      {"sixm_status":1,"players":[{"id":7,"name":"Ann","key":"ab12cd34"}]}
    The reply comes with the usual time prefix, so the object is cut out of it.
    Older builds answer in plain text - then this is None and the caller falls
    back to the text parser. Unknown fields are ignored, as the docs ask.
    """
    if not reply or "sixm_status" not in reply:
        return None
    i, j = reply.find("{"), reply.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        data = json.loads(reply[i:j + 1])
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("sixm_status") != 1:
        return None
    return data


def parse_players(reply):
    """The `players` reply -> list of dicts.

    JSON first (build 192); otherwise the plain text:
    "2 players: #1 alice (ab12cd34), #2 bob (ef56ab78)".
    Names are display text and short keys are hints - both are kept as the
    server sent them, only trimmed to sane lengths.
    """
    if not reply:
        return []
    data = status_json(reply)
    if data is not None:
        out = []
        for p in data.get("players") or []:
            if not isinstance(p, dict):
                continue
            try:
                pid = int(p.get("id"))
            except (TypeError, ValueError):
                continue
            name = str(p.get("name") or "").strip()[:64]
            key = str(p.get("key") or "").strip().lower()
            if not name or not re.match(r"^[0-9a-f]{4,64}$", key):
                continue
            out.append({"id": pid, "name": name, "key": key})
        return out
    m = re.search(r"(\d+)\s+players:\s*(.*)", reply)
    if not m:
        return []
    out = []
    for pid, name, key in PLAYER_RE.findall(m.group(2)):
        out.append({"id": int(pid), "name": name.strip(), "key": key})
    return out


def parse_who(reply):
    if not reply:
        return ""
    m = re.search(r"who can join:\s+(\w+)", reply)
    return m.group(1) if m else ""


def parse_invite(reply):
    if not reply:
        return ""
    m = re.search(r"connect\s+(sixm-[a-z0-9-]+)", reply)
    return m.group(1) if m else ""


def parse_world(reply):
    """The `world` reply, e.g.
    "03:58 (2000 ms a minute), weather 36a83d84, ambient on, traffic 0.5, people 0.75".
    """
    if not reply:
        return {}
    m = re.search(r"ambient (on|off), traffic ([\d.]+), people ([\d.]+)", reply)
    if not m:
        return {}
    out = {"ambient": m.group(1) == "on",
           "traffic": float(m.group(2)),
           "people": float(m.group(3))}
    t = re.search(r"(\d\d:\d\d) \((\d+) ms a minute\)", reply)
    if t:
        out["time"] = t.group(1)
        out["minute_ms"] = int(t.group(2))
    w = re.search(r"weather ([0-9a-fx]+)", reply)
    if w:
        out["weather"] = w.group(1)
    # the reply ends with ", empty world" when the server is in that mode
    out["empty_world"] = bool(re.search(r",\s*empty world", reply))
    return out


def parse_ratio(raw):
    """'0.6' or '60%' -> 0.6. Anything else, or out of range, -> None.

    The console takes a plain number 0 to 1 (`expected a number from 0 to 1`),
    so the percentage form is only convenience on the panel side.
    """
    s = (raw or "").strip()
    if not s:
        return None
    pct = s.endswith("%")
    if pct:
        s = s[:-1].strip()
    try:
        value = float(s)
    except ValueError:
        return None
    if value != value:                     # NaN
        return None
    if pct:
        value = value / 100.0
    if not 0.0 <= value <= 1.0:
        return None
    return value


def render_float(value):
    """0.6 -> "0.6", 1.0 -> "1.0": a TOML float, never a bare integer."""
    out = ("%.4f" % value).rstrip("0")
    return out + "0" if out.endswith(".") else out


# ------------------------------------------------------------------ state ---

STATE = {
    "players": [],
    "who": "",
    "invite": "",
    "world": {},
    "resources": {},
    "fingerprint": "",
    "run": None,          # container StartedAt the player list was read in
    "seen": 0,
    "error": "",
}


def docker(*args, timeout=10):
    try:
        out = subprocess.run(
            ["docker", *args], capture_output=True, text=True, timeout=timeout
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def container_info():
    raw = docker("inspect", "-f",
                 "{{.State.Running}}|{{.State.StartedAt}}", CONTAINER)
    if not raw:
        return {"running": False, "started": None}
    parts = raw.split("|")
    running = parts[0] == "true"
    started = None
    if len(parts) > 1 and parts[1]:
        try:
            started = datetime.fromisoformat(
                parts[1].replace("Z", "+00:00").split(".")[0] + "+00:00"
            )
        except ValueError:
            started = None
    return {"running": running, "started": started}


def read_toml_name():
    try:
        with open(SERVER_TOML, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return "", ""
    name = re.search(r'^name = "(.*)"$', text, re.M)
    desc = re.search(r'^description = "(.*)"$', text, re.M)
    return (name.group(1) if name else ""), (desc.group(1) if desc else "")



# ------------------------------------------------------------------ config ---

def toml_quote(value):
    """TOML basic-string quoting: backslash, quote and control characters."""
    out = []
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _split_sections(text):
    """[(section_name, [lines...])] with the preamble as section None."""
    sections = [[None, []]]
    for line in text.splitlines(True):
        m = re.match(r"^\s*\[\s*([A-Za-z0-9_.-]+)\s*\]", line)
        if m:
            sections.append([m.group(1), [line]])
        else:
            sections[-1][1].append(line)
    return sections


def toml_get(text, section, key):
    """Read one scalar value from a section (None, "list", ...)."""
    for name, lines in _split_sections(text):
        if name != section:
            continue
        for line in lines:
            m = re.match(r"^\s*%s\s*=\s*(.+?)\s*(?:#.*)?$" % re.escape(key), line)
            if m:
                raw = m.group(1).strip()
                if raw.startswith('"') and raw.endswith('"'):
                    return (raw[1:-1]
                            .replace('\\"', '"')
                            .replace("\\\\", "\\"))
                return raw
    return None


def toml_set(text, section, key, rendered_value, after=None):
    """Replace (or insert) key = value in a section, leaving the rest alone."""
    sections = _split_sections(text)
    for entry in sections:
        if entry[0] != section:
            continue
        lines = entry[1]
        for i, line in enumerate(lines):
            if re.match(r"^\s*%s\s*=" % re.escape(key), line):
                # Keep any trailing comment on the line.
                tail = ""
                m = re.search(r"\s+(#.*)$", line)
                if m:
                    tail = "  " + m.group(1)
                lines[i] = "%s = %s%s\n" % (key, rendered_value, tail)
                return "".join("".join(e[1]) for e in sections)
        # Not there: insert after the last key of the section (or right
        # after its header when it has none), or after a named key.
        insert_at = 1 if lines and re.match(r"^\s*\[", lines[0]) else 0
        for i, line in enumerate(lines):
            if re.match(r"^\s*[A-Za-z0-9_-]+\s*=", line):
                insert_at = i + 1
        if after:
            for i, line in enumerate(lines):
                if re.match(r"^\s*%s\s*=" % re.escape(after), line):
                    insert_at = i + 1
                    break
        lines.insert(insert_at, "%s = %s\n" % (key, rendered_value))
        return "".join("".join(e[1]) for e in sections)
    # Section missing entirely: append it.
    return text.rstrip("\n") + "\n\n[%s]\n%s = %s\n" % (section, key, rendered_value)


CONFIG_FIELDS = {
    # action name -> (section, toml key, kind, label)
    "name":        ("list", "name",        "str",  "Server name"),
    "description": ("list", "description", "str",  "Description"),
    "tags":        ("list", "tags",        "list", "Tags (comma separated)"),
    "max_players": (None,   "max_players", "int",  "Max players"),
    "welcome":     (None,   "welcome",     "str",  "Welcome message"),
    # build 192: the [admin_tag] table - what admins show in chat and on
    # nameplates. Read at boot, like the rest of these.
    "admin_tag_enabled":  ("admin_tag", "enabled",  "bool", "Admin tag"),
    "admin_tag_text":     ("admin_tag", "text",     "str",  "Tag word"),
    "admin_tag_color":    ("admin_tag", "color",    "str",  "Tag colour"),
    "admin_tag_brackets": ("admin_tag", "brackets", "bool", "Brackets"),
    "admin_tag_bold":     ("admin_tag", "bold",     "bool", "Tag bold"),
    # build 193: four booleans read at boot. same_build is the build policy
    # (it replaces min_build + old_builds as the default); the other three are
    # free-roam and network behaviour.
    "same_build":         (None, "same_build", "bool", "Only this build"),
    "wanted":             (None, "wanted", "bool", "Wanted levels"),
    "idle_heartbeat":     (None, "idle_heartbeat", "bool", "Idle heartbeat"),
    "compact_voice":      (None, "compact_voice", "bool", "Compact voice"),
    # the optional-resource list, the world, the file-stream budget and the
    # F9 console's tools. Read at boot. server.toml refuses a key the running
    # build does not know, so unknown_config_fields() keeps a setting off an
    # older server - writing one there would stop it starting.
    "optional":           (None, "optional", "optional", "Optional resources"),
    "empty_world":        (None, "empty_world", "bool", "Empty world"),
    # build 195: the game's own street police, the wanted cap, nameplates and
    # the parts of an empty world. Read at boot, like the rest; a build whose
    # Config struct has no such key does not show its row.
    "cops":               (None, "cops", "bool", "Cops"),
    "max_wanted":         (None, "max_wanted", "int", "Most wanted"),
    "nameplates":         (None, "nameplates", "bool", "Nameplates"),
    "hide_cash":          ("empty_world_parts", "hide_cash", "bool", "Hide cash and bank"),
    "hide_map_icons":     ("empty_world_parts", "hide_map_icons", "bool", "Hide map icons"),
    "hide_map_tabs":      ("empty_world_parts", "hide_map_tabs", "bool", "Hide map tabs"),
    "hide_story_feeds":   ("empty_world_parts", "hide_story_feeds", "bool", "Hide story feeds"),
    "block_weapon_wheel": ("empty_world_parts", "block_weapon_wheel", "bool", "Block the weapon wheel"),
    "block_phone":        ("empty_world_parts", "block_phone", "bool", "Block the phone"),
    "block_shops":        ("empty_world_parts", "block_shops", "bool", "Block the shops"),
    "unlimited_stamina":  ("empty_world_parts", "unlimited_stamina", "bool", "Unlimited stamina"),
    "disable_focus":      ("empty_world_parts", "disable_focus", "bool", "Disable focus"),
    "unlock_doors":       ("empty_world_parts", "unlock_doors", "bool", "Doors start unlocked"),
    # build 195: the server's own anticheat. Off by default, and the
    # kick mode removes non-admin players, so it is a select, not a switch.
    "anticheat":          (None, "anticheat", "anticheat", "Anticheat"),
    "stream_player_kib":  (None, "stream_player_kib", "int", "Stream per player"),
    "stream_server_kib":  (None, "stream_server_kib", "int", "Stream, server"),
    "console_cars":       ("console", "cars", "access", "F9 console: cars"),
    "console_people":     ("console", "people", "access", "F9 console: people"),
    "console_moves":      ("console", "moves", "access", "F9 console: moves"),
    "console_code":       ("console", "code", "access", "F9 console: code"),
    "console_tests":      ("console", "tests", "access", "F9 console: tests"),
}

# what a missing key means to sixm, so the panel shows the real value
CONFIG_DEFAULTS = {
    "admin_tag_enabled": "true",
    "admin_tag_text": "Admin",
    "admin_tag_color": "red",
    "admin_tag_brackets": "true",
    "admin_tag_bold": "false",
    # every one of these is on unless the file says otherwise (build 193)
    "same_build": "true",
    "wanted": "true",
    "idle_heartbeat": "true",
    "compact_voice": "true",
    # off unless the file says so; the two stream limits keep sixm's own
    # defaults, and every console family is open
    "optional": "",
    "empty_world": "false",
    "stream_player_kib": "512",
    "stream_server_kib": "4096",
    "console_cars": "all",
    "console_people": "all",
    "console_moves": "all",
    "console_code": "all",
    "console_tests": "all",
    # build 195: on unless the file says otherwise - the game's own police,
    # nameplates, every part of an empty world - and up to 6 stars. A part
    # left out of [empty_world_parts] stays on, so every part starts true.
    "cops": "true",
    "max_wanted": "6",
    "nameplates": "true",
    "hide_cash": "true",
    "hide_map_icons": "true",
    "hide_map_tabs": "true",
    "hide_story_feeds": "true",
    "block_weapon_wheel": "true",
    "block_phone": "true",
    "block_shops": "true",
    "unlimited_stamina": "true",
    "disable_focus": "true",
    "unlock_doors": "true",
    "anticheat": "off",
}

# the colours sixm reads for a tag; anything else stops the server at startup
ADMIN_TAG_COLORS = ("red", "orange", "yellow", "green", "blue", "purple",
                    "pink", "white", "grey")


_KNOWN_KEYS = {"sha": "", "keys": None}


_RUNNING = {"image": "", "build": None, "commit": ""}


def _running_probe():
    """(build, commit) from the RUNNING image's `--version`, or None.

    The checkout is what update.sh last pulled; the image is what is serving.
    They differ after a pull whose rebuild failed or was interrupted, and then
    the checkout's Config struct is not the one the server will read: it would
    refuse a key it has never heard of and stop at startup. Cached per image
    id, since a rebuild changes it.

    The commit is stamped into the image at build time (SIXM_GIT_COMMIT, read
    by build.rs): releases from 195 carry it, our own builds since update.sh
    exports it. An image that was not stamped prints "commit unknown"."""
    image = docker("inspect", "-f", "{{.Image}}", CONTAINER)
    if not image:
        return None
    if _RUNNING["image"] == image and _RUNNING["build"] is not None:
        return _RUNNING["build"], _RUNNING["commit"]
    out = docker("run", "--rm", "--entrypoint", "sixm-server", image,
                 "--version", timeout=40) or ""
    m = re.search(r"build (\d+)", out)
    if not m:
        # a probe that failed says nothing about the image: do not remember it,
        # or one busy minute of the docker daemon turns this off until the
        # panel is restarted. Ask again next time.
        return None
    c = re.search(r"commit ([0-9a-f]{7,64})", out)
    _RUNNING.update(image=image, build=int(m.group(1)),
                    commit=c.group(1) if c else "")
    return _RUNNING["build"], _RUNNING["commit"]


def running_build():
    """The build the RUNNING container reports, or None."""
    probe = _running_probe()
    return probe[0] if probe else None


def running_commit():
    """The source commit the RUNNING image was built from, or ""."""
    probe = _running_probe()
    return probe[1] if probe else ""


def _running_rev(sha):
    """The revision whose settings the running server will accept.

    The commit the image was built from when it says one and this clone has it
    - that is the exact Config struct of the running binary. Otherwise HEAD,
    unless the running image reports another build: then the tag for that
    build. Either way the panel never offers a setting the running server
    refuses."""
    commit = running_commit()
    if commit:
        out, rc = _git("cat-file", "-t", commit, timeout=30)
        if rc == 0 and out.strip() == "commit":
            return commit
    running, checkout = running_build(), build_number()
    if not running or not checkout or running == checkout:
        return sha
    out, rc = _git("tag", "--list", "p11.*", "--sort=-creatordate", timeout=30)
    for tag in (out.split() if rc == 0 else []):
        if _route_build(tag) == running:
            return tag
    return sha


def known_config_keys():
    """Top-level keys of the running build's Config struct (cached per commit).

    None when it cannot be read (no checkout, no git): callers then do not
    block anything. Read from the source with `git show`, the same way the
    upgrade route reads the target commit - so it is the running build's own
    set of settings, never a list kept by hand in the panel."""
    sha, rc = _git("rev-parse", "HEAD")
    sha = sha.strip() if rc == 0 else ""
    if not sha:
        return None
    rev = _running_rev(sha)
    if _KNOWN_KEYS["keys"] is not None and _KNOWN_KEYS["sha"] == rev:
        return _KNOWN_KEYS["keys"]
    keys = _route_config_keys(rev)
    if not keys:
        return None
    _KNOWN_KEYS.update({"sha": rev, "keys": keys})
    return keys


def known_panel_fields():
    """The panel's setting names the running build understands, or None."""
    keys = known_config_keys()
    if not keys:
        return None
    return sorted(name for name, spec in CONFIG_FIELDS.items()
                  if (spec[0] or spec[1]) in keys)


def unknown_config_fields(values):
    """Why a save names a setting the running build does not know, or "".

    sixm reads server.toml with deny_unknown_fields, so writing a key the
    running build has never heard of stops it starting. Every field is checked
    against the Config struct of the build that is actually installed."""
    keys = known_config_keys()
    if not keys:
        return ""
    bad = []
    for field in sorted(values or {}):
        spec = CONFIG_FIELDS.get(field)
        if not spec:
            continue
        top = spec[0] or spec[1]
        if top not in keys:
            bad.append(top)
    if not bad:
        return ""
    # the build the running image reports when it can be read: that is the one
    # that would refuse the key, and after a failed rebuild it is not the
    # checkout's number
    build = running_build() or build_number()
    return ("this server (build %s) does not have the setting%s %s - update the "
            "server first" % (build if build is not None else "?",
                              "" if len(bad) == 1 else "s", ", ".join(bad)))


def optional_dir():
    """Where the build keeps the resources a server may opt into."""
    return os.path.join(SRC_DIR, "apps", "sixm-server", "optional")


def optional_resources():
    """The optional resources this build can install: [{name, description}].

    One folder each under apps/sixm-server/optional/ with a resource.toml.
    Read from the installed checkout, so a build that adds one shows it here
    with no change to the panel, and a build with none shows no card."""
    out = []
    try:
        names = sorted(os.listdir(optional_dir()))
    except OSError:
        return out
    for name in names:
        if not RES_NAME_RE.match(name):
            continue
        path = os.path.join(optional_dir(), name, "resource.toml")
        if not os.path.isfile(path):
            continue
        desc = ""
        try:
            with open(path, encoding="utf-8") as fh:
                m = re.search(r'(?m)^description\s*=\s*"([^"]*)"', fh.read())
            desc = m.group(1) if m else ""
        except OSError:
            pass
        out.append({"name": name, "description": desc})
    return out


def optional_rows():
    """The checkbox rows for the Optional resources card ("" when none)."""
    rows = []
    for res in optional_resources():
        nm = html.escape(res["name"])
        rows.append(
            '        <div class="row"><span class="k" style="flex:0 0 200px">%s</span>\n'
            '          <label class="autoopt"><input type="checkbox" data-opt="%s"'
            ' id="opt_%s"\n'
            '                 onchange="markOptDirty()">\n'
            '            <span class="muted">%s</span></label></div>\n'
            % (nm, nm, nm, html.escape(res["description"] or res["name"])))
    return "".join(rows)


def read_config_file():
    try:
        with open(SERVER_TOML, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def toml_array_items(raw):
    """'["eu", "chill"]' -> ['eu', 'chill']. Only plain one-line arrays."""
    raw = (raw or "").strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    items = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if part.startswith('"') and part.endswith('"'):
            part = part[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        items.append(part)
    return items


def config_snapshot():
    """Current editable values, for the admin form."""
    text = read_config_file()
    out = {}
    for name, (section, key, kind, _label) in CONFIG_FIELDS.items():
        v = toml_get(text, section, key)
        if v is None:
            v = CONFIG_DEFAULTS.get(name, "")
        elif kind == "list":
            # the form edits tags as "eu, chill"; the file holds ["eu", "chill"]
            v = ", ".join(toml_array_items(v))
        elif kind == "optional":
            # optional = ["online"] -> "online" (a comma list in the form)
            v = ", ".join(toml_array_items(v))
        out[name] = v
    # the file carries the VC1Hosting credit with SIXM_DEV=yes; the form shows
    # the operator's own name, which is the part they typed
    out["name"] = bare_server_name(out.get("name", ""))
    return out


def validate(field, value):
    """Return (ok, rendered, error). rendered is the TOML text to write."""
    v = (value or "").strip()
    kind = CONFIG_FIELDS[field][2]
    if kind == "bool":
        low = v.lower()
        if low in ("true", "on", "1", "yes"):
            return True, "true", ""
        if low in ("false", "off", "0", "no"):
            return True, "false", ""
        return False, None, "%s must be true or false" % field
    if kind == "int":
        if not re.match(r"^\d+$", v):
            return False, None, "%s must be a whole number" % field
        n = int(v)
        # max_wanted is 0-6: the top wanted level the game itself has
        bounds = {"max_players": (1, 64), "max_wanted": (0, 6)}
        lo, hi = bounds.get(field, (0, 10 ** 6))
        if not lo <= n <= hi:
            return False, None, "%s must be between %d and %d" % (field, lo, hi)
        return True, str(n), ""
    if kind == "list":
        items = [t.strip() for t in v.split(",") if t.strip()]
        for t in items:
            if len(t) > 24 or re.search(r"[\r\n]", t):
                return False, None, "each tag must be one short word"
        return True, "[" + ", ".join(toml_quote(t) for t in items) + "]", ""
    if kind == "optional":
        # optional = ["online"]: any of the optional resources THIS build has
        names = [t.strip() for t in v.split(",") if t.strip()]
        have = {r["name"] for r in optional_resources()}
        for t in names:
            if t not in have:
                return False, None, ("%s is not an optional resource of this "
                                     "build" % t)
        return True, "[" + ", ".join('"%s"' % t for t in names) + "]", ""
    if kind == "access":
        # [console]: who may use a family of the F9 console's tools
        low = v.lower()
        if low in ("all", "admin", "off"):
            return True, toml_quote(low), ""
        return False, None, "%s must be all, admin or off" % field
    if kind == "anticheat":
        # build 195: off, log or kick. FasterMP also takes true/false and on -
        # the two that mean kick and off - and the quoted string is what it
        # documents, so that is what is written.
        low = v.lower()
        low = {"true": "kick", "on": "kick", "false": "off"}.get(low, low)
        if low in ("off", "log", "kick"):
            return True, toml_quote(low), ""
        return False, None, "%s must be off, log or kick" % field
    # str
    if re.search(r"[\r\n]", value or ""):
        return False, None, "%s must be one line" % field
    limit = {"name": 64, "description": 200, "welcome": 200,
             "admin_tag_text": 16, "admin_tag_color": 32}.get(field, 200)
    if len(v) > limit:
        return False, None, "%s must be %d characters or fewer" % (field, limit)
    if field == "name" and not v:
        return False, None, "the server name cannot be empty"
    if field == "admin_tag_text":
        if not v:
            return False, None, "the tag word cannot be empty"
        if re.search(r"[\[\]]", v):
            return False, None, "the tag word cannot contain [ or ]"
    if field == "admin_tag_color":
        if not (v.lower() in ADMIN_TAG_COLORS
                or re.match(r"^#[0-9a-fA-F]{6}$", v)):
            return False, None, ("the tag colour must be one of %s, or #rrggbb"
                                 % ", ".join(ADMIN_TAG_COLORS))
    if field == "name":
        # with SIXM_DEV=yes the file gets the credit, so the game shows it
        return True, toml_quote(public_server_name(v)), ""
    return True, toml_quote(v), ""


def wait_for_restart(before_started, timeout=90):
    """Wait until the container has a new StartedAt and the console answers."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(2)
        try:
            out = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.StartedAt}}", CONTAINER],
                capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            continue
        if out and out != before_started:
            break
    # Container is up; now wait for the console to answer again.
    while time.time() < deadline:
        reply = console_ask("players", timeout=6)
        if reply and "players" in reply:
            return True
        time.sleep(3)
    return False


def apply_config(field, value):
    """One setting: a wrapper over apply_config_many."""
    ok, message, error, errors = apply_config_many({field: value})
    if errors and not error:
        error = "; ".join("%s: %s" % (f, e) for f, e in errors.items())
    return ok, message, error


def _labels(fields):
    """Human names for the fields in a save, for the message."""
    return ", ".join(CONFIG_FIELDS[f][3].split(" (")[0].lower() for f in fields)


def apply_config_many(values):
    """Write any number of settings in ONE edit and ONE restart.

    Everything is validated before anything is written, so a bad value cannot
    restart the server for nothing. Returns (ok, message, error, errors).
    """
    why = unknown_config_fields(values)
    if why:
        return False, "", why, {}
    rendered = {}
    errors = {}
    for field, value in values.items():
        if field not in CONFIG_FIELDS:
            errors[field] = "unknown setting: %s" % field
            continue
        ok, r, err = validate(field, value)
        if ok:
            rendered[field] = r
        else:
            errors[field] = err
    if errors:
        return False, "", "", errors

    old_text = read_config_file()
    new_text = old_text
    changed = []
    for field, r in rendered.items():
        section, key = CONFIG_FIELDS[field][0], CONFIG_FIELDS[field][1]
        if toml_get(old_text, section, key) == toml_get(
                toml_set(new_text, section, key, r), section, key):
            # already that value - leave the line (and its comment) alone
            continue
        changed.append(field)
        new_text = toml_set(new_text, section, key, r)
    if not changed:
        return True, "nothing changed - the server already had those values", "", {}

    before = docker("inspect", "-f", "{{.State.StartedAt}}", CONTAINER)
    try:
        with open(SERVER_TOML, "w", encoding="utf-8") as fh:
            fh.write(new_text)
    except OSError as exc:
        return False, "", "could not write server.toml: %s" % exc, {}

    # name/description/tags/max_players/welcome are read at boot only, so a
    # restart is required. `restart` (not `restart now`) gives players the 30
    # second warning.
    console_ask("restart", timeout=6)

    if wait_for_restart(before, timeout=90):
        return True, "%s saved; server restarted" % _labels(changed), "", {}

    # The new file would not start. Put it back and restart again.
    try:
        with open(SERVER_TOML, "w", encoding="utf-8") as fh:
            fh.write(old_text)
    except OSError:
        pass
    before = docker("inspect", "-f", "{{.State.StartedAt}}", CONTAINER)
    console_ask("restart", timeout=6)
    wait_for_restart(before, timeout=90)
    return False, "", ("the server did not come back with that change (%s) - "
                       "rolled back to the previous values" % _labels(changed)), {}


def credit_write_name(want):
    """Write the name straight to server.toml, no restart (it is not running)."""
    text = read_config_file()
    new_text = toml_set(text, "list", "name", toml_quote(want))
    try:
        with open(SERVER_TOML, "w", encoding="utf-8") as fh:
            fh.write(new_text)
    except OSError as exc:
        return "could not write server.toml: %s" % exc
    return "server.toml name set to %s" % want


CREDIT_TRY = {"want": "", "at": 0.0}


def name_credit_tick():
    """Make server.toml's name match what SIXM_DEV asks for. Usually a no-op.

    The game advertises the name from server.toml and reads it at boot only,
    so with SIXM_DEV=yes the credit has to be in the file and the server
    restarted for players to see it; with the flag off it has to come back
    out. Both happen once, the first time the flag and the file disagree.

    Returns a line for the log, or "" when there is nothing to do."""
    current = read_toml_name()[0]
    if not current:
        return ""              # no server.toml, or no name in it: nothing to do
    want = public_server_name(bare_server_name(current))
    if want == current:
        return ""
    # a name the server would not come back on is rolled back by
    # apply_config_many, so do not restart at it again and again: one try an
    # hour, and a success clears the record
    now = time.time()
    if CREDIT_TRY["want"] == want and now - CREDIT_TRY["at"] < 3600:
        return ""
    CREDIT_TRY["at"] = now
    CREDIT_TRY["want"] = want
    if not container_info()["running"]:
        return credit_write_name(want)
    ok, message, error, errors = apply_config_many(
        {"name": bare_server_name(current)})
    if ok:
        CREDIT_TRY["want"] = ""
        return message
    return "could not set the name: %s" % (error or errors)


WORLD_FIELDS = ("traffic", "people")


def apply_world_setting(field, raw):
    """`traffic` / `people`: apply it now and remember it for the next start.

    The console command alone lasts until the server restarts (upstream says so),
    so the same value is written to server.toml - no restart needed for either
    half. `ambient off` still overrides both, which is why it is in the message.
    """
    if field not in WORLD_FIELDS:
        return False, "", "unknown setting: %s" % field
    value = parse_ratio(raw)
    if value is None:
        return False, "", ("%s must be a number from 0 to 1, or a percentage "
                           "such as 60%% (got %r)" % (field, raw))
    reply = console_ask("%s %s" % (field, "%g" % value), want="traffic",
                        timeout=12)
    if reply is None:
        return False, "", "no reply from the server console"

    text = read_config_file()
    new_text = toml_set(text, None, field, render_float(value), after="ambient")
    if new_text == text:
        note = "server.toml already had %s = %s" % (field, render_float(value))
    else:
        try:
            with open(SERVER_TOML, "w", encoding="utf-8") as fh:
                fh.write(new_text)
            note = "saved to server.toml for the next start"
        except OSError as exc:
            note = "server.toml not written: %s" % exc
    world = parse_world(reply)
    if world:
        STATE["world"] = world
    return True, "%s\n%s" % (reply, note), ""


CONFIG_SAVE = {
    "running": False,
    "seq": 0,
    "fields": [],
    "values": {},
    "ok": None,
    "message": "",
    "error": "",
    "errors": {},
    "started_at": 0,
    "finished_at": 0,
}
_config_save_lock = threading.Lock()


def config_save_status():
    with _config_save_lock:
        return dict(CONFIG_SAVE)


def start_config_save(values):
    """Validate now, restart+verify in a thread, report through config_save_status.

    A save is slow: the file is written, the server restarts and the console
    has to come back (measured ~34 s). Holding the browser's POST open for that
    long is what made the panel look like it had done nothing at all, so the
    POST returns at once with the save's seq and the panel polls
    /api/admin/config until that seq has finished.
    """
    if not isinstance(values, dict) or not values:
        return False, 0, "nothing to save", {}
    why = unknown_config_fields(values)
    if why:
        return False, 0, why, {}
    clean = {}
    errors = {}
    for field, value in values.items():
        if field not in CONFIG_FIELDS:
            errors[field] = "unknown setting: %s" % field
            continue
        ok, _rendered, err = validate(field, value)
        if ok:
            clean[field] = value
        else:
            errors[field] = err
    if errors:
        return (False, 0,
                "; ".join("%s: %s" % (f, e) for f, e in errors.items()), errors)
    with _config_save_lock:
        if CONFIG_SAVE["running"]:
            return False, CONFIG_SAVE["seq"], \
                "a save is already in progress - one at a time", {}
        CONFIG_SAVE["seq"] += 1
        seq = CONFIG_SAVE["seq"]
        CONFIG_SAVE.update(running=True, fields=sorted(clean), values=clean,
                           ok=None, message="", error="", errors={},
                           started_at=time.time(), finished_at=0)
    threading.Thread(target=_run_config_save, args=(clean,), daemon=True).start()
    return True, seq, "", {}


def _run_config_save(values):
    try:
        ok, message, error, errors = apply_config_many(values)
    except Exception as exc:               # never leave the panel polling
        ok, message, error, errors = False, "", "save failed: %s" % exc, {}
    with _config_save_lock:
        CONFIG_SAVE.update(running=False, ok=ok, message=message, error=error,
                           errors=errors, finished_at=time.time())
    label = ("set_" + next(iter(values)) if len(values) == 1
             else "save_details")
    record_activity(label, [values], ok, message if ok else (error or message))


# -------------------------------------------------------------- branding ---
#
# What the public page shows besides the server's own name and description:
# a logo, a community name and a list of links. Kept in
# <DATA_DIR>/settings.json (not in server.toml - that file belongs to the game
# server and gets rewritten by it).

SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
MAX_LOGO_BYTES = 512 * 1024
LOGO_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
DEFAULT_SETTINGS = {
    "brand": "",        # community name next to the logo
    "tagline": "",      # one line under it
    "links": [],        # [{"label": "Discord", "url": "https://..."}]
    "logo": "",         # file name inside DATA_DIR, "" for none
    "demo_user": "",    # public demo login: printed on the public page if set
    "demo_pass": "",
}
_settings_lock = threading.Lock()


def load_settings():
    """The panel's own settings, defaults filled in, never raises."""
    out = dict(DEFAULT_SETTINGS)
    out["links"] = []
    out["theme"] = dict(APPEARANCE_DEFAULT)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        return out
    if isinstance(stored, dict):
        for key in ("brand", "tagline", "logo", "demo_user", "demo_pass"):
            value = stored.get(key)
            if isinstance(value, str):
                out[key] = value.strip()
        if isinstance(stored.get("theme"), dict):
            out["theme"] = dict(stored["theme"])
        links = stored.get("links")
        if isinstance(links, list):
            for item in links:
                if isinstance(item, dict) and item.get("label") and item.get("url"):
                    out["links"].append({"label": str(item["label"])[:60],
                                         "url": str(item["url"])[:500]})
    return out


def _write_settings(settings):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, indent=2)
        os.replace(tmp, SETTINGS_FILE)
    except OSError as exc:
        return "could not write %s: %s" % (SETTINGS_FILE, exc)
    return ""


def save_settings(brand=None, tagline=None, links=None, demo_user=None,
                  demo_pass=None):
    """Patch the stored settings. Returns (ok, error)."""
    with _settings_lock:
        settings = load_settings()
        if brand is not None:
            settings["brand"] = str(brand).strip()[:80]
        if tagline is not None:
            settings["tagline"] = str(tagline).strip()[:200]
        if demo_user is not None:
            settings["demo_user"] = str(demo_user).strip()[:40]
        if demo_pass is not None:
            settings["demo_pass"] = str(demo_pass).strip()[:60]
        if links is not None:
            clean = []
            for item in links[:12]:
                if not isinstance(item, dict):
                    continue
                label = str(item.get("label") or "").strip()[:60]
                url = str(item.get("url") or "").strip()[:500]
                if not label and not url:
                    continue
                if not label or not url:
                    return False, "every link needs both a label and a URL"
                if not re.match(r"^https?://", url, re.I):
                    return False, ("link URLs must start with http:// or "
                                   "https:// (%s)" % label)
                clean.append({"label": label, "url": url})
            settings["links"] = clean
        error = _write_settings(settings)
        return (not error), error


def store_logo(data_url):
    """Save an uploaded image. Returns (ok, error). "" removes the logo.

    Only raster images: an SVG is a document that can carry script, and this
    file is served from the same origin as the panel.
    """
    with _settings_lock:
        settings = load_settings()
        old = settings.get("logo") or ""
        if not data_url:
            settings["logo"] = ""
            error = _write_settings(settings)
            if not error and old:
                _remove_logo_file(old)
            return (not error), error
        m = re.match(r"^data:([a-z]+/[a-z0-9.+-]+);base64,(.+)$", data_url, re.S)
        if not m:
            return False, "logo must be an uploaded image file"
        mime, blob = m.group(1).lower(), m.group(2)
        ext = next((e for e, t in LOGO_TYPES.items() if t == mime), None)
        if ext is None:
            return False, ("logo must be a PNG, JPEG, WEBP or GIF image "
                           "(not %s)" % mime)
        try:
            raw = base64.b64decode(blob, validate=True)
        except Exception:
            return False, "logo upload is not valid base64"
        if len(raw) > MAX_LOGO_BYTES:
            return False, ("logo is %d kB, the limit is %d kB"
                           % (len(raw) // 1024, MAX_LOGO_BYTES // 1024))
        digest = hashlib.sha256(raw).hexdigest()[:12]
        name = "logo-%s%s" % (digest, ext)
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(os.path.join(DATA_DIR, name), "wb") as fh:
                fh.write(raw)
        except OSError as exc:
            return False, "could not save the logo: %s" % exc
        settings["logo"] = name
        error = _write_settings(settings)
        if error:
            return False, error
        if old and old != name:
            _remove_logo_file(old)
        return True, ""


def _remove_logo_file(name):
    # only ever inside DATA_DIR, and only a name we wrote
    if not re.match(r"^logo-[0-9a-f]{12}\.(png|jpg|jpeg|webp|gif)$", name or ""):
        return
    try:
        os.unlink(os.path.join(DATA_DIR, name))
    except OSError:
        pass


def logo_path():
    """(path, content type) of the stored logo, or (None, None)."""
    settings = load_settings()
    name = settings.get("logo") or ""
    if not name:
        return None, None
    if not re.match(r"^logo-[0-9a-f]{12}\.(png|jpg|jpeg|webp|gif)$", name):
        return None, None
    ext = os.path.splitext(name)[1].lower()
    path = os.path.join(DATA_DIR, name)
    if not os.path.isfile(path):
        return None, None
    return path, LOGO_TYPES.get(ext, "application/octet-stream")


# -------------------------------------------------------------- appearance ---
#
# The panel's own look: an accent colour, a text size and a typeface. Kept in
# settings.json and applied as a CSS override, so one person's change is what
# everyone sees - the same as the logo.

APPEARANCE_DEFAULT = {"accent": "#2fe6d2", "size": 15, "font": "outfit"}
APPEARANCE_SIZES = (13, 14, 15, 16, 17, 18)
APPEARANCE_FONTS = {
    "outfit": 'Outfit,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif',
    "system": 'system-ui,-apple-system,"Segoe UI",Roboto,sans-serif',
    "serif": 'Georgia,"Times New Roman",serif',
    "mono": 'ui-monospace,SFMono-Regular,Menlo,Consolas,monospace',
    "rounded": '"Nunito","Avenir Next",system-ui,sans-serif',
}


def _accent_ok(value):
    return bool(re.match(r"^#[0-9a-fA-F]{6}$", str(value or "").strip()))


def _lighter(hex_colour, amount=0.35):
    """A second accent for the gradients: pulled towards white."""
    r = int(hex_colour[1:3], 16)
    g = int(hex_colour[3:5], 16)
    b = int(hex_colour[5:7], 16)
    mix = lambda c: int(c + (255 - c) * amount)
    return "#%02x%02x%02x" % (mix(r), mix(g), mix(b))


def appearance_settings():
    """The stored appearance with defaults filled in."""
    settings = load_settings()
    theme = settings.get("theme") if isinstance(settings.get("theme"), dict) else {}
    out = dict(APPEARANCE_DEFAULT)
    if _accent_ok(theme.get("accent")):
        out["accent"] = theme["accent"].lower()
    try:
        size = int(theme.get("size", out["size"]))
        if size in APPEARANCE_SIZES:
            out["size"] = size
    except (TypeError, ValueError):
        pass
    if theme.get("font") in APPEARANCE_FONTS:
        out["font"] = theme["font"]
    return out


def save_appearance(accent=None, size=None, font=None):
    """Change the look. None leaves a value as it was. (ok, error)."""
    with _settings_lock:
        settings = load_settings()
        theme = dict(appearance_settings())
        if accent is not None:
            if not _accent_ok(accent):
                return False, "the accent colour must be #rrggbb"
            theme["accent"] = accent.strip().lower()
        if size is not None:
            try:
                value = int(size)
            except (TypeError, ValueError):
                return False, "the text size must be a number"
            if value not in APPEARANCE_SIZES:
                return False, ("text size must be one of %s"
                               % ", ".join(str(s) for s in APPEARANCE_SIZES))
            theme["size"] = value
        if font is not None:
            if font not in APPEARANCE_FONTS:
                return False, ("typeface must be one of: %s"
                               % ", ".join(APPEARANCE_FONTS))
            theme["font"] = font
        settings["theme"] = theme
        error = _write_settings(settings)
        return (not error), error


def appearance_payload():
    return {"theme": appearance_settings(), "sizes": list(APPEARANCE_SIZES),
            "fonts": list(APPEARANCE_FONTS)}


def appearance_css():
    """The CSS override a page gets, from the stored appearance."""
    theme = appearance_settings()
    accent = theme["accent"]
    family = APPEARANCE_FONTS.get(theme["font"], APPEARANCE_FONTS["system"])
    return (":root{--accent:%s;--accent2:%s}\n"
            "body{font-size:%dpx;font-family:%s}\n"
            ".btn-accent{background:%s}\n"
            % (accent, _lighter(accent), theme["size"], family, accent))


def demo_mode():
    """True when this instance says it is a public demo: SIXM_DEMO in the .env.

    It gates the *Demo login* card on Branding, the demo keys in the payload
    and the line printed on the public page, so an ordinary build carries none
    of it. Read through cfg() and re-read whenever the .env changes, so the flag
    takes effect without a restart. Anything else - absent, "no", "" - is off.
    """
    load_credentials()          # re-reads the .env when its mtime changed
    value = str(cfg("SIXM_DEMO", "")).strip().lower()
    return value in ("1", "yes", "true", "on")


def branding_payload():
    settings = load_settings()
    out = {
        "brand": settings["brand"],
        "tagline": settings["tagline"],
        "links": settings["links"],
        "has_logo": bool(settings["logo"]),
        "logo_url": ("/logo?v=" + settings["logo"].split("-")[-1].split(".")[0]
                     if settings["logo"] else ""),
    }
    if demo_mode():
        out["demo_user"] = settings["demo_user"]
        out["demo_pass"] = settings["demo_pass"]
    return out


# ------------------------------------------------------- host utilisation ---
#
# What the operator wants to see in a game-server panel: is this box coping.
# Read from /proc and statvfs - no dependency, no agent.

HOST = {
    "cpu_pct": None,
    "load1": None,
    "host_uptime": None,
    "mem_total": None,
    "mem_used": None,
    "mem_pct": None,
    "disk_total": None,
    "disk_used": None,
    "disk_pct": None,
    "container_cpu_pct": None,
    "container_mem": "",
    "container_mem_pct": None,
}
_cpu_prev = [None, None]      # idle, total


def _cpu_times():
    try:
        with open("/proc/stat", encoding="utf-8") as fh:
            parts = fh.readline().split()[1:]
        nums = [int(x) for x in parts]
        idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
        return idle, sum(nums[:8])
    except (OSError, ValueError, IndexError):
        return None, None


def sample_host():
    """One reading, merged into HOST. CPU needs two samples, so the first
    call only sets the baseline."""
    idle, total = _cpu_times()
    if idle is not None:
        prev_idle, prev_total = _cpu_prev
        _cpu_prev[0], _cpu_prev[1] = idle, total
        if prev_total is not None and total > prev_total:
            busy = (total - prev_total) - (idle - prev_idle)
            HOST["cpu_pct"] = round(100.0 * busy / (total - prev_total), 1)
    try:
        HOST["load1"] = round(os.getloadavg()[0], 2)
    except (OSError, AttributeError):
        pass
    try:
        with open("/proc/uptime", encoding="utf-8") as fh:
            HOST["host_uptime"] = int(float(fh.read().split()[0]))
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            info = {}
            for line in fh:
                key, _, rest = line.partition(":")
                info[key] = int(rest.split()[0]) * 1024
        total_mem = info.get("MemTotal")
        avail = info.get("MemAvailable", info.get("MemFree"))
        if total_mem and avail is not None:
            HOST["mem_total"] = total_mem
            HOST["mem_used"] = total_mem - avail
            HOST["mem_pct"] = round(100.0 * HOST["mem_used"] / total_mem, 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        target = DATA_DIR if os.path.isdir(DATA_DIR) else APP
        st = os.statvfs(target)
        total_disk = st.f_blocks * st.f_frsize
        used = (st.f_blocks - st.f_bavail) * st.f_frsize
        HOST["disk_total"] = total_disk
        HOST["disk_used"] = used
        HOST["disk_pct"] = (round(100.0 * used / total_disk, 1)
                            if total_disk else None)
    except OSError:
        pass


def sample_container():
    """CPU% and memory of the game server container (docker stats, one shot)."""
    out = docker("stats", "--no-stream", "--format",
                 "{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}", CONTAINER, timeout=15)
    if not out or "|" not in out:
        return
    parts = out.split("|")
    try:
        HOST["container_cpu_pct"] = float(parts[0].strip().rstrip("%"))
    except ValueError:
        HOST["container_cpu_pct"] = None
    if len(parts) > 1:
        HOST["container_mem"] = parts[1].strip()
    if len(parts) > 2:
        try:
            HOST["container_mem_pct"] = float(parts[2].strip().rstrip("%"))
        except ValueError:
            HOST["container_mem_pct"] = None


def host_payload():
    return dict(HOST)


def host_loop():
    """A thread of its own, so a slow docker stats never delays the console."""
    tick = 0
    while True:
        try:
            sample_host()
            if tick % 2 == 0:
                sample_container()
        except Exception:
            pass
        tick += 1
        time.sleep(5)


def build_number():
    try:
        with open(BUILD_FILE, encoding="utf-8") as fh:
            m = re.search(r"pub const BUILD: u32 = (\d+)", fh.read())
        return int(m.group(1)) if m else None
    except OSError:
        return None


def cert_fingerprint():
    """SHA-256 fingerprint of the server certificate, read with openssl."""
    try:
        out = subprocess.run(["openssl", "x509", "-in", CERT_FILE, "-noout",
                              "-fingerprint", "-sha256"],
                             capture_output=True, text=True, timeout=10)
        m = re.search(r"=([0-9A-F:]+)", out.stdout)
        return m.group(1) if m else ""
    except Exception:
        return ""


def run_marker(info=None):
    """The container run the dashboard is looking at, as a comparable string."""
    started = (info or container_info())["started"]
    return started.isoformat() if started else None


def poller():
    """Keep the cache fresh: the console commands every few seconds.

    Each ask names the reply it wants. The server prints "[stats] STATS" lines
    continuously while anyone is connected, so without `want` the first
    timestamped line after the command could be one of those, not the answer.
    """
    last_who = 0.0
    while True:
        try:
            reply = console_ask("players --json", want="players",
                                timeout=12)
            STATE["players"] = parse_players(reply)
            STATE["seen"] = time.time()
            STATE["error"] = "" if reply else "no reply from the server console"

            info = container_info()
            started = info.get("started")
            sessions_sync(STATE["players"], time.time(),
                          int(started.timestamp()) if started else None)
            history_sync(STATE["players"])

            run = run_marker()
            if run != STATE["run"]:
                # a new container run: the who/world/invite below came from the
                # old one, so re-read them now instead of in up to 30 s
                STATE["run"] = run
                last_who = 0.0

            now = time.time()
            if now - last_who > 30:
                who = parse_who(console_ask("who", want="who can join"))
                if who:
                    STATE["who"] = who
                if not STATE["invite"]:
                    STATE["invite"] = parse_invite(
                        console_ask("invite", want="connect sixm-"))
                world = parse_world(console_ask("world", want="ms a minute"))
                if world:
                    STATE["world"] = world
                snap = resources_snapshot(attempts=2)
                if snap is not None:
                    STATE["resources"] = {"at": time.time(), "total": snap[0],
                                          "list": snap[1]}
                STATE["fingerprint"] = cert_fingerprint()
                last_who = now
        except Exception as exc:            # never let this thread die
            STATE["error"] = "poller: %s" % exc
        time.sleep(5)


def public_host():
    """Where players connect. Configured, or the request's own Host header."""
    return PUBLIC_HOST or _request_host() or "localhost"


_request_host_ctx = threading.local()


def _request_host():
    return getattr(_request_host_ctx, "host", "") or ""


def players_now(info):
    """The player list, but only for the container run it was read in.

    A restart replaces the container. Until the poller has asked the new server
    (its first answer arrives a second or two after the console comes back) the
    names in STATE belong to the run that just ended, and reporting them would
    claim players are connected who are not - the exact thing that made two
    players look still connected after an update.
    """
    players = STATE["players"]
    if not players:
        return []
    run = run_marker(info)
    if STATE["run"] and run and run != STATE["run"]:
        return []
    return players


def players_with_sessions(players, now=None):
    """The player list with "since" and "connected_s" on each entry."""
    now = time.time() if now is None else now
    with _sessions_lock:
        since_by_key = dict(SESSIONS)
    out = []
    for p in players:
        entry = dict(p)
        since = since_by_key.get(p["key"])
        entry["since"] = int(since) if since else None
        entry["connected_s"] = int(now - since) if since else None
        ping = ping_for(p["id"], now)
        entry["ping_ms"] = ping["ms"] if ping else None
        entry["ping_lost"] = ping["lost"] if ping else None
        out.append(entry)
    return out


def status_payload():
    info = container_info()
    name, desc = read_toml_name()
    uptime = None
    if info["running"] and info["started"]:
        uptime = int((datetime.now(timezone.utc) - info["started"]).total_seconds())
    return {
        # the operator's own name: the panel prints this in its header, and it
        # is what the Name field edits (the credit is not part of it)
        "name": bare_server_name(name) or "FasterMP server",
        # what the game and the public page show: with SIXM_DEV=yes this ends
        # with the VC1Hosting credit
        "public_name": public_server_name(name),
        "description": desc,
        "online": bool(info["running"]),
        "uptime_seconds": uptime,
        "players": players_with_sessions(players_now(info)),
        "player_count": len(players_now(info)),
        "who": STATE["who"],
        "invite": STATE["invite"],
        "world": STATE["world"],
        "address": "%s:%d" % (public_host(), GAME_PORT),
        "fingerprint": STATE["fingerprint"],
        "build": build_number(),
        "console_seen_ago": int(time.time() - STATE["seen"]) if STATE["seen"] else None,
        "error": STATE["error"],
        "config": config_snapshot(),
        "branding": branding_payload(),
        "backup": backup_summary(),
    }


# ------------------------------------------------------------ moderation ---
#
# Bans and invitations, read with the moderation resource's own commands and
# printed by the server:
#
#   bans              Ban 3: Name, on 2026-12-15 by console: reason
#                     Nobody is banned. / No more bans.
#                     There are more: bans 5
#   whitelist         Whitelist on. / Whitelist off.
#                     Invitation 3: name / No invitations to show.
#                     More: whitelist 3
#   whitelist refused r3: name (2026-12-15 03:04:05 UTC) / No recent refusals.
#
# The answers are a few seconds old at worst - cached so a page refresh does
# not queue three console commands every time.

MODERATION = {"at": 0, "data": None}
_moderation_lock = threading.Lock()
MODERATION_TTL = 8

MOD_PREFIX_RE = re.compile(r"^\d\d:\d\d:\d\d\s+(?:\[[^\]]+\]\s+)?")


def _mod_line(line):
    """Strip the timestamp and the "[moderation] " prefix the resource adds."""
    return MOD_PREFIX_RE.sub("", line).strip()


BAN_LINE_RE = re.compile(r"^Ban (\d+): (.*?), on (\d{4}-\d\d-\d\d) by (.*?): (.*)$")
BAN_MORE_RE = re.compile(r"^There are more: bans (\d+)$")
INVITE_LINE_RE = re.compile(r"^Invitation (\d+): (.*)$")
INVITE_MORE_RE = re.compile(r"^More: whitelist (\d+)$")
REFUSED_LINE_RE = re.compile(
    r"^r(\d+): (.*?) \((\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d) UTC\)$")


def parse_bans_reply(reply):
    """The `bans` reply -> {"items", "more_after", "warning"}."""
    out = {"items": [], "more_after": None, "warning": ""}
    for line in (reply or "").splitlines():
        text = _mod_line(line)
        if not text:
            continue
        if text.startswith("WARNING:"):
            out["warning"] = text
            continue
        m = BAN_LINE_RE.match(text)
        if m:
            out["items"].append({"number": int(m.group(1)), "name": m.group(2),
                                 "date": m.group(3), "by": m.group(4),
                                 "reason": m.group(5)})
            continue
        m = BAN_MORE_RE.match(text)
        if m:
            out["more_after"] = int(m.group(1))
    return out


def parse_whitelist_reply(reply):
    """The `whitelist` reply -> {"on", "items", "more_after", "warning", "note"}."""
    out = {"on": False, "items": [], "more_after": None, "warning": "",
           "note": ""}
    for line in (reply or "").splitlines():
        text = _mod_line(line)
        if not text:
            continue
        if text.startswith("WARNING:"):
            out["warning"] = text
            continue
        if text.startswith("Whitelist on"):
            out["on"] = True
            continue
        if text.startswith("Whitelist off"):
            out["on"] = False
            continue
        m = INVITE_LINE_RE.match(text)
        if m:
            out["items"].append({"number": int(m.group(1)), "name": m.group(2)})
            continue
        m = INVITE_MORE_RE.match(text)
        if m:
            out["more_after"] = int(m.group(1))
            continue
        if text.startswith("No invitations"):
            continue
        out["note"] = text if not out["note"] else out["note"] + " " + text
    return out


def parse_refused_reply(reply):
    """The `whitelist refused` reply -> recent refusals."""
    out = []
    for line in (reply or "").splitlines():
        text = _mod_line(line)
        m = REFUSED_LINE_RE.match(text)
        if m:
            out.append({"number": int(m.group(1)), "name": m.group(2),
                        "date": m.group(3), "utc": m.group(4)})
    return out


def moderation_payload(force=False):
    """Bans, invitations and refusals, from the server console (cached)."""
    now = time.time()
    with _moderation_lock:
        cached = MODERATION["data"]
        if (not force and cached and now - MODERATION["at"] < MODERATION_TTL):
            return cached
    info = container_info()
    if not info["running"]:
        return {"ok": False, "error": "the server is not running",
                "bans": {"items": [], "more_after": None, "warning": ""},
                "whitelist": {"on": False, "items": [], "more_after": None,
                              "warning": "", "note": ""},
                "refused": [], "at": int(now)}
    bans = parse_bans_reply(console_ask("bans", want=("Ban ", "banned", "bans"), timeout=12))
    wl = parse_whitelist_reply(console_ask("whitelist", want=("Whitelist", "Invitation",
                                                             "invitations"), timeout=12))
    refused_reply = console_ask("whitelist refused",
                                want=("Whitelist", "refusals"), timeout=12)
    refused = parse_refused_reply(refused_reply)
    # the refused reply shares the "Whitelist on/off" header - keep the state
    # from the plain whitelist reply, which is the one that carried the list
    if "Whitelist on" in (refused_reply or "") and not wl["on"]:
        wl["on"] = True
    data = {"ok": True, "error": "", "bans": bans, "whitelist": wl,
            "refused": refused, "at": int(time.time())}
    with _moderation_lock:
        MODERATION.update(at=time.time(), data=data)
    return data


# ---------------------------------------------------------------- conlog ---
#
# The console output, for the Console tab. A tail of console.out that keeps
# every line (the chat tail only keeps chat), tagged so the interface can hide
# the [stats] flood, plus a search over the whole file.

CONSOLE_MAX = 3000                 # lines kept in memory
CONSOLE_LINE_MAX = 640             # characters kept per line
CONSOLE_TAIL_DEFAULT = 400         # lines returned when a client starts fresh
CONSOLE_BACKFILL_MAX = 64 << 20
CONLOG = {"lines": [], "seq": 0, "partial": b"", "pos": None}
_conlog_lock = threading.Lock()
_conlog_read_lock = threading.Lock()

CONSOLE_LINE_RE = re.compile(r"^(\d\d:\d\d:\d\d)\s?(.*)$")



# Per-player round trip, from the server's own "lines:" line, printed about
# once a minute (crates/larp-net/src/server.rs, WORLD_EVERY):
#   lines: #8 19 ms (least 16), 0.1 % lost, up to 76.9 Mbit/s; #25 154 ms ...
# The Luau side cannot report this (GetPlayerPing is always 0), so this line
# is the only source.
PING_RE = re.compile(
    r"#(\d+) (\d+) ms \(least (\d+)\), ([\d.]+) % lost, up to ([\d.]+) Mbit/s")
PING_STALE_S = 180      # the line comes a minute apart; three misses and it is old
PINGS = {}              # player id -> {"ms", "min", "lost", "mbps", "at"}
_pings_lock = threading.Lock()


def remember_pings(line, now=None):
    """Record every player's round trip from one console "lines:" line."""
    if "lines: #" not in line:
        return 0
    found = PING_RE.findall(line)
    if not found:
        return 0
    now = time.time() if now is None else now
    with _pings_lock:
        for pid, ms, least, lost, mbps in found:
            PINGS[int(pid)] = {"ms": int(ms), "min": int(least),
                               "lost": float(lost), "mbps": float(mbps), "at": now}
    return len(found)


def ping_for(pid, now=None):
    """One player's last reported round trip, or None when there is none yet."""
    now = time.time() if now is None else now
    with _pings_lock:
        p = PINGS.get(pid)
    if not p or now - p["at"] > PING_STALE_S:
        return None
    return p


def parse_console_line(line):
    """One console line -> {"t", "text", "k"}.

    k says what sort of line it is, so the interface can filter:
      "stats" - a [stats] STATS line (the flood while players are on)
      "chat"  - a chat resource line
      "out"   - anything else the server printed
    """
    line = line.replace("\x00", "").rstrip()
    if not line:
        return None
    m = CONSOLE_LINE_RE.match(line)
    clock, text = (m.group(1), m.group(2)) if m else ("", line)
    if len(text) > CONSOLE_LINE_MAX:
        text = text[:CONSOLE_LINE_MAX - 1] + "\u2026"
    if "[stats] STATS" in line:
        kind = "stats"
    elif "[chat]" in line:
        kind = "chat"
    else:
        kind = "out"
    if "lines: #" in line:
        remember_pings(line)
    return {"t": clock, "text": text, "k": kind}


def _conlog_add(entry):
    with _conlog_lock:
        CONLOG["seq"] += 1
        entry = dict(entry, seq=CONLOG["seq"])
        CONLOG["lines"].append(entry)
        if len(CONLOG["lines"]) > CONSOLE_MAX:
            del CONLOG["lines"][:-CONSOLE_MAX]
    return entry


def _conlog_lines(blob):
    out = []
    for raw in blob.decode("utf-8", "replace").splitlines():
        entry = parse_console_line(raw)
        if entry:
            out.append(entry)
    return out


def _conlog_backfill_locked():
    """First read: the last CONSOLE_MAX lines of the file."""
    try:
        size = os.path.getsize(CONSOLE_OUT)
    except OSError:
        return 0
    window = 1 << 20
    entries = []
    while True:
        start = max(0, size - window)
        try:
            with open(CONSOLE_OUT, "rb") as fh:
                fh.seek(start)
                blob = fh.read(size - start)
        except OSError:
            return 0
        if start > 0:
            nl = blob.find(b"\n")
            blob = blob[nl + 1:] if nl >= 0 else b""
        entries = _conlog_lines(blob)
        if len(entries) >= CONSOLE_MAX or start == 0 or window >= CONSOLE_BACKFILL_MAX:
            break
        window *= 4
    with _conlog_lock:
        CONLOG["lines"] = []
        CONLOG["seq"] = 0
    for entry in entries[-CONSOLE_MAX:]:
        _conlog_add(entry)
    with _conlog_lock:
        CONLOG["pos"] = size
        CONLOG["partial"] = b""
    return len(entries[-CONSOLE_MAX:])


def _conlog_read_locked():
    """Read what has been appended since the last read."""
    try:
        size = os.path.getsize(CONSOLE_OUT)
    except OSError:
        return 0
    with _conlog_lock:
        pos = CONLOG["pos"] or 0
        if size < pos:                       # truncated or rotated
            pos = 0
            CONLOG["partial"] = b""
    if size == pos:
        return 0
    try:
        with open(CONSOLE_OUT, "rb") as fh:
            fh.seek(pos)
            blob = fh.read()
    except OSError:
        return 0
    with _conlog_lock:
        data = CONLOG["partial"] + blob
        cut = data.rfind(b"\n")
        if cut < 0:
            CONLOG["partial"] = data
            CONLOG["pos"] = pos + len(blob)
            return 0
        CONLOG["partial"] = data[cut + 1:]
        CONLOG["pos"] = pos + len(blob)
    entries = _conlog_lines(data[:cut])
    for entry in entries:
        _conlog_add(entry)
    return len(entries)


def console_read_new():
    """Bring the console buffer up to date. First call loads recent history."""
    with _conlog_read_lock:
        if CONLOG["pos"] is None:
            return _conlog_backfill_locked()
        return _conlog_read_locked()


def console_tail_loop():
    """Watch the console log. One second is plenty."""
    while True:
        try:
            console_read_new()
        except Exception as exc:             # never let this thread die
            print("console tail: %s" % exc, flush=True)
        time.sleep(1)


def console_payload(since=0, tail=CONSOLE_TAIL_DEFAULT):
    """Lines for the Console tab. since=0 gives the last `tail` lines."""
    console_read_new()
    with _conlog_lock:
        lines = CONLOG["lines"]
        total = CONLOG["seq"]
        if since:
            out = [ln for ln in lines if ln["seq"] > since]
        else:
            try:
                n = max(1, min(int(tail), CONSOLE_MAX))
            except (TypeError, ValueError):
                n = CONSOLE_TAIL_DEFAULT
            out = lines[-n:]
    return {"lines": out, "next": total, "total": total,
            "kept": len(lines), "max": CONSOLE_MAX}


def console_search(query, limit=200):
    """Find a string in the whole console log, newest first.

    Reads the file backwards in growing chunks so it stops as soon as `limit`
    matches are found, instead of loading 30 MB of log.
    """
    q = (query or "").strip().lower()
    if not q:
        return {"query": "", "matches": [], "more": False}
    try:
        size = os.path.getsize(CONSOLE_OUT)
    except OSError:
        return {"query": query, "matches": [], "more": False}
    limit = max(1, min(int(limit or 200), 1000))
    matches = []
    more = False
    window = 1 << 20
    end = size
    while end > 0 and len(matches) < limit + 1:
        start = max(0, end - window)
        try:
            with open(CONSOLE_OUT, "rb") as fh:
                fh.seek(start)
                blob = fh.read(end - start)
        except OSError:
            break
        lines = blob.decode("utf-8", "replace").splitlines()
        if start > 0:
            # the first line is probably cut: drop it unless it is the start
            lines = lines[1:] if lines else lines
        for raw in reversed(lines):
            if q in raw.lower():
                entry = parse_console_line(raw)
                if entry:
                    matches.append(entry)
                    if len(matches) > limit:
                        more = True
                        break
        end = start
        window *= 2
    matches = matches[:limit]
    return {"query": query, "matches": matches, "more": more}


# ------------------------------------------------------------------- chat ---
#
# The game's chat reaches us the only way anything does: the console log. A
# tail reads console.out as it grows and picks the "[chat] ..." lines out of it.
# Whispers are not printed by the game at all, so they cannot appear here.

CHAT_MAX = 500                 # messages kept in memory
CHAT_BACKFILL_MAX = 64 << 20   # furthest back to scan the log on start
CHAT = {"messages": [], "seq": 0, "partial": b"", "pos": None}
_chat_lock = threading.Lock()          # guards CHAT
_chat_read_lock = threading.Lock()     # one reader of the file at a time

# "<HH:MM:SS> [chat] <the chat resource's own print>" - the prefix is the
# resource name in square brackets (see resources.rs), "chat" is upstream's.
CHAT_LINE_RE = re.compile(r"^(\d\d:\d\d:\d\d)\s+\[chat\]\s?(.*)$")
CHAT_NEAR_RE = re.compile(r"^(.*?)\s+\(near,\s*(\d+)\s+heard\):\s?(.*)$")


CHAT_TAG_RE = re.compile(r"^\[([^\[\]]{1,32})\]\s+(.+)$")


def _chat_tag(text):
    """Split a leading "[Admin] " off: -> (tag, rest). No tag -> ("", text).

    FasterMP 192 puts the admin's tag in front of their name on every line it
    prints (the [admin_tag] table in server.toml, on by default):
      "[Admin] Ann: hello", "* [Admin] Ann waves", "[Admin] Ann (near, 2 heard): psst"
    The tag is pulled out so the panel can show it as a badge and the name
    stays the name.
    """
    m = CHAT_TAG_RE.match(text or "")
    if not m:
        return "", text or ""
    return m.group(1).strip(), m.group(2)


def parse_chat_line(line):
    """One console line -> a message dict, or None if it is not a chat line.

    Shapes, all printed by resources/chat/server.luau:
      "alice: hello"                  everyone
      "* alice waves"                 /me
      "alice (near, 2 heard): psst"   /l - only players within 40 m
      "server: restarted"             /say
    An admin's line carries their tag first: "[Admin] alice: hello".
    """
    m = CHAT_LINE_RE.match(line)
    if not m:
        return None
    clock, body = m.group(1), m.group(2).rstrip()
    if not body:
        return None
    if body.startswith("* "):
        tag, rest = _chat_tag(body[2:])
        who, sep, text = rest.partition(" ")
        out = {"time": clock, "kind": "me", "author": who,
               "text": text if sep else ""}
        if tag:
            out["tag"] = tag
        return out
    m = CHAT_NEAR_RE.match(body)
    if m:
        tag, who = _chat_tag(m.group(1).strip())
        out = {"time": clock, "kind": "near", "author": who.strip(),
               "text": m.group(3), "heard": int(m.group(2))}
        if tag:
            out["tag"] = tag
        return out
    tag, rest = _chat_tag(body)
    who, sep, text = rest.partition(": ")
    if not sep or not who or len(who) > 64:
        return None
    kind = "server" if who == "server" else "say"
    out = {"time": clock, "kind": kind, "author": who, "text": text}
    if tag:
        out["tag"] = tag
    return out


def _chat_date(clock, now=None):
    """A unix time for a "HH:MM:SS" from the log.

    The console line carries no date, so the day is taken from the clock: today
    at that time, or yesterday when that would be in the future (a line from
    just before midnight read just after it).
    """
    now = time.time() if now is None else now
    lt = time.localtime(now)
    try:
        hh, mm, ss = (int(x) for x in clock.split(":"))
    except ValueError:
        return int(now)
    day = time.struct_time((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, ss,
                            lt.tm_wday, lt.tm_yday, -1))
    stamp = int(time.mktime(day))
    if stamp > now + 60:
        stamp -= 86400
    return stamp


def _chat_add(message, now=None):
    """Append one message to the ring buffer (caller need not hold a lock)."""
    message = dict(message, ts=_chat_date(message["time"], now))
    with _chat_lock:
        CHAT["seq"] += 1
        message["seq"] = CHAT["seq"]
        CHAT["messages"].append(message)
        if len(CHAT["messages"]) > CHAT_MAX:
            del CHAT["messages"][:-CHAT_MAX]
    return message


def _chat_backfill_locked(now=None):
    """Fill the buffer with recent chat by scanning console.out backwards.

    The log is mostly [stats] lines, so one fixed window is not enough: the last
    400 kB held no chat at all once three players were on. The window starts at
    1 MB and grows fourfold until CHAT_MAX messages have been found (or the
    start of the file, or CHAT_BACKFILL_MAX). Every pass re-reads from a start
    aligned to a newline, so no line is cut in half. Caller holds the read lock.
    """
    try:
        size = os.path.getsize(CONSOLE_OUT)
    except OSError:
        return 0
    window = 1 << 20
    found = []
    while True:
        start = max(0, size - window)
        try:
            with open(CONSOLE_OUT, "rb") as fh:
                fh.seek(start)
                blob = fh.read(size - start)
        except OSError:
            return 0
        if start > 0:
            nl = blob.find(b"\n")
            blob = blob[nl + 1:] if nl >= 0 else b""
        text = blob.decode("utf-8", "replace")
        found = []
        for raw in text.splitlines():
            message = parse_chat_line(raw.rstrip("\r").replace("\x00", ""))
            if message:
                found.append(message)
        if len(found) >= CHAT_MAX or start == 0 or window >= CHAT_BACKFILL_MAX:
            break
        window *= 4
    with _chat_lock:
        CHAT["messages"] = []
        CHAT["seq"] = 0
    for message in found[-CHAT_MAX:]:
        _chat_add(message, now)
    with _chat_lock:
        CHAT["pos"] = size
        CHAT["partial"] = b""
    return min(len(found), CHAT_MAX)


def _chat_read_locked(now=None):
    """Read what has been appended since CHAT["pos"]. Caller holds the lock."""
    try:
        size = os.path.getsize(CONSOLE_OUT)
    except OSError:
        return 0
    with _chat_lock:
        pos = CHAT["pos"] or 0
        if size < pos:                      # the log was truncated or rotated
            pos = 0
            CHAT["partial"] = b""
    if size == pos:
        return 0
    try:
        with open(CONSOLE_OUT, "rb") as fh:
            fh.seek(pos)
            blob = fh.read()
    except OSError:
        return 0
    added = []
    with _chat_lock:
        data = CHAT["partial"] + blob
        cut = data.rfind(b"\n")
        if cut < 0:
            CHAT["partial"] = data           # a line still arriving
            CHAT["pos"] = pos + len(blob)
            return 0
        CHAT["partial"] = data[cut + 1:]
        CHAT["pos"] = pos + len(blob)
    text = data[:cut].decode("utf-8", "replace")
    for raw in text.splitlines():
        message = parse_chat_line(raw.rstrip("\r").replace("\x00", ""))
        if message:
            added.append(message)
    for message in added:
        _chat_add(message, now)
    return len(added)


def chat_read_new(now=None):
    """Bring the buffer up to date. First call loads recent history."""
    with _chat_read_lock:
        if CHAT["pos"] is None:
            return _chat_backfill_locked(now)
        return _chat_read_locked(now)


def chat_tail_loop():
    """Watch the console log for chat lines. One second is plenty."""
    while True:
        try:
            chat_read_new()
        except Exception as exc:            # never let this thread die
            print("chat tail: %s" % exc, flush=True)
        time.sleep(1)


def chat_payload(since=0):
    with _chat_lock:
        messages = [m for m in CHAT["messages"] if m["seq"] > int(since or 0)]
        total = CHAT["seq"]
    return {"messages": messages, "next": total, "total": total,
            "limit": CHAT_MAX}


# -------------------------------------------------------------- resources ---
#
# The resource folder: what is on disk, whether the server has it running, and
# the on/off switch. On = autostart in resource.toml (what loads at boot) plus
# `start <name>` now; off = autostart off plus `stop <name>` now.

RES_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RES_HEAD_RE = re.compile(r"(\d+) resources in (.+)$")
RES_RUN_RE = re.compile(
    r"^\s{2}(?P<name>[A-Za-z0-9_-]+)(?: (?P<ver>[^:]*))?: running"
    r"(?P<client>, sent to players)?, (?P<kib>\d+) KiB"
    r"(?: \((?P<desc>.*)\))?, generation (?P<gen>\d+)")
RES_STOP_RE = re.compile(
    r"^\s{2}(?P<name>[A-Za-z0-9_-]+): stopped(?P<autooff> \(autostart off\))?\s*$")


def parse_resources_reply(reply):
    """The `resources` reply -> (declared total, [{name, running, ...}]).

    JSON first (build 192: name, running, version, kib); otherwise the plain
    text, which also carries description, generation and whether the resource
    sends client files. The JSON has none of those three - description and
    has_client come from the resource.toml on disk instead, and generation is
    left unknown.
    """
    data = status_json(reply)
    if data is not None and isinstance(data.get("resources"), list):
        out = []
        for r in data["resources"]:
            if not isinstance(r, dict) or not r.get("name"):
                continue
            kib = r.get("kib")
            out.append({"name": str(r["name"]),
                        "version": str(r.get("version") or "").strip(),
                        "running": bool(r.get("running")),
                        "memory_kib": (int(kib)
                                       if isinstance(kib, (int, float)) else None),
                        "has_client": None,
                        "description": "",
                        "generation": None})
        return len(out), out
    declared = None
    out = []
    for line in (reply or "").splitlines():
        if declared is None:
            h = RES_HEAD_RE.search(line)
            if h:
                declared = int(h.group(1))
                continue
        m = RES_RUN_RE.match(line)
        if m:
            out.append({"name": m.group("name"),
                        "version": (m.group("ver") or "").strip(),
                        "running": True,
                        "has_client": bool(m.group("client")),
                        "memory_kib": int(m.group("kib")),
                        "description": (m.group("desc") or ""),
                        "generation": int(m.group("gen"))})
            continue
        m = RES_STOP_RE.match(line)
        if m:
            out.append({"name": m.group("name"), "running": False,
                        "autostart_off": bool(m.group("autooff"))})
    return declared, out


def resources_snapshot(attempts=3):
    """Ask the console for the resource list. Returns (total, list) or None.

    `resources --json` is asked first (build 192, one line). An older build
    answers that with its plain list, and `want` matches either form, so this
    is still one round trip. The plain answer arrives as one multi-line print,
    so a read can catch only part of it; the header says how many lines there
    should be, and a short answer is asked again.
    """
    best = None
    for _ in range(max(1, attempts)):
        reply = console_ask("resources --json",
                            want=("sixm_status", "resources in"), timeout=12)
        if not reply:
            continue
        declared, items = parse_resources_reply(reply)
        if declared is None:
            continue
        if best is None or len(items) > len(best[1]):
            best = (declared, items)
        if len(items) >= declared:
            break
        time.sleep(0.4)
    return best


def resource_inventory():
    """What is in the resource folder, from disk. {name: {...}}"""
    out = {}
    try:
        names = sorted(os.listdir(RESOURCES_DIR))
    except OSError:
        return out
    for name in names:
        if not RES_NAME_RE.match(name):
            continue
        path = os.path.join(RESOURCES_DIR, name)
        if not os.path.isdir(path):
            continue
        toml_path = os.path.join(path, "resource.toml")
        if os.path.isfile(toml_path):
            try:
                with open(toml_path, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError:
                text = ""
            auto = toml_get(text, None, "autostart")
            clients = toml_get(text, None, "client_scripts") or ""
            out[name] = {
                "name": name,
                "kind": "sixm",
                "toggleable": True,
                "version": toml_get(text, None, "version") or "",
                "description": toml_get(text, None, "description") or "",
                # the --json list does not say this; the manifest does
                "has_client": bool(toml_get(text, None, "ui_page"))
                or clients.strip() not in ("", "[]"),
                "autostart": (auto or "true").strip().lower() != "false",
            }
        elif any(os.path.isfile(os.path.join(path, f)) for f in
                 ("fxmanifest.lua", "__resource.lua")):
            # a FiveM-style resource has no resource.toml and no autostart
            out[name] = {"name": name, "kind": "fivem", "toggleable": False,
                         "version": "", "description": "", "autostart": True}
    return out


def resources_payload():
    """Disk inventory merged with the live status from the console."""
    inv = resource_inventory()
    info = container_info()
    live = STATE.get("resources") or {}
    fresh = bool(info["running"] and live and
                 time.time() - live.get("at", 0) < 90)
    running = {r["name"]: r for r in live.get("list", [])} if fresh else {}
    rows = []
    for name in sorted(inv):
        entry = dict(inv[name])
        live_row = running.get(name)
        if fresh:
            entry["running"] = bool(live_row and live_row.get("running"))
            if live_row:
                if live_row.get("running"):
                    entry["version"] = (live_row.get("version")
                                        or entry["version"])
                    entry["memory_kib"] = live_row.get("memory_kib")
                    if live_row.get("generation") is not None:
                        entry["generation"] = live_row["generation"]
                    if live_row.get("has_client") is not None:
                        entry["has_client"] = live_row["has_client"]
                if live_row.get("description"):
                    entry["description"] = live_row["description"]
        else:
            entry["running"] = None          # server down: status unknown
        rows.append(entry)
    return {"dir": RESOURCES_DIR, "server_running": bool(info["running"]),
            "status_age": (int(time.time() - live["at"])
                           if live.get("at") else None),
            "total": len(rows), "resources": rows}


def _resource_set_autostart(path, enabled):
    """Write autostart into a resource.toml, leaving the rest alone."""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    rendered = "true" if enabled else "false"
    if re.search(r"^\s*autostart\s*=", text, re.M):
        new = toml_set(text, None, "autostart", rendered)
    else:
        keys = re.findall(r"^([A-Za-z0-9_-]+)\s*=", text, re.M)
        if keys:
            # sit under the last setting, so the file stays readable
            new = toml_set(text, None, "autostart", rendered, after=keys[-1])
        else:
            # nothing to sit under: end of the preamble, above any [section]
            lines = text.splitlines(True)
            at = next((i for i, ln in enumerate(lines)
                       if ln.lstrip().startswith("[")), len(lines))
            lines.insert(at, "autostart = %s\n" % rendered)
            new = "".join(lines)
    if new != text:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(new)


def resource_refresh():
    """Ask the server to look at its resources folder again. (ok, message, error).

    The console's `refresh` re-reads the folder, so a resource that was put
    there outside the panel (or removed) shows up; then the list is asked for
    again for the live status. With the server down there is nothing to ask -
    the inventory on disk is still listed.
    """
    if not container_info()["running"]:
        return True, "the server is not running - listed from disk", ""
    reply = console_ask("refresh", want=("resources:",), timeout=15)
    if reply is None:
        return False, "", "no reply from the server console"
    snap = resources_snapshot(attempts=2)
    if snap is not None:
        STATE["resources"] = {"at": time.time(), "total": snap[0],
                              "list": snap[1]}
    return True, reply.strip(), ""


def resource_lifecycle(name, op):
    """Start, stop or restart one resource now (no change to autostart)."""
    name = str(name or "").strip()
    if not RES_NAME_RE.match(name):
        return False, "", "not a resource name: %r" % name
    if op not in ("start", "stop", "restart"):
        return False, "", "unknown resource op: %s" % op
    if not container_info()["running"]:
        return False, "", "the server is not running"
    wants = {"start": ("started", "is running", "not started"),
             "stop": ("stopped", "not running"),
             "restart": ("restarted", "started", "not started")}[op]
    reply = console_ask("%s %s" % (op, name), want=wants, timeout=20)
    if reply is None:
        return False, "", "no reply from the server console"
    snap = resources_snapshot(attempts=2)
    if snap is not None:
        STATE["resources"] = {"at": time.time(), "total": snap[0],
                              "list": snap[1]}
    text = reply.strip()
    bad = ("not started", "is no resource", "is not running")
    ok = not any(b in text for b in bad)
    return ok, ("%s %s\n%s" % (name, op, text)).strip() if ok else "", \
        ("" if ok else text)


def set_resource_enabled(name, enabled):
    """Turn one resource on or off. Returns (ok, message, error).

    Writes the autostart flag (that is what a restart reads) and, when the
    server is up, starts or stops the resource now so the switch has an effect
    straight away.
    """
    name = str(name or "").strip()
    if not RES_NAME_RE.match(name):
        return False, "", "not a resource name: %r" % name
    path = os.path.join(RESOURCES_DIR, name, "resource.toml")
    if not os.path.isfile(path):
        return False, "", "%s has no resource.toml, so it cannot be turned off" % name
    try:
        _resource_set_autostart(path, enabled)
    except OSError as exc:
        return False, "", "could not write %s: %s" % (path, exc)

    reply = ""
    info = container_info()
    if info["running"]:
        if enabled:
            reply = console_ask("start " + name,
                                want=("started", "restarted", "not started"),
                                timeout=15)
        else:
            reply = console_ask("stop " + name,
                                want=("stopped", "not running"), timeout=15)
        if reply is None:
            reply = "no reply from the server console"
        snap = resources_snapshot(attempts=2)
        if snap is not None:
            STATE["resources"] = {"at": time.time(), "total": snap[0],
                                  "list": snap[1]}
    state = "enabled" if enabled else "disabled"
    message = ("%s %s (autostart %s)%s"
               % (name, state, "on" if enabled else "off",
                  ("\n" + reply.strip()) if reply.strip() else ""))
    return True, message, ""

# ------------------------------------------------------------ file manager ---
#
# The server's data directory: the folder the container sees as /data
# (server.toml, admins.txt, the resources and the stores they keep, the
# certificate and its key). Files can be listed, read, edited, created,
# uploaded and deleted from the Files tab, with two lines drawn:
#
#   * a *.key file is listed but never read, written or deleted - the server's
#     private key is its identity, and a panel does not need it;
#   * nothing outside that folder can be named. Every path is resolved and
#     checked against the root, so a ".." or a symlink pointing somewhere else
#     cannot get out of it (and such a symlink is not listed at all).
#
# Writes keep the ownership of the file they replace, or take the folder's own:
# the container runs as its own account and a resource writes its own
# store.json beside its scripts, so a file left owned by root would break it.

FILE_MAX_ENTRIES = 400                 # per folder, then "and N more"
FILE_MAX_READ = 256 * 1024             # bytes shown for one text file
FILE_MAX_WRITE = 1024 * 1024           # bytes accepted for one save or upload
FILE_NAME_MAX = 64
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9._\-]+$")
FILE_LOCKED_SUFFIX = ".key"            # listed, never read or changed


def _files_root():
    return os.path.realpath(SERVER_DATA)


def _files_target(rel):
    """A request path -> (absolute, "a/b/c") inside the data folder, or None."""
    rel = (rel or "").strip().strip("/")
    parts = []
    for seg in rel.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            return None
        parts.append(seg)
    root = _files_root()
    full = os.path.realpath(os.path.join(root, *parts))
    if full != root and not full.startswith(root + os.sep):
        return None
    return full, "/".join(parts)


def files_locked(name):
    """A key file: listed, never shown."""
    return str(name or "").lower().endswith(FILE_LOCKED_SUFFIX)


FILE_EXPORT_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def files_export_name():
    """A readable file name for the archive: <instance>-files-<date>.zip."""
    pub = (cfg("SIXM_PUBLIC_HOST", "") or "").split(".")[0]
    if not pub:
        pub = os.path.basename(os.path.dirname(BASE_DIR)) or "instance"
    pub = FILE_EXPORT_NAME_RE.sub("-", pub).strip("-") or "instance"
    return "%s-files-%s.zip" % (pub, time.strftime("%Y%m%d-%H%M"))


def files_export(include_keys=False):
    """The whole data folder as a zip. (bytes, name, counts, error).

    Everything the Files tab can see, at every depth - and the same rule about
    a .key file: it is left out unless include_keys is set, because the tab
    never hands a key out.
    """
    root = SERVER_DATA
    if not os.path.isdir(root):
        return b"", "", {}, "no server directory at %s" % root
    buf = io.BytesIO()
    files = 0
    skipped = 0
    total = 0
    try:
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for base, dirs, names in os.walk(root, followlinks=False):
                dirs[:] = sorted(d for d in dirs
                                 if not os.path.islink(os.path.join(base, d)))
                for name in sorted(names):
                    full = os.path.join(base, name)
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    if files_locked(name) and not include_keys:
                        skipped += 1
                        continue
                    rel = os.path.relpath(full, root).replace(os.sep, "/")
                    try:
                        zf.write(full, rel)
                    except OSError:
                        continue
                    files += 1
                    total += os.path.getsize(full)
    except (OSError, zipfile.BadZipFile) as exc:
        return b"", "", {}, "could not pack %s: %s" % (root, exc)
    return buf.getvalue(), files_export_name(), {
        "files": files, "bytes": total, "keys_left_out": skipped}, ""


FTP_FILE = os.path.join(DATA_DIR, "ftp.json")


def ftp_payload():
    """The instance's SFTP account, as the host wrote it to data/ftp.json.

    One account per instance, made by sixm-sftp-account.sh: it is chrooted to
    the server's data folder and named after the instance. The password is in
    the file (0600) because this card has to show it - so this answer is for
    an admin only."""
    out = {"ok": True, "configured": False, "protocol": "sftp",
           "host": public_host(), "port": 2222, "path": "/data",
           "user": "", "password": "", "updated": None}
    try:
        with open(FTP_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return out
    if not isinstance(data, dict):
        return out
    out["user"] = str(data.get("user") or "")
    out["password"] = str(data.get("password") or "")
    out["path"] = str(data.get("path") or "/data")
    try:
        out["port"] = int(data.get("port") or 2222)
    except (TypeError, ValueError):
        out["port"] = 2222
    out["updated"] = data.get("updated")
    out["configured"] = bool(out["user"] and out["password"])
    return out


def files_list(rel):
    """One folder of the server's data directory."""
    target = _files_target(rel)
    if target is None:
        return {"ok": False, "error": "not a path inside the server's data folder",
                "root": "server data"}
    full, shown = target
    try:
        names = sorted(os.listdir(full))
    except OSError as exc:
        return {"ok": False, "error": "cannot read /%s: %s" % (shown, exc),
                "path": shown, "root": "server data"}
    root = _files_root()
    entries, more = [], 0
    for name in names:
        p = os.path.join(full, name)
        real = os.path.realpath(p)
        if real != root and not real.startswith(root + os.sep):
            continue                      # a symlink out of the folder
        try:
            st = os.stat(real)
        except OSError:
            continue
        is_dir = os.path.isdir(real)
        if len(entries) >= FILE_MAX_ENTRIES:
            more += 1
            continue
        entry = {"name": name, "kind": "dir" if is_dir else "file",
                 "size": 0 if is_dir else st.st_size, "mtime": int(st.st_mtime)}
        if not is_dir and files_locked(name):
            entry["locked"] = True
        entries.append(entry)
    entries.sort(key=lambda e: (e["kind"] != "dir", e["name"].lower()))
    parent = ""
    if shown:
        parent = shown.rsplit("/", 1)[0] if "/" in shown else ""
    return {"ok": True, "path": shown, "parent": parent, "root": "server data",
            "entries": entries, "more": more}


def files_read(rel):
    """One text file of the server's data directory, capped."""
    target = _files_target(rel)
    if target is None:
        return {"ok": False, "error": "not a path inside the server's data folder"}
    full, shown = target
    if os.path.isdir(full):
        return {"ok": False, "path": shown, "error": "/%s is a folder" % shown}
    if not os.path.isfile(full):
        return {"ok": False, "path": shown, "error": "/%s is not a file" % shown}
    if files_locked(os.path.basename(full)):
        return {"ok": False, "path": shown,
                "error": "a key file is listed but never shown"}
    try:
        size = os.path.getsize(full)
        with open(full, "rb") as fh:
            blob = fh.read(FILE_MAX_READ + 1)
    except OSError as exc:
        return {"ok": False, "path": shown, "error": "cannot read /%s: %s" % (shown, exc)}
    if b"\x00" in blob[:FILE_MAX_READ]:
        return {"ok": False, "path": shown, "size": size, "binary": True,
                "error": "binary file (%d bytes) - nothing to show" % size}
    truncated = len(blob) > FILE_MAX_READ
    return {"ok": True, "path": shown, "size": size, "truncated": truncated,
            "text": blob[:FILE_MAX_READ].decode("utf-8", "replace")}


def _files_name_ok(name):
    """One new name: 1-64 letters, digits, dot, dash, underscore."""
    name = str(name or "").strip()
    if not name or name in (".", "..") or len(name) > FILE_NAME_MAX:
        return False
    if "/" in name or "\\" in name or "\x00" in name:
        return False
    return bool(FILE_NAME_RE.match(name))


def _files_own(full, old=None, mode=None):
    """Give a path the owner of the file it replaces, or of the data folder.

    Only as root: the dashboard runs as root, the container does not.
    """
    if os.geteuid() != 0:
        return
    try:
        if old is not None:
            mode = old.st_mode & 0o7777
            os.chown(full, old.st_uid, old.st_gid)
        else:
            # a new file belongs with the folder it is in - resources/ is owned
            # by the container's own account, unlike the data folder itself
            near = os.stat(os.path.dirname(full) or _files_root())
            os.chown(full, near.st_uid, near.st_gid)
        if mode is not None:
            os.chmod(full, mode)
    except OSError:
        pass


def _files_put(full, blob, old=None):
    """Write bytes to one path, in one rename. Raises OSError."""
    folder = os.path.dirname(full) or "."
    fd, tmp = tempfile.mkstemp(prefix=".sixm-file-", dir=folder)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        _files_own(tmp, old, mode=0o644)
        os.replace(tmp, full)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _files_touch_resources(shown):
    """Tell the server to look at its resources folder again, after a change."""
    if not (shown == "resources" or shown.startswith("resources/")):
        return ""
    if not container_info()["running"]:
        return ""
    reply = console_ask("refresh", want=("resources:",), timeout=10)
    snap = resources_snapshot(attempts=2)
    if snap is not None:
        STATE["resources"] = {"at": time.time(), "total": snap[0],
                              "list": snap[1]}
    return (reply or "").strip().splitlines()[0] if reply else ""


def files_write(rel, text):
    """Save one text file (it may be a new one). (ok, message, error)."""
    target = _files_target(rel)
    if target is None:
        return False, "", "not a path inside the server's data folder"
    full, shown = target
    if not shown:
        return False, "", "give a file to write"
    if os.path.isdir(full):
        return False, "", "/%s is a folder" % shown
    name = os.path.basename(full)
    if files_locked(name):
        return False, "", "a key file is never written from the panel"
    if not _files_name_ok(name):
        return False, "", "%r is not a name this panel writes" % name
    if not isinstance(text, str):
        return False, "", "no text in the request"
    blob = text.encode("utf-8", "replace")
    if len(blob) > FILE_MAX_WRITE:
        return False, "", ("that is %d kB; the limit is %d kB"
                           % ((len(blob) + 1023) // 1024, FILE_MAX_WRITE // 1024))
    if b"\x00" in blob:
        return False, "", "a text file cannot hold a NUL byte"
    old = None
    try:
        old = os.stat(full)
    except OSError:
        old = None
    try:
        _files_put(full, blob, old)
    except OSError as exc:
        return False, "", "cannot write /%s: %s" % (shown, exc)
    note = _files_touch_resources(shown)
    message = "/%s saved (%d bytes)" % (shown, len(blob))
    return True, (message + ("\n" + note if note else "")), ""


def files_create(rel_dir, name, kind="file"):
    """A new empty file or folder in a folder. (ok, message, error)."""
    target = _files_target(rel_dir)
    if target is None:
        return False, "", "not a path inside the server's data folder"
    base, shown_dir = target
    if not os.path.isdir(base):
        return False, "", "/%s is not a folder" % (shown_dir or "/")
    name = str(name or "").strip()
    if not _files_name_ok(name):
        return False, "", ("a name is 1 to %d letters, digits, dot, dash or "
                           "underscore" % FILE_NAME_MAX)
    if kind not in ("file", "dir"):
        return False, "", "unknown kind: %s" % kind
    full = os.path.join(base, name)
    shown = (shown_dir + "/" + name) if shown_dir else name
    if os.path.exists(full):
        return False, "", "/%s already exists" % shown
    try:
        if kind == "dir":
            os.mkdir(full, 0o755)
            _files_own(full, None, mode=0o755)
        else:
            with open(full, "wb"):
                pass
            _files_own(full, None, mode=0o644)
    except OSError as exc:
        return False, "", "cannot create /%s: %s" % (shown, exc)
    note = _files_touch_resources(shown)
    message = "/%s %s created" % (shown, "folder" if kind == "dir" else "file")
    return True, (message + ("\n" + note if note else "")), ""


def files_upload(rel_dir, name, raw):
    """Put one uploaded file into a folder. (ok, message, error)."""
    target = _files_target(rel_dir)
    if target is None:
        return False, "", "not a path inside the server's data folder"
    base, shown_dir = target
    if not os.path.isdir(base):
        return False, "", "/%s is not a folder" % (shown_dir or "/")
    name = str(name or "").strip()
    if not _files_name_ok(name):
        return False, "", ("a name is 1 to %d letters, digits, dot, dash or "
                           "underscore" % FILE_NAME_MAX)
    if files_locked(name):
        return False, "", "a key file is never written from the panel"
    if not raw:
        return False, "", "no file in the request"
    if len(raw) > FILE_MAX_WRITE:
        return False, "", ("that file is %d kB; the limit is %d kB"
                           % ((len(raw) + 1023) // 1024, FILE_MAX_WRITE // 1024))
    full = os.path.join(base, name)
    if os.path.isdir(full):
        return False, "", "/%s is a folder" % name
    shown = (shown_dir + "/" + name) if shown_dir else name
    old = None
    try:
        old = os.stat(full)
    except OSError:
        old = None
    try:
        _files_put(full, raw, old)
    except OSError as exc:
        return False, "", "cannot write /%s: %s" % (shown, exc)
    note = _files_touch_resources(shown)
    message = "/%s %s (%d bytes)" % (shown,
                                     "replaced" if old is not None else "uploaded",
                                     len(raw))
    return True, (message + ("\n" + note if note else "")), ""


def files_delete(rel):
    """Delete a file, or a folder and everything in it. (ok, message, error)."""
    target = _files_target(rel)
    if target is None:
        return False, "", "not a path inside the server's data folder"
    full, shown = target
    if not shown:
        return False, "", "refusing to delete the server's data folder itself"
    if not os.path.exists(full):
        return False, "", "/%s does not exist" % shown
    if files_locked(os.path.basename(full)):
        return False, "", ("a key file is the server's identity - delete it "
                           "from a shell if you really mean to")
    if shown == "resources":
        return False, "", "delete the resources inside it, not the folder itself"
    was_dir = os.path.isdir(full)
    parts = shown.split("/")
    note = ""
    if was_dir and len(parts) == 2 and parts[0] == "resources":
        # a resource folder: take it off the server before its files go
        if container_info()["running"]:
            reply = console_ask("stop " + parts[1],
                                want=("stopped", "not running"), timeout=15)
            if reply:
                note = reply.strip().splitlines()[-1].strip()
    try:
        if was_dir:
            shutil.rmtree(full)
        else:
            os.unlink(full)
    except OSError as exc:
        return False, "", "cannot delete /%s: %s" % (shown, exc)
    refreshed = _files_touch_resources(shown)
    lines = ["/%s deleted%s" % (shown, (" (" + note + ")") if note else "")]
    if refreshed:
        lines.append(refreshed)
    return True, "\n".join(lines), ""


# --------------------------------------------------------------- sessions ---
#
# How long each player has been connected. The server prints a line when one
# joins (and again when a dropped link comes back):
#
#   23:52:24 192.0.2.10:54062: #16 Mythic (d5b05b66) in; 4 players build=191
#
# so the newest "in;" line for a player's key is the start of their current
# session. The entry is looked up in the log the first time a player is seen and
# dropped when the poller no longer lists them. Nobody can have been connected
# longer than the container has been up, which bounds the time-of-day guess.

SESSIONS_BACKFILL_MAX = 64 << 20       # furthest back to scan the log
SESSIONS = {}                          # player key -> epoch the session began
_sessions_lock = threading.Lock()
JOIN_LINE_RE = re.compile(
    r"^(\d\d:\d\d:\d\d)\s+\S+\s+#(\d+)\s+(.+?)\s+\(([0-9a-f]+)\)\s+in;")


def parse_join_line(line):
    """One console line -> {"time", "id", "name", "key"}, or None.

    "23:52:24 192.0.2.10:54062: #16 Mythic (d5b05b66) in; 4 players build=191"
    """
    m = JOIN_LINE_RE.match(line)
    if not m:
        return None
    return {"time": m.group(1), "id": int(m.group(2)),
            "name": m.group(3).strip(), "key": m.group(4)}


def session_lookup(key, now=None):
    """Epoch of the newest join line for this player key, or None.

    Scans the log backwards from the end in growing windows: the line is
    usually a few hundred kB back, but a player who has been on for hours can
    be megabytes back through the [stats] spam.
    """
    needle = ("(%s) in;" % key).encode("utf-8", "replace")
    try:
        size = os.path.getsize(CONSOLE_OUT)
    except OSError:
        return None
    window = 1 << 20
    while True:
        start = max(0, size - window)
        try:
            with open(CONSOLE_OUT, "rb") as fh:
                fh.seek(start)
                blob = fh.read(size - start)
        except OSError:
            return None
        if start > 0:                      # align to a line boundary
            nl = blob.find(b"\n")
            blob = blob[nl + 1:] if nl >= 0 else b""
        i = blob.rfind(needle)
        if i >= 0:
            ls = blob.rfind(b"\n", 0, i) + 1
            le = blob.find(b"\n", i)
            line = blob[ls:le if le > 0 else len(blob)]
            join = parse_join_line(line.decode("utf-8", "replace").rstrip("\r"))
            if join:
                return _chat_date(join["time"], now)
        if start == 0 or window >= SESSIONS_BACKFILL_MAX:
            return None
        window *= 4


def sessions_sync(players, now=None, not_before=None):
    """Keep SESSIONS to exactly the players in this reply.

    A player not in the table is looked up in the log; one no longer listed is
    dropped, so a rejoin starts a fresh session. not_before is the container
    start: a session cannot predate it (and it bounds the time-of-day guess for
    someone who has been on for more than a day).
    """
    now = time.time() if now is None else now
    keys = set(p["key"] for p in players)
    with _sessions_lock:
        for key in list(SESSIONS):
            if key not in keys:
                del SESSIONS[key]
        missing = [k for k in keys if k not in SESSIONS]
    for key in missing:
        since = session_lookup(key, now)
        if since is None:
            continue
        if not_before is not None and since < not_before:
            since = int(not_before)
        with _sessions_lock:
            SESSIONS[key] = int(since)


# -------------------------------------------------------------- watchdog ---
#
# The console is the server's only interface, so a server that stops answering
# it is wedged as far as the panel can tell. The poller already stamps the last
# reply in STATE["seen"]; the watchdog restarts the container when that goes
# quiet for longer than the threshold - a few times an hour at most, so a
# genuinely broken server is not restarted in a loop.

WATCHDOG_FILE = os.path.join(DATA_DIR, "watchdog.json")
DEFAULT_WATCHDOG = {"enabled": False, "threshold": 90, "max_restarts": 3,
                    "last_result": "", "last_restart": 0}
_watchdog_lock = threading.Lock()
_watchdog_attempts = []            # epoch times of restarts, this hour
_watchdog_since = 0.0              # when STATE["seen"] was last considered


def load_watchdog():
    out = dict(DEFAULT_WATCHDOG)
    try:
        with open(WATCHDOG_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        return out
    if isinstance(stored, dict):
        if isinstance(stored.get("enabled"), bool):
            out["enabled"] = stored["enabled"]
        for key, lo, hi in (("threshold", 30, 3600), ("max_restarts", 1, 20)):
            try:
                out[key] = max(lo, min(int(stored.get(key, out[key])), hi))
            except (TypeError, ValueError):
                pass
        for key in ("last_result",):
            if isinstance(stored.get(key), str):
                out[key] = stored[key]
        if isinstance(stored.get("last_restart"), (int, float)):
            out["last_restart"] = int(stored["last_restart"])
    return out


def _write_watchdog(cfg):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = WATCHDOG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        os.replace(tmp, WATCHDOG_FILE)
    except OSError as exc:
        return "could not write %s: %s" % (WATCHDOG_FILE, exc)
    return ""


def save_watchdog(enabled=None, threshold=None, max_restarts=None):
    with _watchdog_lock:
        cfg = load_watchdog()
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if threshold is not None:
            try:
                cfg["threshold"] = max(30, min(int(threshold), 3600))
            except (TypeError, ValueError):
                return False, "threshold must be seconds (30 to 3600)"
        if max_restarts is not None:
            try:
                cfg["max_restarts"] = max(1, min(int(max_restarts), 20))
            except (TypeError, ValueError):
                return False, "max_restarts must be a number"
        error = _write_watchdog(cfg)
        return (not error), error


def watchdog_status():
    cfg = load_watchdog()
    now = time.time()
    recent = [t for t in _watchdog_attempts if now - t < 3600]
    out = dict(cfg)
    out["attempts_this_hour"] = len(recent)
    out["silent_for"] = (int(now - STATE["seen"]) if STATE["seen"] else None)
    return out


def watchdog_tick(now=None):
    """Restart the container if the console has been silent too long."""
    global _watchdog_since
    now = time.time() if now is None else now
    cfg = load_watchdog()
    if not cfg["enabled"]:
        return "off"
    info = container_info()
    if not info["running"]:
        _watchdog_attempts.clear()
        _watchdog_since = 0.0
        return "stopped"
    seen = STATE.get("seen") or 0
    if not seen:
        # the panel just started: give the console its first chance to answer
        _watchdog_since = _watchdog_since or now
        if now - _watchdog_since < cfg["threshold"]:
            return "starting"
        silent = int(now - _watchdog_since)
    else:
        silent = int(now - seen)
        if silent < cfg["threshold"]:
            return "ok"
    _watchdog_attempts[:] = [t for t in _watchdog_attempts if now - t < 3600]
    if len(_watchdog_attempts) >= cfg["max_restarts"]:
        note = "console silent %ds; already restarted %d times this hour - " \
               "not trying again" % (silent, len(_watchdog_attempts))
        if load_watchdog().get("last_result") != note:
            with _watchdog_lock:
                c = load_watchdog()
                c["last_result"] = note
                _write_watchdog(c)
        return "gave up"
    with _watchdog_lock:
        c = load_watchdog()
        c["last_result"] = "%s UTC console silent %ds - restarting %s" % (
            time.strftime("%H:%M"), silent, CONTAINER)
        c["last_restart"] = int(now)
        _write_watchdog(c)
    _watchdog_attempts.append(now)
    _watchdog_since = now
    docker("restart", "-t", "15", CONTAINER, timeout=120)
    record_activity("watchdog", ["restart " + CONTAINER], True,
                    "console silent %ds" % silent)
    return "restarted"


# ---------------------------------------------------------------- backups ---
#
# Snapshots of the server's data directory, taken while it is stopped. Each
# snapshot is a directory under <DATA_DIR>/backups: the files, plus a manifest
# with a SHA-256 for each one. Verify re-hashes; restore puts them back (and
# takes a safety snapshot first).

BACKUP_DIR = os.path.join(DATA_DIR, "backups")
BACKUP_JSON = os.path.join(DATA_DIR, "backups.json")
# what a snapshot covers: these paths under SERVER_DATA, if they exist
BACKUP_ROOTS = ("server.toml", "admins.txt", "names.txt", "bans.json",
                "whitelist.json", "whitelist-enabled.json",
                "sixm-server.character-names.json", "sixm-server.key",
                "sixm-server.cert", "sixm-server.cert.key", "resources", "data")
BACKUP_NAME_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")
BACKUP_MAX_FILES = 20000
BACKUPS = {"enabled": False, "time": "03:00", "keep": 7, "last_date": "",
           "last_result": "", "remote_last_at": 0, "remote_ok": None,
           "remote_result": "", "remote_last_file": "",
           "remote_last_bytes": 0, "remote_last_sha": ""}
_backup_lock = threading.Lock()
_backup_run_lock = threading.RLock()   # reentrant: the daily run holds it
                                        # and calls create_snapshot()


def _backup_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _backup_walk(root):
    """[(relative path, is_dir)] under `root`, sorted, no links followed."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            out.append((os.path.relpath(full, root), False))
        for name in dirnames:
            full = os.path.join(dirpath, name)
            if not os.path.islink(full):
                out.append((os.path.relpath(full, root), True))
    return out


def _backup_manifest(snap_dir):
    try:
        with open(os.path.join(snap_dir, "manifest.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def backup_list():
    """Snapshots, newest first."""
    out = []
    try:
        names = sorted(os.listdir(BACKUP_DIR), reverse=True)
    except OSError:
        return out
    for name in names:
        if not BACKUP_NAME_RE.match(name):
            continue
        snap = os.path.join(BACKUP_DIR, name)
        man = _backup_manifest(snap) or {}
        out.append({"id": name, "at": man.get("at", 0),
                    "kind": man.get("kind", "manual"),
                    "files": man.get("files", 0), "bytes": man.get("bytes", 0),
                    "ok": bool(man), "roots": man.get("roots", [])})
    out.sort(key=lambda s: s["id"], reverse=True)
    return out


def create_snapshot(kind="manual"):
    """Copy the covered files into a new snapshot. (ok, message, error)."""
    with _backup_run_lock:
        if not os.path.isdir(SERVER_DATA):
            return False, "", "no server directory at %s" % SERVER_DATA
        snap_id = time.strftime("%Y%m%d-%H%M%S") + "-%04x" % (
            int(time.time() * 1000) & 0xFFFF)
        snap = os.path.join(BACKUP_DIR, snap_id)
        files = 0
        total = 0
        tree = {}
        roots = []
        try:
            os.makedirs(os.path.join(snap, "files"), exist_ok=True)
            os.chmod(BACKUP_DIR, 0o700)
            os.chmod(snap, 0o700)
        except OSError as exc:
            return False, "", "could not create %s: %s" % (snap, exc)
        try:
            for root in BACKUP_ROOTS:
                source = os.path.join(SERVER_DATA, root)
                if not os.path.lexists(source) or os.path.islink(source):
                    continue
                roots.append(root)
                if os.path.isfile(source):
                    if files >= BACKUP_MAX_FILES:
                        raise RuntimeError("too many files")
                    dest = os.path.join(snap, "files", root)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.copy2(source, dest)
                    digest = _backup_sha256(dest)
                    size = os.path.getsize(dest)
                    tree[root] = {"size": size, "sha256": digest}
                    files += 1
                    total += size
                    continue
                for rel, is_dir in _backup_walk(source):
                    target = os.path.join(root, rel)
                    dest = os.path.join(snap, "files", target)
                    if is_dir:
                        os.makedirs(dest, exist_ok=True)
                        continue
                    if files >= BACKUP_MAX_FILES:
                        raise RuntimeError("too many files")
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.copy2(os.path.join(source, rel), dest)
                    size = os.path.getsize(dest)
                    tree[target] = {"size": size, "sha256": _backup_sha256(dest)}
                    files += 1
                    total += size
            manifest = {"id": snap_id, "at": int(time.time()), "kind": kind,
                        "files": files, "bytes": total, "roots": roots,
                        "tree": tree}
            with open(os.path.join(snap, "manifest.json"), "w",
                      encoding="utf-8") as fh:
                json.dump(manifest, fh)
        except Exception as exc:
            shutil.rmtree(snap, ignore_errors=True)
            return False, "", "snapshot failed: %s" % exc
        _backup_rotate()
        return True, "%d files, %s" % (files, _human_bytes(total)), ""


def _human_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024


def _backup_rotate():
    """Keep the newest `keep` automatic snapshots (0 keeps all)."""
    keep = int(BACKUPS.get("keep") or 0)
    if keep <= 0:
        return
    autos = [s for s in backup_list() if s["kind"] == "auto"]
    for old in autos[keep:]:
        shutil.rmtree(os.path.join(BACKUP_DIR, old["id"]), ignore_errors=True)


def verify_snapshot(snap_id):
    """Re-hash every file in a snapshot. (ok, message, error)."""
    if not BACKUP_NAME_RE.match(snap_id or ""):
        return False, "", "no such snapshot"
    snap = os.path.join(BACKUP_DIR, snap_id)
    man = _backup_manifest(snap)
    if not man:
        return False, "", "snapshot %s has no manifest" % snap_id
    bad = []
    checked = 0
    for rel, meta in (man.get("tree") or {}).items():
        path = os.path.join(snap, "files", rel)
        if not os.path.isfile(path):
            bad.append("%s missing" % rel)
            continue
        checked += 1
        if _backup_sha256(path) != meta.get("sha256"):
            bad.append("%s changed" % rel)
    if bad:
        return False, "", ("%d of %d files differ: %s"
                           % (len(bad), checked, "; ".join(bad[:3])))
    return True, "%d files match their checksums" % checked, ""


def restore_snapshot(snap_id):
    """Put a snapshot back over SERVER_DATA. The server must be stopped."""
    if not BACKUP_NAME_RE.match(snap_id or ""):
        return False, "", "no such snapshot"
    if container_info()["running"]:
        return False, "", ("stop the server first - a restore while it is "
                           "running would be overwritten")
    snap = os.path.join(BACKUP_DIR, snap_id)
    man = _backup_manifest(snap)
    if not man:
        return False, "", "snapshot %s has no manifest" % snap_id
    ok, _msg, err = verify_snapshot(snap_id)
    if not ok:
        return False, "", "refusing to restore an unverified snapshot: %s" % err
    # a safety copy of what is there now, so the restore can be undone
    safe_ok, safe_msg, safe_err = create_snapshot(kind="pre-restore")
    if not safe_ok:
        return False, "", "could not take a safety snapshot: %s" % safe_err
    restored = 0
    # copytree/copy2 run as root: without this the restored files belong to
    # root and the server (uid 10001) can no longer write resources/ or
    # data/db. The owner comes from the live server.toml, which the server
    # itself wrote.
    try:
        st = os.stat(os.path.join(SERVER_DATA, "server.toml"))
        want_owner = (st.st_uid, st.st_gid)
    except OSError:
        want_owner = (10001, 10001)
    try:
        for root in man.get("roots") or []:
            target = os.path.join(SERVER_DATA, root)
            source = os.path.join(snap, "files", root)
            if not os.path.lexists(source):
                continue
            if os.path.isdir(source) and not os.path.islink(source):
                if os.path.isdir(target):
                    shutil.rmtree(target)
                elif os.path.lexists(target):
                    os.unlink(target)
                shutil.copytree(source, target)
                restored += 1
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copy2(source, target)
                restored += 1
    except Exception as exc:
        return False, "", ("restore failed part way (%s) - the safety snapshot "
                           "%s has what was there" % (exc, safe_msg))
    subprocess.run(["chown", "-R", "%d:%d" % want_owner, SERVER_DATA],
                   capture_output=True, timeout=300)
    return True, ("%d roots restored from %s; the state before is saved as "
                  "snapshot %s" % (restored, snap_id, safe_msg)), ""


def delete_snapshot(snap_id):
    if not BACKUP_NAME_RE.match(snap_id or ""):
        return False, "", "no such snapshot"
    path = os.path.join(BACKUP_DIR, snap_id)
    if not os.path.isdir(path):
        return False, "", "no such snapshot"
    shutil.rmtree(path, ignore_errors=True)
    return True, "deleted %s" % snap_id, ""


# ---- the daily schedule ---------------------------------------------------
def load_backups_cfg():
    out = dict(BACKUPS)
    try:
        with open(BACKUP_JSON, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        return out
    if isinstance(stored, dict):
        if isinstance(stored.get("enabled"), bool):
            out["enabled"] = stored["enabled"]
        when = _valid_hhmm(stored.get("time"))
        if when:
            out["time"] = when
        try:
            out["keep"] = max(0, min(int(stored.get("keep", 7)), 365))
        except (TypeError, ValueError):
            pass
        for key in ("last_date", "last_result", "remote_result",
                    "remote_last_file", "remote_last_sha"):
            if isinstance(stored.get(key), str):
                out[key] = stored[key]
        if isinstance(stored.get("remote_ok"), bool):
            out["remote_ok"] = stored["remote_ok"]
        for key in ("remote_last_at", "remote_last_bytes"):
            try:
                out[key] = max(0, int(stored.get(key, 0)))
            except (TypeError, ValueError):
                pass
    return out


def _write_backups_cfg(cfg):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = BACKUP_JSON + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        os.replace(tmp, BACKUP_JSON)
    except OSError as exc:
        return "could not write %s: %s" % (BACKUP_JSON, exc)
    return ""


def save_backups_cfg(enabled=None, time_utc=None, keep=None):
    with _backup_lock:
        cfg = load_backups_cfg()
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if time_utc is not None:
            when = _valid_hhmm(time_utc)
            if not when:
                return False, "time must be HH:MM (UTC)"
            cfg["time"] = when
        if keep is not None:
            try:
                cfg["keep"] = max(0, min(int(keep), 365))
            except (TypeError, ValueError):
                return False, "keep must be a number of snapshots (0 keeps all)"
        error = _write_backups_cfg(cfg)
        return (not error), error


# ---- the off-site copy ----------------------------------------------------
#
# Every snapshot is also copied to the NAS as one .tar.gz through smbclient
# (the snapshot folder with its manifest, so the archive can be checked on its
# own), then read back off the share and re-hashed - a copy that did not
# arrive whole is reported, not assumed good. Anonymous access is enough on
# the share; SIXM_BACKUP_SMB_USER / SIXM_BACKUP_SMB_PASSWORD add credentials.
#
#   SIXM_BACKUP_SMB       //host/share/folder - where the archives go
#   SIXM_BACKUP_SMB_NAME  this instance's subfolder (default: the folder above
#                         the dashboard's own, so .../instances/faiz/dash -> faiz)

def backup_remote_target():
    return (cfg("SIXM_BACKUP_SMB", "") or "").strip()


def backup_remote_name():
    explicit = (cfg("SIXM_BACKUP_SMB_NAME", "") or "").strip()
    if explicit:
        return re.sub(r"[^A-Za-z0-9_.-]", "_", explicit)[:40]
    parent = os.path.basename(os.path.dirname(BASE_DIR)) or "instance"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", parent)[:40]


def _smb_args(target):
    """('//host/share', 'path/in/it') from a //host/share/path target."""
    raw = (target or "").replace("\\", "/").strip()
    parts = [part for part in raw.split("/") if part]
    if len(parts) < 2:
        return "", ""
    return "//%s/%s" % (parts[0], parts[1]), "/".join(parts[2:])


def _smb_run(target, commands, timeout=300):
    share, subdir = _smb_args(target)
    if not share:
        return False, "SIXM_BACKUP_SMB must look like //host/share/some/folder"
    argv = ["smbclient", share]
    user = (cfg("SIXM_BACKUP_SMB_USER", "") or "").strip()
    if user:
        argv += ["-U", "%s%%%s" % (user, cfg("SIXM_BACKUP_SMB_PASSWORD", "") or "")]
    else:
        argv += ["-N"]
    if subdir:
        argv += ["-D", subdir]
    argv += ["-c", "; ".join(commands)]
    try:
        done = subprocess.run(argv, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              timeout=timeout)
    except FileNotFoundError:
        return False, "smbclient is not installed on this host"
    except subprocess.TimeoutExpired:
        return False, "smbclient timed out after %ds" % timeout
    out = done.stdout.decode("utf-8", "replace")
    if done.returncode != 0 or "NT_STATUS_" in out:
        lines = [ln for ln in out.splitlines() if "NT_STATUS" in ln] or out.splitlines()
        return False, (lines[-1].strip()[:200] if lines
                       else "smbclient exit %d" % done.returncode)
    return True, out


def _note_remote(ok, note, archive="", size=0, digest=""):
    with _backup_lock:
        cfgd = load_backups_cfg()
        cfgd["remote_ok"] = bool(ok)
        cfgd["remote_result"] = "%s UTC %s" % (
            time.strftime("%H:%M", time.gmtime()), note)
        cfgd["remote_last_at"] = int(time.time())
        if archive:
            cfgd["remote_last_file"] = archive
            cfgd["remote_last_bytes"] = int(size)
            cfgd["remote_last_sha"] = digest[:16]
        _write_backups_cfg(cfgd)


def backup_remote_push(snap_id):
    """Pack the snapshot, put it on the NAS, read it back, compare the hashes."""
    if not BACKUP_NAME_RE.match(snap_id or ""):
        return False, "", "no such snapshot"
    snap = os.path.join(BACKUP_DIR, snap_id)
    if not os.path.isdir(snap):
        return False, "", "no snapshot %s on disk" % snap_id
    target = backup_remote_target()
    if not target:
        return False, "", "SIXM_BACKUP_SMB is not set"
    name = backup_remote_name()
    archive = "%s-%s.tar.gz" % (name, snap_id)
    tmp = os.path.join(tempfile.gettempdir(), "sixm-backup-%s.tgz" % snap_id)
    back = os.path.join(tempfile.gettempdir(), "sixm-backup-%s.check" % snap_id)
    try:
        with tarfile.open(tmp, "w:gz") as tf:
            tf.add(snap, arcname=snap_id)
        size = os.path.getsize(tmp)
        digest = _backup_sha256(tmp)
    except (OSError, tarfile.TarError) as exc:
        return False, "", "could not pack the snapshot: %s" % exc
    try:
        _smb_run(target, ["mkdir %s" % name], timeout=45)   # usually already there
        ok, out = _smb_run(target, ["cd %s" % name,
                                    'put "%s" "%s"' % (tmp, archive)])
        if not ok:
            _note_remote(False, "put failed: %s" % out)
            return False, "", "put failed: %s" % out
        ok, out = _smb_run(target, ["cd %s" % name,
                                    'get "%s" "%s"' % (archive, back)])
        if not ok:
            _note_remote(False, "read-back failed: %s" % out)
            return False, "", "read-back failed: %s" % out
        got = _backup_sha256(back)
        got_size = os.path.getsize(back)
    finally:
        for path in (tmp, back):
            try:
                os.unlink(path)
            except OSError:
                pass
    if got != digest or got_size != size:
        note = ("the copy on the NAS does not match: %d vs %d bytes, sha %s vs %s"
                % (got_size, size, got[:12], digest[:12]))
        _note_remote(False, note)
        return False, "", note
    note = "%s, %s, sha256 %s - read back and matched" % (
        archive, _human_bytes(size), digest[:12])
    _note_remote(True, note, archive, size, digest)
    return True, note, ""


def databases_payload():
    """The per-resource SQLite files and the server's own snapshots, from disk.

    The panel never opens a database. Every database job (backup, export,
    restore, import) is sent to the server console, which owns the files and
    holds the lease FasterMP puts on one while a resource is using it."""
    text = read_config_file()
    out = {"ok": True, "dir": "data/db", "databases": [], "backups": {},
           "postgres": bool(toml_get(text, "database", "url")),
           "enabled": (toml_get(text, "database", "enabled") or "true"
                       ).lower() != "false",
           "error": ""}
    if out["postgres"]:
        # nothing on disk on that path: PostgreSQL holds it all
        return out
    dbf = os.path.join(SERVER_DATA, "data", "db")
    try:
        names = sorted(os.listdir(dbf))
    except OSError:
        out["error"] = ("no database folder yet - a resource makes one on its "
                        "first db call")
        return out
    for name in names:
        if not name.endswith(".db") or name.startswith("partial-"):
            continue            # -wal and -shm travel with the file
        try:
            st = os.stat(os.path.join(dbf, name))
        except OSError:
            continue
        out["databases"].append({"name": name, "bytes": st.st_size,
                                 "mtime": int(st.st_mtime)})
        snaps = []
        sdir = os.path.join(SERVER_DATA, "data", "backups", name)
        try:
            for f in os.listdir(sdir):
                if not f.endswith(".db"):
                    continue
                try:
                    s = os.stat(os.path.join(sdir, f))
                except OSError:
                    continue
                snaps.append({"name": f, "bytes": s.st_size,
                              "mtime": int(s.st_mtime)})
        except OSError:
            pass
        snaps.sort(key=lambda x: x["mtime"], reverse=True)
        out["backups"][name] = snaps[:40]
    return out


def backups_status():
    cfg = load_backups_cfg()
    out = dict(cfg)
    out["dir"] = BACKUP_DIR
    out["snapshots"] = backup_list()
    out["remote"] = {"target": backup_remote_target(),
                     "name": backup_remote_name(),
                     "configured": bool(backup_remote_target())}
    out["now"] = int(time.time())
    return out


def backup_summary():
    """What /api/status carries about backups - small, no paths, no file lists."""
    cfgd = load_backups_cfg()
    snaps = backup_list()
    newest = snaps[0] if snaps else {}
    return {
        "enabled": bool(cfgd["enabled"]),
        "time": cfgd["time"],
        "keep": cfgd["keep"],
        "last_date": cfgd.get("last_date") or "",
        "last_result": (cfgd.get("last_result") or "")[:200],
        "last_snapshot": newest.get("id", ""),
        "last_snapshot_at": newest.get("at"),
        "last_snapshot_bytes": newest.get("bytes"),
        "snapshots": len(snaps),
        "remote_configured": bool(backup_remote_target()),
        "remote_ok": cfgd.get("remote_ok"),
        "remote_last_at": cfgd.get("remote_last_at") or 0,
        "remote_result": (cfgd.get("remote_result") or "")[:200],
        "remote_file": cfgd.get("remote_last_file") or "",
    }


def backups_tick(now=None):
    """Daily snapshot, once a day at the configured UTC time."""
    now = time.time() if now is None else now
    cfg = load_backups_cfg()
    if not cfg["enabled"]:
        return "off"
    lt = time.gmtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    if cfg.get("last_date") == today:
        return "done today"
    hh, mm = (int(x) for x in cfg["time"].split(":"))
    if (lt.tm_hour, lt.tm_min) < (hh, mm):
        return "not due"
    if not _backup_run_lock.acquire(blocking=False):
        return "busy"
    _backup_run_lock.release()
    _backup_daily_run()
    return "ran"


def _backup_daily_run():
    """The scheduled snapshot: stop, snapshot, verify, start again."""
    was_running = container_info()["running"]
    with _backup_run_lock:
        try:
            if was_running:
                console_ask("announce Automatic backup: the server restarts in "
                            "a few seconds", timeout=8)
                time.sleep(5)
                docker("stop", "-t", "15", CONTAINER, timeout=90)
            ok, msg, err = create_snapshot(kind="auto")
            if ok:
                vok, vmsg, verr = verify_snapshot(_newest_snapshot())
                note = ("snapshot %s (%s); %s" % (msg, "verified" if vok else
                                                 "VERIFY FAILED: " + verr,
                                                 vmsg if vok else ""))
                if backup_remote_target():
                    rok, rmsg, rerr = backup_remote_push(_newest_snapshot())
                    note += "; off-site: " + (rmsg if rok else "FAILED - " + rerr)
            else:
                note = "failed: " + err
        finally:
            if was_running:
                docker("start", CONTAINER, timeout=90)
            with _backup_lock:
                cfg = load_backups_cfg()
                cfg["last_date"] = time.strftime("%Y-%m-%d", time.gmtime())
                cfg["last_result"] = "%s UTC %s" % (
                    time.strftime("%H:%M", time.gmtime()), note)
                _write_backups_cfg(cfg)


def _newest_snapshot():
    snaps = backup_list()
    return snaps[0]["id"] if snaps else ""


# ---------------------------------------------------------------- history ---
#
# Every visit a player makes, how long they stayed, and a note per player.
# Kept in <DATA_DIR>/players.db (sqlite, standard library) - the dashboard's
# own file, never FasterMP's. The poller records who is on every few seconds:
# a new player opens a visit, a player who has gone closes theirs.

HISTORY_DB = os.path.join(DATA_DIR, "players.db")
_history_lock = threading.Lock()


def _history_db():
    conn = sqlite3.connect(HISTORY_DB, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS visits(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL, name TEXT NOT NULL,
            started INTEGER NOT NULL, last INTEGER NOT NULL, ended INTEGER);
        CREATE INDEX IF NOT EXISTS visits_key ON visits(key, id);
        CREATE TABLE IF NOT EXISTS profiles(
            key TEXT PRIMARY KEY, notes TEXT DEFAULT '');
    """)
    return conn


def history_sync(players, now=None):
    """Record who is on: open a visit for a new player, close one for a gone one."""
    now = int(time.time() if now is None else now)
    keys = [p["key"] for p in players]
    try:
        with _history_lock:
            conn = _history_db()
            try:
                with conn:
                    if keys:
                        marks = ",".join("?" for _ in keys)
                        # close visits for players who are no longer here
                        conn.execute(
                            "UPDATE visits SET ended = last WHERE ended IS NULL"
                            " AND key NOT IN (%s)" % marks, keys)
                    else:
                        conn.execute(
                            "UPDATE visits SET ended = last WHERE ended IS NULL")
                    for p in players:
                        row = conn.execute(
                            "SELECT id FROM visits WHERE key = ? AND ended IS NULL"
                            " ORDER BY id DESC LIMIT 1", (p["key"],)).fetchone()
                        if row:
                            conn.execute(
                                "UPDATE visits SET last = ?, name = ? WHERE id = ?",
                                (now, p["name"], row[0]))
                        else:
                            conn.execute(
                                "INSERT INTO visits(key, name, started, last)"
                                " VALUES(?, ?, ?, ?)",
                                (p["key"], p["name"], now, now))
            finally:
                conn.close()
    except sqlite3.Error as exc:
        print("history: %s" % exc, flush=True)


def history_payload(query="", limit=50, now=None):
    """Known players, newest first, with playtime and whether they are on."""
    now = int(time.time() if now is None else now)
    try:
        limit = max(1, min(int(limit or 50), 500))
    except (TypeError, ValueError):
        limit = 50
    q = (query or "").strip().lower()
    online = {p["key"] for p in players_now(container_info())}
    out = []
    try:
        with _history_lock:
            conn = _history_db()
            try:
                rows = conn.execute(
                    "SELECT key, name, MIN(started) AS first, MAX(last) AS last,"
                    " COUNT(*) AS visits,"
                    " SUM(COALESCE(ended, ?) - started) AS playtime"
                    " FROM visits GROUP BY key ORDER BY last DESC LIMIT 400",
                    (now,)).fetchall()
                notes = dict(conn.execute(
                    "SELECT key, notes FROM profiles").fetchall())
            finally:
                conn.close()
    except sqlite3.Error:
        return {"players": [], "query": query, "total": 0}
    for key, name, first, last, visits, playtime in rows:
        if q and q not in (name or "").lower() and q not in key.lower():
            continue
        out.append({"key": key, "name": name, "first_seen": int(first),
                    "last_seen": int(last), "visits": int(visits),
                    "playtime": int(playtime or 0),
                    "online": key in online,
                    "notes": notes.get(key, "")})
        if len(out) >= limit:
            break
    return {"players": out, "query": query, "total": len(out)}


def history_visits(key, limit=40):
    """One player's visits, newest first."""
    try:
        limit = max(1, min(int(limit or 40), 200))
    except (TypeError, ValueError):
        limit = 40
    out = []
    try:
        with _history_lock:
            conn = _history_db()
            try:
                rows = conn.execute(
                    "SELECT started, last, ended, name FROM visits WHERE key = ?"
                    " ORDER BY id DESC LIMIT ?", (key, limit)).fetchall()
            finally:
                conn.close()
    except sqlite3.Error:
        return {"key": key, "visits": []}
    for started, last, ended, name in rows:
        out.append({"started": int(started), "last": int(last),
                    "ended": (int(ended) if ended else None),
                    "seconds": int((ended or last) - started), "name": name})
    return {"key": key, "visits": out}


def history_set_note(key, notes):
    key = str(key or "").strip()
    if not key or len(key) > 64:
        return False, "no player key"
    text = str(notes or "")[:2000]
    try:
        with _history_lock:
            conn = _history_db()
            try:
                with conn:
                    conn.execute(
                        "INSERT INTO profiles(key, notes) VALUES(?, ?)"
                        " ON CONFLICT(key) DO UPDATE SET notes = excluded.notes",
                        (key, text))
            finally:
                conn.close()
    except sqlite3.Error as exc:
        return False, "could not save the note: %s" % exc
    return True, ""


# --------------------------------------------------------------- activity ---
#
# What has been done from the panel, newest last: every action the admin runs
# gets an entry with the time, the arguments, whether it worked and what the
# server console answered. Written to <DATA_DIR>/activity.json so the card on
# the Overview shows the same thing after a reload or a restart.

ACTIVITY_FILE = os.path.join(DATA_DIR, "activity.json")
ACTIVITY_MAX = 40
ACTIVITY = {"entries": [], "seq": 0}
_activity_lock = threading.Lock()


def _clip(text, limit):
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _activity_args(args):
    """A one-line summary of the arguments an action was given."""
    if not isinstance(args, list) or not args:
        return ""
    parts = []
    for a in args:
        if isinstance(a, dict):
            parts.append(", ".join("%s=%s" % (k, v) for k, v in a.items()))
        else:
            parts.append(str(a))
    return _clip(" ".join(p for p in parts if p), 120)


def _write_activity():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = ACTIVITY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(ACTIVITY, fh, indent=2)
        os.replace(tmp, ACTIVITY_FILE)
    except OSError:
        pass                    # the in-memory list still works


def _load_activity():
    try:
        with open(ACTIVITY_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(stored, dict):
        return
    entries = stored.get("entries")
    if isinstance(entries, list):
        ACTIVITY["entries"] = [e for e in entries if isinstance(e, dict)][-ACTIVITY_MAX:]
    seq = stored.get("seq")
    if isinstance(seq, int) and seq >= 0:
        ACTIVITY["seq"] = seq


def record_activity(action, args=None, ok=True, text="", now=None):
    """Add one entry and write it out. Returns the entry."""
    with _activity_lock:
        ACTIVITY["seq"] += 1
        entry = {"seq": ACTIVITY["seq"],
                 "ts": int(time.time() if now is None else now),
                 "action": _clip(action, 40),
                 "args": _activity_args(args),
                 "ok": bool(ok),
                 "text": _clip(text, 800)}
        ACTIVITY["entries"].append(entry)
        del ACTIVITY["entries"][:-ACTIVITY_MAX]
        _write_activity()
    return entry


def activity_payload(limit=20):
    """The newest actions first, plus how fine-grained the log is."""
    try:
        limit = max(1, min(int(limit), ACTIVITY_MAX))
    except (TypeError, ValueError):
        limit = 20
    with _activity_lock:
        entries = ACTIVITY["entries"][-limit:][::-1]
        return {"entries": entries, "total": len(ACTIVITY["entries"]),
                "limit": limit}


_load_activity()


# ------------------------------------------------------------------ pages ---

# Outfit (the typeface vc1hosting.com uses), Latin subset, variable weight, inlined
# so the panel stays one file and asks no other host for anything.
# Copyright 2021 The Outfit Project Authors (https://github.com/Outfitio/Outfit-Fonts),
# SIL Open Font License 1.1 - https://openfontlicense.org
OUTFIT_WOFF2 = (
    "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")

COMMON_CSS = ('@font-face{font-family:Outfit;font-weight:100 900;font-display:swap;'
              'src:url(data:font/woff2;base64,' + OUTFIT_WOFF2 + ') format("woff2")}\n'
              r''':root{
  color-scheme:dark;
  --bg:#12072a;--well:#0f0624;--panel:#1e103f;--panel2:#180c34;
  --edge:#3b2569;--edge2:#543a8a;
  --ink:#fbf6ff;--dim:#c9b9e2;--dim2:#a591cc;
  /* the Branding tab overrides --accent/--accent2; everything teal derives from
     them, so a changed accent reaches every button, tab and outline */
  --accent:#2fe6d2;--accent2:#7ff2e8;--onaccent:#08201f;
  --accentline:color-mix(in srgb,var(--accent) 48%,var(--panel));
  --accenttint:color-mix(in srgb,var(--accent) 14%,transparent);
  --ok:#3ddc8b;--oktint:rgba(61,220,139,.13);
  --warn:#f0b957;--warntint:rgba(240,185,87,.13);
  --bad:#ff6b78;--badtint:rgba(255,107,120,.13);--badline:#7a2a3b;
  --r:14px;--r2:9px;--r3:7px;
  --shadow:0 18px 40px -22px rgba(5,0,18,.9);
  --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  /* the dusk scene: 1040x300, the sun at x=610, the horizon at y=226.
     --k scales it, --sx/--sy move it, --sun is where the glow sits */
  --scene:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1040 300' width='1040' height='300'%3E%3Cdefs%3E%3ClinearGradient id='s' x1='0' y1='0' x2='0' y2='1'%3E%3Cstop offset='0' stop-color='%23ffd08a'/%3E%3Cstop offset='.55' stop-color='%23ff8f6b'/%3E%3Cstop offset='1' stop-color='%23ff5a93'/%3E%3C/linearGradient%3E%3CclipPath id='c'%3E%3Cpath d='M0 0H1040V226H0z'/%3E%3C/clipPath%3E%3C/defs%3E%3Ccircle cx='610' cy='204' r='78' fill='url(%23s)' clip-path='url(%23c)'/%3E%3Cg fill='%23ff7f86'%3E%3Crect x='535' y='231' width='150' height='3' rx='1' opacity='0.75'/%3E%3Crect x='551' y='239' width='118' height='3' rx='1' opacity='0.55'/%3E%3Crect x='543' y='248' width='134' height='2' rx='1' opacity='0.4'/%3E%3Crect x='568' y='258' width='84' height='2' rx='1' opacity='0.28'/%3E%3Crect x='560' y='270' width='100' height='2' rx='1' opacity='0.16'/%3E%3C/g%3E%3Cg fill='%2312072a'%3E%3Cpath d='M738 228Q746 158 766.5 100h3.0Q752 164 747 228z'/%3E%3Cpath d='M768 100L762 98L756 97L750 97L745 98L739 99L734 102L729 105L723 109L718 113L720 110L719 114L725 108L724 113L730 106L729 113L735 104L734 112L741 103L740 111L746 102L745 110L752 101L751 108L758 101L757 106L764 102L763 105z'/%3E%3Cpath d='M768 100L762 96L756 92L751 90L745 90L740 90L735 92L729 94L724 98L720 104L721 100L720 103L726 97L725 103L731 95L730 103L736 94L736 103L742 94L741 103L747 95L746 103L753 96L752 103L759 98L758 104L765 102L764 105z'/%3E%3Cpath d='M768 100L765 94L762 90L759 86L757 84L754 84L751 84L749 86L746 90L744 94L744 91L743 95L746 89L746 95L749 88L749 95L752 88L751 96L754 89L754 97L757 91L757 99L760 93L760 100L763 97L762 102L766 102L765 105z'/%3E%3Cpath d='M768 100L768 94L768 90L768 86L767 84L767 83L767 84L767 85L767 88L767 92L767 90L767 93L767 88L767 94L767 88L767 95L767 88L767 96L767 89L767 97L767 91L767 99L768 93L768 100L768 97L768 102L768 102L768 105z'/%3E%3Cpath d='M768 100L771 94L773 89L776 86L778 84L781 83L783 84L785 86L787 89L790 93L789 90L790 94L787 88L788 94L785 87L785 94L782 87L783 95L780 88L780 97L778 90L778 98L775 93L776 100L772 97L773 102L770 102L770 105z'/%3E%3Cpath d='M768 100L774 95L779 92L785 89L790 88L795 89L800 90L805 93L810 97L814 102L813 98L814 102L808 96L809 101L803 94L804 101L798 93L799 101L793 93L794 101L788 94L789 102L782 95L783 102L777 98L778 103L771 102L772 105z'/%3E%3Cpath d='M768 100L774 98L780 97L786 97L791 97L797 99L802 101L807 104L812 108L817 112L816 109L817 113L811 107L812 112L806 105L807 112L801 103L801 111L795 102L796 110L789 101L790 109L784 101L785 108L778 101L779 106L772 102L773 105z'/%3E%3Cpath d='M768 100L772 100L777 101L781 102L785 104L789 106L793 108L797 111L801 114L805 118L805 116L806 119L801 114L802 119L797 112L798 119L793 110L794 118L789 108L790 117L785 107L786 115L781 105L782 112L776 103L777 108L772 102L773 105z'/%3E%3Cpath d='M768 100L764 100L759 101L755 102L751 103L746 105L742 108L738 110L735 114L731 117L731 115L730 119L735 113L734 119L738 111L738 118L743 110L742 118L747 108L746 116L751 106L750 114L755 105L754 112L760 103L759 108L764 102L763 105z'/%3E%3Cpath d='M713 228Q713 180 694.8 140h2.3Q718 184 720 228z'/%3E%3Cpath d='M696 140L691 139L687 138L682 138L678 138L674 140L669 141L665 144L661 147L657 150L658 148L657 151L662 146L661 150L666 144L666 150L671 143L670 149L675 142L674 149L679 141L678 148L684 141L683 146L688 141L687 145L693 141L692 144z'/%3E%3Cpath d='M696 140L691 137L687 134L683 133L678 132L674 132L670 134L666 136L662 139L658 143L659 140L659 143L663 138L663 142L667 136L667 142L671 136L671 142L676 135L675 142L680 136L679 142L684 137L684 142L689 139L688 143L693 141L693 144z'/%3E%3Cpath d='M696 140L694 135L691 132L689 129L687 128L685 127L683 128L681 129L679 132L677 135L677 133L677 136L679 132L679 136L681 131L681 136L683 131L683 137L685 131L685 138L688 133L687 139L690 135L689 140L692 138L692 142L694 141L694 144z'/%3E%3Cpath d='M696 140L696 136L696 132L696 129L696 128L695 127L695 127L695 129L695 131L695 134L695 132L695 135L695 131L695 135L695 130L695 136L695 130L695 137L695 131L695 138L696 133L695 139L696 135L696 140L696 138L696 142L696 141L696 144z'/%3E%3Cpath d='M696 140L698 135L700 132L702 129L704 127L706 127L708 127L709 129L711 131L713 135L713 133L713 135L711 131L711 135L709 130L709 136L707 130L708 136L705 131L706 137L703 132L704 139L701 135L702 140L700 137L700 142L697 141L698 144z'/%3E%3Cpath d='M696 140L700 136L705 133L709 132L713 131L717 131L721 132L725 134L729 137L732 141L731 139L732 141L727 137L728 141L724 135L724 141L720 134L720 141L716 134L716 141L711 135L712 141L707 136L708 142L703 138L704 143L699 141L699 144z'/%3E%3Cpath d='M696 140L701 139L705 138L710 137L714 138L718 139L722 141L727 143L731 146L734 150L734 147L734 150L730 145L730 149L726 144L726 149L721 142L722 149L717 141L718 148L713 141L713 147L708 141L709 146L704 141L704 145L699 141L700 144z'/%3E%3Cpath d='M696 140L699 140L703 141L706 142L709 143L713 145L716 146L719 149L722 151L725 154L725 153L726 155L722 151L723 155L719 149L720 155L716 148L716 154L713 147L713 153L709 145L710 151L706 144L707 149L703 142L703 147L699 141L700 144z'/%3E%3Cpath d='M696 140L692 140L689 141L686 141L682 143L679 144L676 146L673 148L670 151L667 153L667 152L666 154L670 150L669 155L673 149L672 154L676 148L675 154L679 146L679 153L683 145L682 151L686 144L685 149L689 142L689 146L693 141L692 144z'/%3E%3Cpath d='M640 228Q700 219 760 221T860 228z'/%3E%3C/g%3E%3C/svg%3E");
  --k:1;--sx:50%;--sy:0px;--sun:calc(50% + 90px);
}
/* text on the accent: dark on a light accent, white on a dark one */
@supports (color:oklch(from red l c h)){
  :root{--onaccent:oklch(from var(--accent) clamp(.2,(.62 - l)*1000,1) .03 h)}
}
*{box-sizing:border-box}
html,body{height:100%}
html{scrollbar-color:var(--edge2) var(--bg)}
/* --horizon is worked out on body, not :root, because the pages set --k and --sy there */
body{--horizon:calc(226px*var(--k) + var(--sy));
  margin:0;background:var(--bg);color:var(--ink);position:relative;
  font:400 15px/1.55 Outfit,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  font-variant-numeric:tabular-nums;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline;text-underline-offset:3px}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
h1,h2,h3{margin:0}
.mono{font-family:var(--mono);font-size:.92em}
.muted{color:var(--dim);font-size:14px}
.muted .mono,.muted b{color:var(--ink)}
.dim2{color:var(--dim2)}
.flex{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.grow{flex:1;min-width:200px}
.spacer{height:14px}

/* ---- the dusk scene: sun and palms, the glow, the sky, the sea ---- */
body.pub::before,body.adm::before{content:"";position:absolute;z-index:-1;
  top:0;left:0;right:0;height:calc(var(--horizon) + 240px);pointer-events:none;
  background:
    var(--scene) var(--sx) var(--sy)/calc(1040px*var(--k)) auto no-repeat,
    radial-gradient(calc(620px*var(--k)) calc(190px*var(--k)) at var(--sun) var(--horizon),
      rgba(255,120,110,.62),rgba(255,79,154,.26) 48%,transparent 100%) 0 0/100% var(--horizon) no-repeat,
    linear-gradient(180deg,#1a0b3b 0,#341259 48%,#6a1d74 100%) 0 0/100% var(--horizon) no-repeat,
    linear-gradient(180deg,#34125a,var(--bg)) 0 var(--horizon)/100% 240px no-repeat}

/* ---- buttons ---- */
button{font:inherit;font-weight:600;color:var(--accent);background:transparent;
  border:1px solid var(--accentline);border-radius:var(--r2);padding:8px 15px;
  cursor:pointer;transition:background-color .12s,border-color .12s,color .12s}
button:hover{background:var(--accenttint);border-color:var(--accent)}
button:active{transform:translateY(1px)}
button:disabled{opacity:.5;cursor:default;transform:none}
button.primary{background:var(--accent);border-color:var(--accent);color:var(--onaccent)}
button.primary:hover{background:var(--accent2);border-color:var(--accent2)}
button.primary:disabled:hover{background:var(--accent);border-color:var(--accent)}
button.danger{border-color:var(--badline);color:var(--bad)}
button.danger:hover{background:var(--badtint);border-color:var(--bad)}
button.ghost{border-color:transparent;color:var(--dim)}
button.ghost:hover{background:rgba(255,255,255,.07);color:var(--ink)}

/* ---- fields ---- */
input,select,textarea{font:inherit;color:var(--ink);background-color:var(--well);
  border:1px solid var(--edge2);border-radius:var(--r2);padding:9px 12px;
  outline:none;transition:border-color .12s}
input:focus,select:focus,textarea:focus{border-color:var(--accent);
  outline:2px solid var(--accent);outline-offset:1px}
input::placeholder,textarea::placeholder{color:#8f7db0;opacity:1}
input.mono,textarea.mono{font-family:var(--mono)}
select{-webkit-appearance:none;appearance:none;padding-right:36px;cursor:pointer;
  background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' fill='none' stroke='%23c9b9e2' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M1.5 1.5 6 6l4.5-4.5'/%3E%3C/svg%3E");
  background-repeat:no-repeat;background-position:right 13px center}
option{background:var(--panel);color:var(--ink)}
input[type=range]{padding:0;background:transparent;border:0;
  accent-color:var(--accent);height:22px}
input[type=file]{padding:6px;color:var(--dim)}
input[type=file]::file-selector-button{font:inherit;font-weight:600;color:var(--ink);
  background:var(--panel);border:1px solid var(--edge2);border-radius:var(--r3);
  padding:4px 12px;margin-right:12px;cursor:pointer}
.autoopt{display:inline-flex;align-items:center;gap:9px;cursor:pointer}
.autoopt input[type=checkbox],.autoopt input[type=radio]{width:18px;height:18px;
  flex:none;padding:0;margin:0;accent-color:var(--accent);cursor:pointer}

/* ---- pills and tags ---- */
.pill{display:inline-flex;align-items:center;gap:8px;padding:4px 12px 4px 10px;
  border-radius:var(--r3);font-size:14px;font-weight:600;white-space:nowrap}
.pill .dot{width:8px;height:8px;border-radius:50%;background:currentColor}
.pill.on{color:var(--ok);background:var(--oktint)}
.pill.off{color:var(--bad);background:var(--badtint)}
.pill.neutral{color:var(--dim);background:rgba(255,255,255,.07)}
/* over the sky a tint is not enough to read by */
.topright .pill,.mhead .pill{background:rgba(15,6,36,.78)}
.tag,.chatmsg .chattag,.chatmsg .chatadm,.histrow .histnote,.modrow .histnote,
.actrow .actpill,.players .pping{display:inline-block;padding:1px 8px;
  border-radius:6px;font-size:12.5px;font-weight:600;line-height:1.5;white-space:nowrap}
.tag,.chatmsg .chattag,.histrow .histnote,.modrow .histnote{
  color:var(--accent2);background:var(--accenttint)}

/* ---- cards ---- */
.card,.stats,.metrics{background:var(--panel);border:1px solid var(--edge);
  border-radius:var(--r);box-shadow:var(--shadow)}
.card{padding:22px 24px 24px}
.card>h2{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 16px;
  margin:0 0 14px;font-size:20px;line-height:1.3;font-weight:600;letter-spacing:-.015em;
  overflow-wrap:anywhere}
.card>h2 .hint{margin-left:auto;font-size:14px;font-weight:400;letter-spacing:0;
  color:var(--dim)}
.row{display:flex;justify-content:space-between;gap:16px;padding:10px 0;
  border-bottom:1px solid var(--edge);align-items:center}
.row:last-of-type{border-bottom:0}
/* a settings row (fixed-width label): the control sits beside its label */
.row:has(>.k[style]){justify-content:flex-start}
.row.off{opacity:.42}
.row.off input,.row.off label{cursor:default}
.k{color:var(--dim);font-size:14.5px}
.v{font-size:15px;font-weight:500;text-align:right;overflow-wrap:anywhere}
.row:has(>.k[style])>.v{text-align:left}
.empty{color:var(--dim);font-size:14.5px;padding:8px 0}

/* ---- logo / brand ---- */
.logo{width:42px;height:42px;border-radius:11px;object-fit:cover;
  background:var(--panel2);flex:none}
.logo.badge{display:flex;align-items:center;justify-content:center;
  font-weight:700;font-size:16px;color:var(--onaccent);background:var(--accent)}
.brand{display:flex;align-items:center;gap:12px;min-width:0}
.brand>div{min-width:0;overflow:hidden}
.brandname{font-weight:600;font-size:17px;line-height:1.3;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.brandsub{color:var(--dim);font-size:14px;line-height:1.35;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

/* ---- players ---- */
.players{list-style:none;margin:0;padding:0}
.players li{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;padding:10px 0;
  border-bottom:1px solid var(--edge)}
.players li:last-child{border-bottom:0;padding-bottom:0}
.avatar{width:32px;height:32px;border-radius:9px;flex:none;display:flex;
  align-items:center;justify-content:center;font-size:13px;font-weight:600;
  color:var(--accent2);background:var(--accenttint)}
.players .pname{font-weight:600}
.players .psince{color:var(--dim);font-size:14px;white-space:nowrap}
.players .pmeta{color:var(--dim2);font-size:12.5px;font-family:var(--mono);margin-left:auto}
.players .pping{color:var(--dim);background:rgba(255,255,255,.07)}
.players .pping.good{color:var(--ok);background:var(--oktint)}
.players .pping.mid{color:var(--warn);background:var(--warntint)}
.players .pping.bad{color:var(--bad);background:var(--badtint)}
.players .pbtn{flex:none;padding:4px 10px;font-size:14px}

/* ---- toast / replies ---- */
.toast{position:sticky;top:10px;z-index:20;display:none;background:var(--panel);
  border:1px solid var(--edge2);border-radius:var(--r2);padding:13px 16px;
  margin:0 0 18px;box-shadow:0 16px 36px -16px #05000f}
.toast.ok{border-color:#1e6a4a;background:#122b29}
.toast.bad{border-color:var(--badline);background:#3a1020}
.toast.ok b{color:var(--ok)}
.toast.bad b{color:#ffc0c6}
.toast b{font-size:15px;font-weight:600}
.toast span{display:block;margin-top:4px;font-family:var(--mono);font-size:12.5px;
  color:var(--dim);white-space:pre-wrap;word-break:break-word;max-height:150px;overflow:auto}
pre.reply{margin:0;white-space:pre-wrap;word-break:break-word;
  font-family:var(--mono);font-size:12.5px;color:var(--dim);max-height:190px;overflow:auto}

/* ===================== public page ===================== */
/* the sun sits right of the title, which is kept clear of it */
body.pub{--sy:60px;--sx:calc(50% + 190px);--sun:calc(50% + 280px)}
.topbar{display:flex;align-items:center;justify-content:space-between;
  gap:18px;padding:22px 30px;max-width:1100px;margin:0 auto}
.topright{display:flex;align-items:center;gap:12px}
.pubwrap{max-width:1100px;margin:0 auto;padding:0 30px 56px}
.hero{display:flex;align-items:flex-end;min-height:176px;margin:0 0 54px}
.hero>div{max-width:62%}
.hero h1{font-size:42px;line-height:1.08;letter-spacing:-.03em;font-weight:700;
  text-wrap:balance;overflow-wrap:anywhere}
.hero p{margin:12px 0 0;font-size:17px;line-height:1.45;max-width:56ch}
.hero p:empty{display:none}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));
  gap:22px 24px;margin:0 0 18px;padding:20px 24px 22px}
.stat .lbl,.metric .lbl{font-size:14.5px;color:var(--dim)}
.stat .val{margin-top:2px;font-size:28px;line-height:1.2;font-weight:600;letter-spacing:-.02em}
.stat .sub{color:var(--dim);font-size:14px;margin-top:2px}
.cols{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,.95fr);gap:18px;align-items:start}
.copyrow{display:flex;align-items:center;gap:14px;justify-content:space-between;
  padding:12px 0;border-bottom:1px solid var(--edge)}
.card>h2+.copyrow{padding-top:0}
.copyrow .cv{font-size:17px;font-weight:500;word-break:break-all}
.copyrow button{flex:none}
.links{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0 0}
.links a{display:inline-flex;align-items:center;padding:0 17px;min-height:40px;
  border-radius:var(--r2);border:1px solid var(--accentline);color:var(--accent);
  font-size:15px;font-weight:600;transition:background-color .12s,border-color .12s}
.links a:hover{border-color:var(--accent);background:var(--accenttint);text-decoration:none}
.demologin{display:flex;flex-wrap:wrap;align-items:center;gap:6px 12px;margin:18px 0 0;
  padding:14px 18px;border-radius:var(--r);background:var(--panel2);
  border:1px solid var(--edge);font-size:15px;color:var(--dim)}
.demologin b,.demologin .mono{color:var(--ink)}
.demologin b{font-weight:600}
.demologin a{font-weight:600}
details.det{margin-top:14px}
details.det summary{display:flex;align-items:center;gap:9px;width:fit-content;
  cursor:pointer;color:var(--dim);font-size:14.5px;list-style:none;border-radius:4px}
details.det summary:hover{color:var(--ink)}
details.det summary::-webkit-details-marker{display:none}
details.det summary::before{content:"";width:6px;height:6px;margin-left:1px;
  border:solid currentColor;border-width:0 2px 2px 0;transform:rotate(-45deg);transition:transform .12s}
details.det[open] summary::before{transform:rotate(45deg)}
details.det .fp{font-family:var(--mono);font-size:12.5px;color:var(--dim);
  word-break:break-all;margin-top:8px;line-height:1.6}
footer.pub{margin-top:30px;color:var(--dim2);font-size:14px;display:flex;
  gap:4px 8px;align-items:center;flex-wrap:wrap}
footer.pub a{color:var(--dim)}

@media(max-width:1080px){
  body.pub{--sx:calc(50% + 90px);--sun:calc(50% + 180px)}
  .hero h1{font-size:36px}
  .stats{grid-template-columns:repeat(auto-fit,minmax(140px,1fr))}
  .cols{grid-template-columns:minmax(0,.9fr) minmax(0,1.1fr)}
  .copyrow .cv{font-size:15.5px}
}
/* narrow: the sunset gets its own band and the title goes under it, on the sea */
@media(max-width:760px){
  body.pub{--k:.72;--sy:8px;--sx:calc(50% - 20px);--sun:calc(50% + 45px)}
  .topbar{padding:18px 18px}
  .pubwrap{padding:0 18px 44px}
  .hero{min-height:0;margin:118px 0 26px}
  .hero>div{max-width:none}
  .hero h1{font-size:32px}
  .hero p{font-size:16px}
  .stats{grid-template-columns:repeat(2,minmax(0,1fr));padding:18px}
  .cols{grid-template-columns:minmax(0,1fr)}
  .copyrow .cv{font-size:15.5px}
  .card{padding:20px 18px}
}

/* ===================== sign in ===================== */
/* the same scene, larger, with the sun centred so it sets behind the card */
body.pub:has(.loginwrap){--k:1.6;--sy:0px;
  --sx:calc(50% - 90px*var(--k));--sun:50%}
.loginwrap{max-width:460px;margin:0 auto;padding:24px 20px 48px}
.loginwrap .brand{height:42px}
.logincard{margin-top:calc(190px*var(--k) - 66px);padding:30px 32px 30px;
  border-color:var(--edge2);box-shadow:0 30px 70px -24px #05000f}
.logincard>h2{font-size:30px;line-height:1.15;font-weight:700;letter-spacing:-.03em;margin:0}
.logincard label{display:block;margin:18px 0 6px;font-size:15px;color:var(--dim)}
.logincard input{width:100%;padding:12px 14px;font-size:16px}
.logincard button{min-height:50px;font-size:16px;margin-top:10px}
.loginerr{margin-top:18px;padding:11px 14px;border-radius:var(--r2);
  background:#3a1020;border:1px solid var(--badline);color:#ffc0c6;font-size:15px}
@media(max-height:800px),(max-width:560px){body.pub:has(.loginwrap){--k:1.15}}
@media(max-height:640px){body.pub:has(.loginwrap){--k:.8}}
@media(max-width:560px){.logincard{padding:26px 22px}}

/* ===================== admin page ===================== */
/* the scene is a low band behind the title, beside the sidebar */
body.adm{--k:.56;--sx:350px;--sun:692px}
body.adm::before{left:252px}
.shell{display:grid;grid-template-columns:252px minmax(0,1fr);min-height:100vh}
.side{background:var(--panel2);border-right:1px solid var(--edge);padding:20px 14px;
  display:flex;flex-direction:column;gap:18px;position:sticky;top:0;
  height:100vh;overflow-y:auto;scrollbar-width:thin;scrollbar-color:var(--edge) transparent}
.side .brand{padding:0 6px 4px;flex:none}
nav.tabs{display:flex;flex-direction:column;gap:2px}
nav.tabs button{text-align:left;border:0;padding:9px 12px;color:var(--dim);
  font-size:15.5px;font-weight:500}
nav.tabs button:hover{background:rgba(255,255,255,.06);color:var(--ink)}
nav.tabs button.on{background:var(--accenttint);color:var(--accent);font-weight:600}
.sidefoot{margin-top:auto;color:var(--dim);font-size:14px;line-height:1.7;
  border-top:1px solid var(--edge);padding:14px 6px 0}
.updnotice{display:none;text-align:left;width:100%;margin:0;padding:11px 13px;
  background:var(--warntint);border:1px solid #7d5f24;color:var(--warn)}
.updnotice:hover{background:rgba(240,185,87,.2);border-color:var(--warn)}
.updnotice b{display:block;font-size:14.5px;font-weight:600;line-height:1.35}
.updnotice span{display:block;margin-top:2px;font-size:13.5px;font-weight:400;color:var(--dim)}
.main{padding:22px 30px 70px;max-width:1080px;width:100%}
.mhead{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;
  min-height:88px;margin-bottom:40px}
.mhead h1{max-width:580px;font-size:30px;line-height:1.12;font-weight:700;
  letter-spacing:-.025em;text-wrap:balance;overflow-wrap:anywhere}
.mhead .pill{flex:none}
.pane{display:none}
.pane.on{display:block}
.pane>.card+.card,.pane>.metrics+.card{margin-top:18px}

/* ---- slide-in sidebar on narrow screens ---- */
.menubtn{display:none;flex:none;width:42px;height:42px;padding:0;margin:0;
  align-items:center;justify-content:center;flex-direction:column;gap:4px;
  background:rgba(15,6,36,.78);border:1px solid var(--edge2)}
.menubtn:hover{background:var(--panel);border-color:var(--accent)}
.menubtn span{display:block;width:18px;height:2px;border-radius:2px;
  background:var(--ink);transition:transform .18s,opacity .18s}
body.nav-open .menubtn span:nth-child(1){transform:translateY(6px) rotate(45deg)}
body.nav-open .menubtn span:nth-child(2){opacity:0}
body.nav-open .menubtn span:nth-child(3){transform:translateY(-6px) rotate(-45deg)}
.scrim{display:none;position:fixed;inset:0;background:rgba(8,3,18,.8);
  opacity:0;pointer-events:none;transition:opacity .18s;z-index:50}
body.nav-open{overflow:hidden}
/* no room for the sun beside the title: keep the sky, drop the picture */
@media(max-width:1160px){
  body.adm{--scene:none}
  .mhead h1{max-width:none}
}
@media(max-width:900px){
  body.adm{--k:.38;--sun:70%}
  body.adm::before{left:0}
  .shell{grid-template-columns:minmax(0,1fr)}
  .menubtn{display:inline-flex}
  /* the sidebar is off-canvas: a drawer that slides in from the left */
  .side{position:fixed;top:0;left:0;bottom:0;height:100vh;height:100dvh;
    width:min(78vw,288px);padding:18px 14px;
    transform:translateX(-102%);transition:transform .22s ease;
    z-index:60;overflow-x:hidden;box-shadow:0 0 48px rgba(3,0,10,.7)}
  body.nav-open .side{transform:translateX(0)}
  .scrim{display:block}
  body.nav-open .scrim{opacity:1;pointer-events:auto}
  nav.tabs button{padding:11px 12px}
  .main{padding:20px 16px 56px}
  .mhead{align-items:center;gap:12px;min-height:0;margin-bottom:36px}
  .mhead h1{flex:1;min-width:0;font-size:20px;letter-spacing:-.015em;
    overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
}

/* ---- overview: one panel of meters ---- */
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(156px,1fr));
  gap:22px 26px;padding:20px 24px 22px}
.metric{min-width:0}
.metric .lbl{display:flex;justify-content:space-between}
.metric .val{margin:2px 0 10px;font-size:25px;line-height:1.2;font-weight:600;letter-spacing:-.02em}
.bar{height:6px;border-radius:99px;background:rgba(255,255,255,.1);overflow:hidden}
.bar>i{display:block;height:100%;width:0;border-radius:99px;
  background:var(--accent);transition:width .4s ease}
.bar.warn>i{background:var(--warn)}
.bar.bad>i{background:var(--bad)}
.metric .sub{color:var(--dim);font-size:14px;line-height:1.4;margin-top:9px;overflow-wrap:anywhere}
.metric .sub:empty{display:none}

@media(max-width:900px){
  .metrics{grid-template-columns:repeat(auto-fit,minmax(122px,1fr));gap:20px}
}

/* ---- lists: one surface, rows divided by a line ---- */
.reslist,.modlist,.histlist,.activity{display:flex;flex-direction:column;
  border:1px solid var(--edge);border-radius:var(--r2);background:var(--panel2);overflow:hidden}
.activity{margin-top:12px}
.activity:empty,.modlist:empty,.reslist:empty,.histlist:empty{display:none}
.resrow,.modrow,.histrow,.actrow{padding:0 14px;min-width:0}
.reslist>*+*,.modlist>*+*,.histlist>*+*,.activity>*+*{border-top:1px solid var(--edge)}
.reslist>.empty,.modlist>.empty,.histlist>.empty,.activity>.empty{padding:12px 14px}

/* ---- activity log (Overview > Last action) ---- */
.actrow>summary,.histrow>summary{display:flex;gap:10px;align-items:center;cursor:pointer;
  padding:10px 0;list-style:none;font-size:14.5px;min-width:0;overflow:hidden}
.actrow>summary::-webkit-details-marker,.histrow>summary::-webkit-details-marker{display:none}
.actrow>summary:focus-visible,.histrow>summary:focus-visible{outline-offset:-2px}
.actrow .acttime{flex:0 0 66px;color:var(--dim2);font-size:14px}
.actrow .actname{font-weight:600;white-space:nowrap}
.actrow .actargs{color:var(--dim);min-width:0;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.actrow .actpill{margin-left:auto;flex:none}
.actrow.ok .actpill{color:var(--ok);background:var(--oktint)}
.actrow.bad .actpill{color:var(--bad);background:var(--badtint)}
.actrow .acttext{margin:0 0 12px;white-space:pre-wrap;word-break:break-word;
  font-family:var(--mono);font-size:12.5px;color:var(--dim);max-height:220px;overflow:auto}

/* ---- chat ---- */
.chatlist{max-height:520px;overflow-y:auto;padding:0 2px 6px;
  display:flex;flex-direction:column;gap:2px;scrollbar-width:thin}
.chatmsg{display:flex;gap:12px;align-items:baseline;padding:6px 10px;
  border-radius:var(--r3);line-height:1.5}
.chatmsg:nth-child(odd){background:rgba(255,255,255,.035)}
.chatmsg .chattime{flex:0 0 46px;color:var(--dim2);font-size:14px}
.chatmsg .chatbody{min-width:0;word-break:break-word;font-size:15px}
.chatmsg .chatauthor{color:var(--accent2);font-weight:600}
.chatmsg .chattext{color:var(--ink)}
.chatmsg.me .chatbody i{color:var(--dim);font-style:italic}
.chatmsg.near .chattext{color:var(--dim)}
.chatmsg.server .chatauthor,.chatmsg.server .chattext{color:var(--warn)}
.chatmsg .chattag{margin-left:6px}
/* the admin tag FasterMP puts in front of an admin's chat lines */
.chatmsg .chatadm{margin-right:2px;color:var(--warn);background:var(--warntint)}

/* ---- resources ---- */
.resrow{display:flex;align-items:center;gap:14px;padding-top:12px;padding-bottom:12px}
.resrow .resmain{min-width:0;flex:1}
.resrow .restop{display:flex;gap:4px 10px;align-items:center;flex-wrap:wrap}
.resrow .restop>b{font-weight:600;font-size:16px}
.resrow .resver{color:var(--dim2);font-size:14px}
.resrow .resstate{font-size:13px;padding:1px 9px 1px 8px;gap:6px}
.resrow .resstate .dot{width:6px;height:6px}
.resrow .resdesc{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.resrow .resmeta{color:var(--dim2);font-size:14px;white-space:nowrap;flex:none}
.resrow .resrestart{flex:none;padding:5px 11px;font-size:14px}
.switch{position:relative;flex:none;width:42px;height:24px;display:inline-block;cursor:pointer}
.switch input{position:absolute;opacity:0;width:100%;height:100%;margin:0;cursor:pointer;z-index:2}
.switch .track{position:absolute;inset:0;border-radius:999px;z-index:1;pointer-events:none;
  background:var(--well);border:1px solid var(--edge2);transition:background-color .15s,border-color .15s}
.switch .track::after{content:"";position:absolute;top:3px;left:3px;width:16px;height:16px;
  border-radius:50%;background:var(--dim);transition:transform .15s,background-color .15s}
.switch input:checked + .track{background:var(--accent);border-color:var(--accent)}
.switch input:checked + .track::after{transform:translateX(18px);background:var(--onaccent)}
.switch input:disabled + .track{opacity:.55}
.switch input:focus-visible + .track{outline:2px solid var(--accent);outline-offset:2px}
.switch.off{opacity:.4;cursor:default}
.resbox{display:flex;align-items:center;gap:12px;margin:0 0 14px;min-width:0}
.resbox input{flex:1;min-width:0}
.resbox input[type=search]{-webkit-appearance:none;appearance:none}
.resbox input[type=search]::-webkit-search-cancel-button{cursor:pointer}

/* ---- console ---- */
.conbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:0 0 12px}
.conlog{height:480px;overflow-y:auto;background:#0a0420;border:1px solid var(--edge);
  border-radius:var(--r2);padding:12px 14px;font-family:var(--mono);
  font-size:12.5px;line-height:1.6;scrollbar-width:thin}
.conline{display:flex;gap:12px;white-space:pre-wrap;word-break:break-word}
.conline .contime{flex:0 0 62px;color:var(--dim2)}
.conline .context{min-width:0;color:var(--ink)}
.conline.k-stats .context{color:var(--dim2)}
.conline.k-chat .context{color:var(--accent2)}
.coninput{display:flex;gap:10px;margin-top:12px;align-items:center}
.coninput input{flex:1;min-width:0}

/* ---- moderation, backups, files, accounts ---- */
.modrow{display:flex;align-items:center;gap:12px;padding-top:8px;padding-bottom:8px;min-height:50px}
.modrow>b{color:var(--dim);font-weight:500;min-width:30px}
.modrow .modname{font-weight:600;overflow-wrap:anywhere}
.modrow .modmeta{color:var(--dim2);font-size:14px}
.modrow .modreason{color:var(--dim);font-size:14.5px;min-width:0;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.modrow button{flex:none;padding:5px 11px;font-size:14px}
.modrow>button:not(button ~ button){margin-left:auto}
.modrow .rowacts{display:flex;gap:2px;margin-left:auto;flex:none}
textarea.fileedit{width:100%;min-height:260px;font-family:var(--mono);
  font-size:12.5px;line-height:1.6;white-space:pre;overflow:auto}

/* ---- player history ---- */
.histrow .dot{width:8px;height:8px;border-radius:50%;background:var(--ok);flex:none}
.histrow .dot.off{background:var(--edge2)}
.histrow .histname{font-weight:600}
.histrow .histkey{color:var(--dim2);font-family:var(--mono);font-size:12.5px}
.histrow .histmeta{color:var(--dim);font-size:14px;margin-left:auto;white-space:nowrap}
.histrow .histbody{padding:2px 0 14px}
.histrow .histvisits{font-size:14px;color:var(--dim);max-height:160px;overflow:auto;margin-bottom:12px}
.histrow .histvisit{padding:2px 0}
.histrow .histnotes{display:block;width:100%;margin-bottom:10px}

/* ---- branding ---- */
.linkrow{display:flex;gap:10px;align-items:center;margin-bottom:10px}
.linkrow input:first-child{flex:0 0 172px}
.linkrow input:last-of-type{flex:1;min-width:160px}
.svgprev{width:64px;height:64px;border-radius:12px;border:1px solid var(--edge2);
  background:var(--panel2);object-fit:cover}
.split{display:grid;grid-template-columns:1fr 1fr;gap:18px}

@media(max-width:760px){.split{grid-template-columns:1fr}}
/* narrow screens: a label (150-170px) plus a 200px .grow input does not fit */
@media(max-width:620px){
  .metrics{grid-template-columns:repeat(2,minmax(0,1fr));padding:18px}
  .card>h2 .hint{margin-left:0;flex-basis:100%}
  .row{flex-wrap:wrap;gap:6px 12px}
  .row>.k[style]{flex-basis:100% !important}
  .row .grow,.row input,.row select{min-width:0;flex:1 1 auto;max-width:100%}
  .row input[type=time],.row input[type=checkbox],.row input[type=radio]{flex:0 0 auto}
  .linkrow{flex-wrap:wrap}
  .linkrow input:first-child{flex:1 1 100%}
  .linkrow input:last-of-type{flex:1 1 60%;min-width:0}
  .resrow{flex-wrap:wrap;gap:8px 14px}
  .resrow .resmeta{order:3;margin-left:56px}
  .resrow .resrestart{order:4;margin-left:auto}
  .resrow .resmain{flex-basis:calc(100% - 56px)}
  .resrow .resdesc{white-space:normal}
  .modrow{flex-wrap:wrap;gap:4px 12px}
  .histrow>summary{flex-wrap:wrap;gap:4px 10px}
  .histrow .histmeta{margin-left:0;flex-basis:100%}
  .players .pmeta{margin-left:0}
}

/* the updates card, when the sidebar notice jumps to it */
#updCard,#dashUpdCard{scroll-margin-top:16px}
#updCard.flash,#dashUpdCard.flash{animation:updflash 1.8s ease-out 1}
@keyframes updflash{
  0%{border-color:var(--warn);box-shadow:0 0 0 3px rgba(240,185,87,.35)}
  100%{border-color:var(--edge);box-shadow:0 0 0 3px rgba(240,185,87,0)}
}
@media(prefers-reduced-motion:reduce){
  *,*::before,*::after{animation:none!important;transition:none!important}
  #updCard.flash,#dashUpdCard.flash{border-color:var(--warn)}
}
''')

PUBLIC_HTML = '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">\n<meta name="viewport" content="width=device-width,initial-scale=1">\n<meta name="theme-color" content="#12072a">\n<meta name="description" content="__DESC__">\n<title>__TITLE__</title>\n<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=\'http://www.w3.org/2000/svg\' viewBox=\'0 0 32 32\'%3E%3Crect width=\'32\' height=\'32\' rx=\'7\' fill=\'%231e103f\'/%3E%3Ccircle cx=\'16\' cy=\'16\' r=\'7\' fill=\'%232fe6d2\'/%3E%3C/svg%3E">\n<style>__CSS__</style></head>\n<body class="pub">\n\n<header class="topbar">\n  <div class="brand">\n    __LOGO__\n    <div>\n      <div class="brandname" id="brandName">__BRAND__</div>\n      <div class="brandsub" id="tagline">__TAGLINE__</div>\n    </div>\n  </div>\n  <div class="topright">\n    <span class="pill neutral" id="statePill"><span class="dot"></span><span id="stateText">Checking&hellip;</span></span>\n  </div>\n</header>\n\n<div class="pubwrap">\n\n  <section class="hero">\n    <div>\n      <h1 id="name">__NAME__</h1>\n      <p id="desc">__DESC__</p>\n    </div>\n  </section>\n\n  <section class="stats">\n    <div class="stat">\n      <div class="lbl">Players online</div>\n      <div class="val" id="pcount">0</div>\n      <div class="sub" id="pmax">&nbsp;</div>\n    </div>\n    <div class="stat">\n      <div class="lbl">Uptime</div>\n      <div class="val" id="uptime">&ndash;</div>\n      <div class="sub">since the last restart</div>\n    </div>\n    <div class="stat">\n      <div class="lbl">Who can join</div>\n      <div class="val" id="who">&ndash;</div>\n      <div class="sub" id="whonote">&nbsp;</div>\n    </div>\n    <div class="stat">\n      <div class="lbl">Build</div>\n      <div class="val" id="build">&ndash;</div>\n      <div class="sub">FasterMP server build</div>\n    </div>\n  </section>\n\n  <section class="cols">\n    <div class="card">\n      <h2>Players</h2>\n      <ul class="players" id="players"><li class="empty">Nobody connected right now.</li></ul>\n    </div>\n\n    <div class="card">\n      <h2>How to join</h2>\n      <div class="copyrow">\n        <div>\n          <div class="k">Server address</div>\n          <div class="cv" id="addr">&ndash;</div>\n        </div>\n        <button onclick="copyText(\'addr\',this)">Copy</button>\n      </div>\n      <div class="copyrow">\n        <div>\n          <div class="k">Invite code</div>\n          <div class="cv" id="invite">&ndash;</div>\n        </div>\n        <button onclick="copyText(\'invite\',this)">Copy</button>\n      </div>\n      <details class="det">\n        <summary>Server certificate fingerprint</summary>\n        <div class="fp" id="fp">&ndash;</div>\n      </details>\n      <p class="muted" style="margin:14px 0 0">\n        In game press <span class="mono">F8</span> for the server browser, or\n        <span class="mono">F9</span> for the console and enter the invite code.\n      </p>\n    </div>\n  </section>\n\n  <section class="links" id="links">__LINKS__</section>\n\n  <!-- DEMOSEC:START -->\n  <section class="demologin" id="demoLogin" style="display:none">\n    <b>Live demo</b>\n    <span>sign in to the admin panel as\n      <span class="mono" id="demoUser"></span> /\n      <span class="mono" id="demoPass"></span> &mdash; view only</span>\n    <a href="/admin">Open the panel &rarr;</a>\n  </section>\n  <!-- DEMOSEC:END -->\n\n  <footer class="pub">\n    <span>Status page for a FasterMP server &middot;</span>\n    <a href="https://github.com/traidy2222/FasterMP" rel="noopener">FasterMP by traidy2222</a>\n    <span>&middot;</span>\n    <a href="/admin">Admin</a>\n  </footer>\n</div>\n\n<script>\nconst WHONOTE = {home:\'this PC and home network\', friends:\'private, invite code only\',\n                 private:\'private, invite code only\', everyone:\'public server list\'};\nfunction esc(s){return String(s === undefined || s === null ? \'\' : s)\n  .replace(/[&<>"]/g,c=>({\'&\':\'&amp;\',\'<\':\'&lt;\',\'>\':\'&gt;\',\'"\':\'&quot;\'}[c]))}\nfunction fmtUp(s){\n  if(s===null||s===undefined) return \'-\';\n  const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);\n  if(d) return d+\'d \'+h+\'h\'; if(h) return h+\'h \'+m+\'m\';\n  return m+\'m \'+(s%60)+\'s\';\n}\nfunction initials(name){\n  const bits = String(name||\'S\').trim().split(/\\s+/).slice(0,2);\n  return bits.map(b=>b[0]||\'\').join(\'\').toUpperCase() || \'S\';\n}\nfunction copyText(id, btn){\n  const text = document.getElementById(id).textContent.trim();\n  if(!text || text === \'-\') return;\n  const done = () => { const old = btn.textContent; btn.textContent = \'Copied\';\n                       setTimeout(()=>btn.textContent = old, 1200); };\n  if(navigator.clipboard && navigator.clipboard.writeText){\n    navigator.clipboard.writeText(text).then(done).catch(()=>fallbackCopy(text,done));\n  } else fallbackCopy(text,done);\n}\nfunction fallbackCopy(text, done){\n  const ta = document.createElement(\'textarea\');\n  ta.value = text; document.body.appendChild(ta); ta.select();\n  try{ document.execCommand(\'copy\'); done(); }catch(e){}\n  document.body.removeChild(ta);\n}\nfunction renderLinks(links){\n  const box = document.getElementById(\'links\');\n  if(!box) return;\n  box.innerHTML = (links || []).map(l =>\n    \'<a href="\'+esc(l.url)+\'" target="_blank" rel="noopener noreferrer">\'+\n    esc(l.label)+\'</a>\').join(\'\');\n  box.style.display = (links && links.length) ? \'flex\' : \'none\';\n}\nfunction renderBranding(b){\n  if(!b) return;\n  const bn = document.getElementById(\'brandName\');\n  const tl = document.getElementById(\'tagline\');\n  if(bn && b.brand) bn.textContent = b.brand;\n  if(tl && b.tagline !== undefined) tl.textContent = b.tagline;\n  renderLinks(b.links);\n/*DEMOJS2:START*/  const dl = document.getElementById(\'demoLogin\');\n  if(dl){\n    const du = (b.demo_user || \'\').trim(), dp = (b.demo_pass || \'\').trim();\n    dl.style.display = (du && dp) ? \'flex\' : \'none\';\n    if(du && dp){\n      document.getElementById(\'demoUser\').textContent = du;\n      document.getElementById(\'demoPass\').textContent = dp;\n    }\n  }\n/*DEMOJS2:END*/}\nasync function tick(){\n  try{\n    const s = await (await fetch(\'/api/status\',{cache:\'no-store\'})).json();\n    const pn = s.public_name || s.name;\n    document.getElementById(\'name\').textContent = pn;\n    document.getElementById(\'desc\').textContent = s.description || \'\';\n    document.title = (s.branding && s.branding.brand)\n      ? s.branding.brand + \' - \' + pn : pn;\n\n    const pill = document.getElementById(\'statePill\');\n    pill.className = \'pill \' + (s.online ? \'on\' : \'off\');\n    document.getElementById(\'stateText\').textContent = s.online ? \'Online\' : \'Offline\';\n\n    document.getElementById(\'uptime\').textContent = fmtUp(s.uptime_seconds);\n    document.getElementById(\'pcount\').textContent = s.player_count;\n    document.getElementById(\'pmax\').textContent = s.config && s.config.max_players\n      ? \'of \' + s.config.max_players + \' slots\' : \'\';\n    document.getElementById(\'build\').textContent = s.build || \'-\';\n    document.getElementById(\'who\').textContent = s.who || \'-\';\n    document.getElementById(\'whonote\').textContent = WHONOTE[s.who] || \'\';\n    document.getElementById(\'addr\').textContent = s.address;\n    document.getElementById(\'fp\').textContent = s.fingerprint || \'-\';\n    document.getElementById(\'invite\').textContent = s.invite || \'-\';\n\n    const ul = document.getElementById(\'players\');\n    if(!s.players.length){\n      ul.innerHTML = \'<li class="empty">Nobody connected right now.</li>\';\n    } else {\n      ul.innerHTML = s.players.map(p =>\n        \'<li><span class="avatar">\'+esc(initials(p.name))+\'</span>\'+\n        \'<span class="pname">\'+esc(p.name)+\'</span>\'+\n        \'<span class="psince">\' + (p.connected_s === null || p.connected_s === undefined\n            ? \'\' : fmtUp(p.connected_s)) + \'</span>\'+\n        \'<span class="pmeta">#\'+p.id+\' &middot; \'+esc(p.key)+\'</span></li>\').join(\'\');\n    }\n    renderBranding(s.branding);\n  }catch(e){}\n}\ntick(); setInterval(tick, 5000);\n</script>\n</body></html>\n'

ADMIN_HTML = '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">\n<meta name="viewport" content="width=device-width,initial-scale=1">\n<meta name="theme-color" content="#12072a">\n<title>Admin &mdash; __NAME__</title>\n<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns=\'http://www.w3.org/2000/svg\' viewBox=\'0 0 32 32\'%3E%3Crect width=\'32\' height=\'32\' rx=\'7\' fill=\'%231e103f\'/%3E%3Ccircle cx=\'16\' cy=\'16\' r=\'7\' fill=\'%232fe6d2\'/%3E%3C/svg%3E">\n<style>__CSS__</style></head>\n<body class="adm">\n<div class="shell">\n\n  <aside class="side">\n    <div class="brand">\n      <span id="sideLogoBox">__LOGO__</span>\n      <div>\n        <div class="brandname" id="sideBrand">__BRAND__</div>\n        <div class="brandsub" id="name2">__NAME__</div>\n      </div>\n    </div>\n    <nav class="tabs" id="tabs">\n      <button data-pane="overview" class="on">Overview</button>\n      <button data-pane="players">Players</button>\n      <button data-pane="chat">Chat</button>\n      <button data-pane="console">Console</button>\n      <button data-pane="settings">Server settings</button>\n      <button data-pane="world">World</button>\n      <button data-pane="resources">Resources</button>\n      <button data-pane="files">Files</button>\n<!-- DEVNAV:START -->\n      <button data-pane="dev">Developers</button>\n      <!-- DEVNAV:END -->\n      <button data-pane="branding">Branding</button>\n      <button data-pane="admins">Admins</button>\n      <button data-pane="users">Users</button>\n    </nav>\n    <button class="updnotice" id="updNotice" onclick="openUpdates()">\n      <b id="updNoticeTitle"></b>\n      <span id="updNoticeSub"></span>\n    </button>\n    <div class="sidefoot">\n      signed in as <span class="mono">__USER__</span><br>\n      <a href="/" target="_blank" rel="noopener">public page</a> &middot;\n      <a href="/admin/logout" onclick="window.__leaving=1">sign out</a>\n    </div>\n  </aside>\n  <div class="scrim" id="scrim" onclick="closeSide()"></div>\n\n  <main class="main">\n    <div class="mhead">\n      <button class="menubtn" id="sideToggle" type="button"\n              aria-label="Open the menu" aria-controls="tabs" aria-expanded="false"\n              onclick="toggleSide()"><span></span><span></span><span></span></button>\n      <h1 id="name">__NAME__</h1>\n      <span class="pill neutral" id="statePill"><span class="dot"></span><span id="stateText">&hellip;</span></span>\n    </div>\n\n    <div class="toast" id="toast"><b id="toastTitle"></b><span id="toastText"></span></div>\n\n    <!-- ================= overview ================= -->\n    <section class="pane on" data-pane="overview">\n      <div class="metrics">\n        <div class="metric">\n          <div class="lbl"><span>Players</span></div>\n          <div class="val" id="ovPlayers">&ndash;</div>\n          <div class="bar" id="ovPlayersBar"><i></i></div>\n          <div class="sub" id="ovPlayersSub">&ndash;</div>\n        </div>\n        <div class="metric">\n          <div class="lbl"><span>CPU</span><span id="cpuTag" class="tag" style="display:none">host</span></div>\n          <div class="val" id="hostCpu">&ndash;</div>\n          <div class="bar" id="hostCpuBar"><i></i></div>\n          <div class="sub" id="hostLoad">&ndash;</div>\n        </div>\n        <div class="metric">\n          <div class="lbl"><span>Memory</span></div>\n          <div class="val" id="hostMem">&ndash;</div>\n          <div class="bar" id="hostMemBar"><i></i></div>\n          <div class="sub" id="hostMemSub">&ndash;</div>\n        </div>\n        <div class="metric">\n          <div class="lbl"><span>Storage</span></div>\n          <div class="val" id="hostDisk">&ndash;</div>\n          <div class="bar" id="hostDiskBar"><i></i></div>\n          <div class="sub" id="hostDiskSub">&ndash;</div>\n        </div>\n        <div class="metric">\n          <div class="lbl"><span>Game container</span></div>\n          <div class="val" id="ctCpu">&ndash;</div>\n          <div class="bar" id="ctMemBar"><i></i></div>\n          <div class="sub" id="ctMem">&ndash;</div>\n        </div>\n      </div>\n\n      <div class="card">\n        <h2>Server control</h2>\n        <div class="row"><span class="k">State</span><span class="v" id="state2">&ndash;</span></div>\n        <div class="row"><span class="k">Uptime</span><span class="v" id="uptime">&ndash;</span></div>\n        <div class="row"><span class="k">Console reply age</span><span class="v" id="seen">&ndash;</span></div>\n        <div class="row"><span class="k">Host uptime</span><span class="v" id="hostUp">&ndash;</span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button onclick="act(this,\'restart\')">Restart</button>\n          <button onclick="act(this,\'server_start\')">Start server</button>\n          <button class="danger" onclick="act(this,\'server_stop\')">Stop server</button>\n        </div>\n        <div class="flex" style="margin-top:10px">\n          <span class="k">Restart in</span>\n          <input id="restartIn" style="width:96px" placeholder="5m" list="restartInList">\n          <datalist id="restartInList">\n            <option value="1m"></option><option value="5m"></option>\n            <option value="10m"></option><option value="30m"></option>\n          </datalist>\n          <button onclick="act(this,\'restart_in\', document.getElementById(\'restartIn\').value)">Schedule</button>\n          <span class="muted">seconds (<span class="mono">90</span>) or minutes\n            (<span class="mono">5m</span>), an hour at most</span>\n        </div>\n        <div class="row"><span class="k">Watchdog</span>\n          <span class="flex" style="gap:10px">\n            <span class="muted" id="wdState">&ndash;</span>\n            <label class="autoopt"><input type="checkbox" id="wdEnabled"\n                   onchange="saveWatchdog(this)">\n              <span class="muted">restart if the console goes silent</span></label>\n          </span></div>\n        <p class="muted" style="margin:12px 0 0">\n          <span class="mono">Restart</span> warns players in game when anyone is\n          connected, and restarts straight away when nobody is on.</p>\n      </div>\n\n      \n\n      <div class="card">\n        <h2>Last action <span class="hint" id="activityHint"></span></h2>\n        <pre class="reply" id="reply">-</pre>\n        <div id="activityList" class="activity"></div>\n      </div>\n    </section>\n\n    <!-- ================= players ================= -->\n    <section class="pane" data-pane="players">\n      <div class="card">\n        <h2>Connected players <span class="hint" id="pcountHint"></span></h2>\n        <ul class="players" id="players"><li class="empty">Nobody connected.</li></ul>\n      </div>\n\n      <div class="card">\n        <h2>Announce</h2>\n        <div class="flex">\n          <input id="msg" class="grow" placeholder="message to every player in game">\n          <button onclick="act(this,\'announce\', document.getElementById(\'msg\').value)">Send</button>\n        </div>\n      </div>\n\n      <div class="card">\n        <h2>Kick / ban</h2>\n        <div class="flex">\n          <input id="kickid" placeholder="#id" style="width:88px">\n          <input id="kickreason" class="grow" placeholder="reason (shown to the player)">\n          <button onclick="act(this,\'kick\', document.getElementById(\'kickid\').value, document.getElementById(\'kickreason\').value)">Kick</button>\n          <button class="danger" onclick="act(this,\'ban\', document.getElementById(\'kickid\').value, document.getElementById(\'kickreason\').value)">Ban</button>\n        </div>\n        <p class="muted" style="margin:12px 0 0">The <span class="mono">#id</span> is\n          the number beside the name in the list above.</p>\n      </div>\n\n      <div class="card">\n        <h2>Player history <span class="hint" id="histHint"></span></h2>\n        <div class="flex" style="margin-bottom:12px">\n          <input id="histSearch" class="grow" placeholder="search by name or key"\n                 autocomplete="off" oninput="histLoad()">\n        </div>\n        <div id="histList" class="histlist"><div class="empty">Loading&hellip;</div></div>\n        <p class="muted" style="margin:12px 0 0">\n          Every visit is recorded while the panel runs. Playtime is the total\n          seen across those visits; a note is yours to keep.</p>\n      </div>\n\n<div class="card">\n        <h2>Bans <span class="hint" id="banCount"></span></h2>\n        <div id="banList" class="modlist"></div>\n        <p class="muted" style="margin:12px 0 0">\n          A ban is for the player\'s key. Lifting one takes effect at once\n          (<span class="mono">unban &lt;number&gt;</span>).</p>\n      </div>\n\n<div class="card">\n        <h2>Turned away lately <span class="hint">whitelist refusals</span></h2>\n        <div id="refList" class="modlist"></div>\n      </div>\n    </section>\n\n    <!-- ================= chat ================= -->\n    <section class="pane" data-pane="chat">\n      <div class="card">\n        <h2>Game chat <span class="hint" id="chatHint">live from the server console</span></h2>\n        <div id="chatList" class="chatlist"><div class="empty">No chat yet.</div></div>\n        <p class="muted" style="margin:14px 0 0">\n          Everything the server prints for chat: what players say, <span\n          class="mono">/me</span>, <span class="mono">/l</span> near talk and\n          <span class="mono">/say</span>. Whispers (<span class="mono">/w</span>)\n          are never printed by the game, so they cannot appear here.\n          Messages are kept in memory only.</p>\n      </div>\n    </section>\n\n    <!-- ================= console ================= -->\n    <section class="pane" data-pane="console">\n      <div class="card">\n        <h2>Console <span class="hint" id="conHint">&ndash;</span></h2>\n        <div class="conbar">\n          <button id="conPause" onclick="conTogglePause()">Pause</button>\n          <input id="conFilter" class="grow" placeholder="filter the lines shown"\n                 oninput="conRedraw()" autocomplete="off">\n          <label class="autoopt"><input type="checkbox" id="conNoStats"\n                 checked onchange="conRedraw()">\n            <span class="muted">hide stats</span></label>\n          <button onclick="conClear()">Clear</button>\n        </div>\n        <div id="conLog" class="conlog"><div class="empty">Loading&hellip;</div></div>\n        <div class="coninput">\n          <input id="conCmd" class="grow mono" placeholder="type a server console command and press Enter"\n                 autocomplete="off" spellcheck="false" onkeydown="conKey(event)">\n          <button class="primary" onclick="conSend(this)">Send</button>\n        </div>\n        <p class="muted" style="margin:10px 0 0">\n          Up and Down recall what you sent. This is the raw server console &mdash;\n          the same commands the server window takes (<span class="mono">help</span>\n          lists them). The newest\n          <span class="mono" id="conKept">&ndash;</span> lines are kept in memory.</p>\n      </div>\n\n      <div class="card">\n        <h2>Search the log <span class="hint">the whole console file, not just what is shown</span></h2>\n        <div class="flex">\n          <input id="conSearchQ" class="grow" placeholder="find a line in the console log"\n                 autocomplete="off" onkeydown="if(event.key===\'Enter\')conSearch()">\n          <button onclick="conSearch()">Search</button>\n        </div>\n        <div id="conSearchOut" class="conlog" style="display:none;margin-top:12px"></div>\n      </div>\n    </section>\n\n    <!-- ================= settings ================= -->\n    <section class="pane" data-pane="settings">\n      <div class="card">\n        <h2>Server details <span class="hint">restarts the server</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          Read from <span class="mono">server.toml</span> and kept in step with\n          it. <b>Save</b> writes what changed and restarts the server &mdash;\n          players are warned in game first.</p>\n        <!-- DEVNOTE:START -->\n        <p class="muted" style="margin:0 0 14px">\n          <b>SIXM_DEV is on</b>: the server is published with the credit on\n          its name &mdash; the game and the public page both show\n          <span class="mono">__DEVNAME__</span>. The panel shows and edits\n          your own name here; the credit is added on the way out and cannot\n          be removed while the flag is set.</p>\n        <!-- DEVNOTE:END -->\n        <div class="row"><span class="k" style="flex:0 0 150px">Name</span>\n          <input id="cfgName" class="grow" maxlength="64" oninput="markDirty(\'name\')"></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Description</span>\n          <input id="cfgDesc" class="grow" maxlength="200" oninput="markDirty(\'description\')"></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Tags</span>\n          <input id="cfgTags" class="grow" placeholder="eu, chill" oninput="markDirty(\'tags\')"></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Max players</span>\n          <input id="cfgMax" style="width:96px" maxlength="2" inputmode="numeric" oninput="markDirty(\'max_players\')"></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Welcome message</span>\n          <input id="cfgWelcome" class="grow" maxlength="200" placeholder="shown only to the player who joins" oninput="markDirty(\'welcome\')"></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveDetails(this)">Save</button>\n          <button onclick="reloadFields()">Reload from server</button>\n          <span class="muted" id="dirtyNote" style="display:none">unsaved changes</span>\n        </div>\n      </div>\n\n<div class="card">\n        <h2>Who can join</h2>\n        <div class="flex">\n          <select id="whosel" onchange="whoTouched=true">\n            <option value="home">home &mdash; this PC and home network</option>\n            <option value="friends">friends &mdash; private, invite code only</option>\n            <option value="everyone">everyone &mdash; public server list</option>\n          </select>\n          <button class="primary" id="whoSet" onclick="act(this,\'who\', document.getElementById(\'whosel\').value)">Set</button>\n          <span class="muted">the server reports <span class="mono" id="who">&ndash;</span></span>\n        </div>\n        <p class="muted" style="margin:12px 0 0">\n          Takes effect immediately, no restart. Invite code:\n          <span class="mono" id="invite">&ndash;</span></p>\n      </div>\n\n<div class="card">\n        <h2>Client builds <span class="hint">who gets in, by build</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          Only games on the server\'s build get in: another build is told,\n          updates itself and joins again. Off lets other builds in, and\n          <span class="mono">min_build</span> /\n          <span class="mono">old_builds</span> in\n          <span class="mono">server.toml</span> decide who is warned or refused.\n          Takes effect on restart.</p>\n        <div class="row"><span class="k" style="flex:0 0 170px">Only this build</span>\n          <label class="autoopt"><input type="checkbox" id="bsSame"\n                 onchange="markSetDirty(\'build\')">\n            <span class="muted">refuse games on any other build</span></label></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Installed</span>\n          <span class="v" id="bsBuild">&ndash;</span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveSet(\'build\', this)">Save</button>\n          <span class="muted" id="bsNote"></span>\n        </div>\n      </div>\n\n      <div class="card">\n        <h2>Network <span class="hint">takes effect on restart</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          How much the server sends to its players.</p>\n        <div class="row"><span class="k" style="flex:0 0 170px">Idle heartbeat</span>\n          <label class="autoopt"><input type="checkbox" id="flIdle"\n                 onchange="markSetDirty(\'net\')">\n            <span class="muted">send less while a player stands still &mdash;\n            about a fifth less upload</span></label></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Compact voice</span>\n          <label class="autoopt"><input type="checkbox" id="flVoice"\n                 onchange="markSetDirty(\'net\')">\n            <span class="muted">send the Opus half of each voice frame only\n            &mdash; about a quarter of the voice bytes</span></label></div>\n        <div class="row" data-field="stream_player_kib"><span class="k" style="flex:0 0 170px">Stream per player</span>\n          <span class="flex" style="gap:10px">\n            <input id="b194SP" style="width:96px" maxlength="7" inputmode="numeric"\n                   oninput="markSetDirty(\'net\')">\n            <span class="muted">KiB of streamed files one player may hold</span></span></div>\n        <div class="row" data-field="stream_server_kib"><span class="k" style="flex:0 0 170px">Stream, server</span>\n          <span class="flex" style="gap:10px">\n            <input id="b194SS" style="width:96px" maxlength="7" inputmode="numeric"\n                   oninput="markSetDirty(\'net\')">\n            <span class="muted">KiB in total</span></span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveSet(\'net\', this)">Save</button>\n          <span class="muted" id="flNote"></span>\n        </div>\n      </div>\n      <div class="card" data-field="anticheat">\n        <h2>Anticheat <span class="hint">the server&rsquo;s own check, takes effect on restart</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          FasterMP checks players on the server itself. A hit is logged, or\n          the player is removed. Admins are never kicked, and a hit the server\n          cancels (passive mode, safe zones) does not count.</p>\n        <div class="row" data-field="anticheat"><span class="k" style="flex:0 0 170px">Mode</span>\n          <span class="flex" style="gap:10px">\n            <select id="b195Anticheat" onchange="markSetDirty(\'anti\')">\n              <option value="off">off &mdash; no check</option>\n              <option value="log">log &mdash; record only, never kick</option>\n              <option value="kick">kick &mdash; remove non-admins it catches</option>\n            </select></span></div>\n        <p class="muted" style="margin:12px 0 0">\n          <span class="mono">kick</span> drops non-admin players from the\n          server. Off by default; the log lines carry player numbers only.</p>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveSet(\'anti\', this)">Save</button>\n          <span class="muted" id="antiNote"></span>\n        </div>\n      </div>\n\n      <div class="card" id="verCard">\n        <h2>Server version <span class="hint">which build the server runs</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          <b>Release</b> follows the newest published FasterMP release &mdash;\n          quiet between releases. <b>Release + fixes</b> also takes the fixes\n          made since, without changing the build. <b>Development</b> follows\n          every change on main. Or hold one release by name. Changing it\n          rebuilds the server (2&ndash;3 minutes, players are dropped) and\n          players need the game mod for the build it runs.</p>\n        <div class="row"><span class="k" style="flex:0 0 170px">Installed</span>\n          <span class="v" id="verInstalled">&ndash;</span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Tracking</span>\n          <span class="v" id="verTracking">&ndash;</span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Run</span>\n          <select id="verSelect" class="grow"></select></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" id="verBtn" onclick="applyVersion(this)">Apply</button>\n          <button onclick="loadVersions(true)">Reload list</button>\n          <span class="muted" id="verNote"></span>\n        </div>\n        <pre class="reply" id="verLog" style="display:none;margin-top:12px"></pre>\n      </div>\n\n<div class="card" id="updCard">\n        <h2>FasterMP server updates <span class="hint">the game server, not this panel</span></h2>\n        <div class="row"><span class="k">Installed</span><span class="v" id="updInstalled">&ndash;</span></div>\n        <div class="row"><span class="k">Upstream</span><span class="v" id="updLatest">&ndash;</span></div>\n        <div class="row"><span class="k">Status</span><span class="v" id="updState">checking&hellip;</span></div>\n        <div id="updRouteBox" style="display:none;margin:12px 0 0">\n          <div class="row"><span class="k">Upgrade route</span>\n            <span class="v" id="updRouteTitle">&ndash;</span></div>\n          <ul id="updRouteSteps" class="muted" style="margin:6px 0 0 18px;padding:0"></ul>\n          <div id="updRouteNote" class="muted" style="margin:8px 0 0;white-space:pre-line"></div>\n          <div class="flex" style="margin-top:10px">\n            <button id="updPrepareBtn" onclick="updPrepare(this)" style="display:none">Prepare upgrade</button>\n            <label class="autoopt" id="updAckRow" style="display:none">\n              <input type="checkbox" id="updAck" onchange="updAckChanged()">\n              <span class="muted">I have read this and want to upgrade</span></label>\n          </div>\n        </div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button onclick="checkUpdate(true)">Check for updates</button>\n          <button class="primary" id="updBtn" onclick="startUpdate()" disabled>Update</button>\n        </div>\n        <p class="muted" style="margin:12px 0 0">\n          Runs <span class="mono">update.sh</span>. A new build means players\n          need the matching game mod.</p>\n        <pre class="reply" id="updLog" style="display:none;margin-top:12px"></pre>\n        <div id="updAfter" style="display:none;margin:12px 0 0">\n          <div class="row"><span class="k">Upgrade finished</span>\n            <span class="v" id="updAfterTitle"></span></div>\n          <ul id="updAfterList" class="muted" style="margin:6px 0 0 18px;padding:0"></ul>\n          <div class="flex" style="margin-top:10px">\n            <button id="updFixBtn" onclick="updFix(this)">Disable the dropped resources</button>\n            <button onclick="updDone(this)">Done</button>\n          </div>\n        </div>\n      </div>\n\n<!-- DASHUPD:START --><div class="card" id="dashUpdCard">\n        <h2>Dashboard updates <span class="hint">this panel only, not the game server</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          The panel is a git checkout of the dashboard repository. Updating pulls\n          the newest commit and restarts the panel only &mdash; about two\n          seconds. The game server keeps running and no player is dropped.</p>\n        <div class="row"><span class="k">Installed</span><span class="v" id="dashInstalled">&ndash;</span></div>\n        <div class="row"><span class="k">Upstream</span><span class="v" id="dashLatest">&ndash;</span></div>\n        <div class="row"><span class="k">Status</span><span class="v" id="dashState">checking&hellip;</span></div>\n        <div class="row"><span class="k">Last update</span><span class="v" id="dashLast">&ndash;</span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button onclick="loadDashUpdate(true)">Check for updates</button>\n          <button class="primary" id="dashUpdBtn" onclick="dashStartUpdate()" disabled>Update dashboard</button>\n        </div>\n        <pre class="reply" id="dashUpdLog" style="display:none;margin-top:12px"></pre>\n      </div><!-- DASHUPD:END -->\n\n<div class="card">\n        <h2>Automatic server updates <span class="hint">the FasterMP game server, on a schedule</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          Updates the <b>FasterMP game server</b> when there is something new,\n          with the same <span class="mono">update.sh</span> as the card above.<!-- DASHUPD:START -->\n          It never updates this dashboard &mdash; the panel updates itself from\n          <b>Dashboard updates</b> above.<!-- DASHUPD:END -->\n          Pick a time of day or an interval. Times are the server\'s clock.</p>\n        <div class="row"><span class="k" style="flex:0 0 170px">Automatic updates</span>\n          <label class="autoopt"><input type="checkbox" id="autoEnabled"\n                 onchange="markAutoDirty()">\n            <span class="muted">enabled</span></label></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Run</span>\n          <span class="flex" style="gap:14px">\n            <label class="autoopt"><input type="radio" name="autoMode"\n                   id="autoModeSched" value="schedule"\n                   onchange="autoModeChanged()">\n              <span class="muted">at a time of day</span></label>\n            <label class="autoopt"><input type="radio" name="autoMode"\n                   id="autoModeEvery" value="interval"\n                   onchange="autoModeChanged()">\n              <span class="muted">every so many hours</span></label>\n          </span></div>\n        <div class="row" id="autoRowTime"><span class="k" style="flex:0 0 170px">Time of day</span>\n          <input id="autoTime" type="time" step="300" onchange="markAutoDirty()"></div>\n        <div class="row" id="autoRowDays"><span class="k" style="flex:0 0 170px">Days</span>\n          <span class="flex" id="autoDays" style="gap:14px"></span></div>\n        <div class="row" id="autoRowEvery"><span class="k" style="flex:0 0 170px">Every</span>\n          <span class="flex" style="gap:10px">\n            <input id="autoEvery" type="number" min="1" max="168" step="1"\n                   style="width:96px" inputmode="numeric" oninput="markAutoDirty()">\n            <span class="muted">hours (1&ndash;168)</span></span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Only when empty</span>\n          <label class="autoopt"><input type="checkbox" id="autoEmpty"\n                 onchange="markAutoDirty()">\n            <span class="muted">skip while players are connected</span></label></div>\n        <div class="row"><span class="k">Next server update</span>\n          <span class="v" id="autoNext">&ndash;</span></div>\n        <div class="row"><span class="k">Last server update attempt</span>\n          <span class="v" id="autoLast">&ndash;</span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveAuto(this)">Save</button>\n          <span class="muted" id="autoNote"></span>\n        </div>\n      </div>\n\n<div class="card">\n        <h2>Daily restarts <span class="hint">on a schedule</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          Restart the server at these times, announced in game beforehand.\n          Server clock, up to 12 a day, comma separated.</p>\n        <div class="row"><span class="k" style="flex:0 0 170px">Daily restarts</span>\n          <label class="autoopt"><input type="checkbox" id="rsEnabled"\n                 onchange="markRsDirty()">\n            <span class="muted">enabled</span></label></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Times</span>\n          <input id="rsTimes" class="grow" placeholder="04:00, 16:00"\n                 oninput="markRsDirty()"></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Warn in game</span>\n          <label class="autoopt"><input type="checkbox" id="rsWarn"\n                 onchange="markRsDirty()">\n            <span class="muted">announce 30, 15, 10, 5, 2 and 1 minute before</span></label></div>\n        <div class="row"><span class="k">Next restart</span>\n          <span class="v" id="rsNext">&ndash;</span></div>\n        <div class="row"><span class="k">Last</span>\n          <span class="v" id="rsLast">&ndash;</span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveRestarts(this)">Save</button>\n          <button onclick="act(this,\'restart_cancel\')">Cancel a countdown</button>\n        </div>\n      </div>\n\n      <!-- BACKUP:START --><div class="card">\n        <h2>Backups <span class="hint" id="bkHint"></span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          Snapshots of the server\'s whole data folder. A restore needs the\n          server stopped and takes a safety snapshot first.</p>\n        <div class="row"><span class="k" style="flex:0 0 170px">Daily backup</span>\n          <label class="autoopt"><input type="checkbox" id="bkEnabled"\n                 onchange="markBkDirty()">\n            <span class="muted">enabled</span></label></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Time (UTC)</span>\n          <input id="bkTime" type="time" step="300" onchange="markBkDirty()"></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Off-site copy</span>\n          <span class="v" id="bkRemote">&ndash;</span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Last off-site</span>\n          <span class="v" id="bkRemoteLast">&ndash;</span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Keep automatic</span>\n          <select id="bkKeep" onchange="markBkDirty()">\n            <option value="0">all</option>\n            <option value="7">7</option>\n            <option value="14">14</option>\n            <option value="30">30</option>\n          </select></div>\n        <div class="flex" style="margin-bottom:14px">\n          <button class="primary" onclick="saveBk(this)">Save</button>\n          <button onclick="bkCreate(this)">Create snapshot now</button>\n          <span class="muted" id="bkNote"></span>\n        </div>\n        <div id="bkList" class="modlist"><div class="empty">Loading&hellip;</div></div>\n      </div><!-- BACKUP:END -->\n\n      <!-- DBCARD:START -->\n      <div class="card" id="dbCard">\n        <h2>Databases <span class="hint" id="dbHint"></span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          The SQLite file each resource keeps in\n          <span class="mono">data/db/</span>, and the server\'s own daily\n          snapshots. Backup, export and restore are done by the server &mdash;\n          its answer shows in the <b>Console</b> tab.</p>\n        <div id="dbWarn" class="muted" style="display:none;margin:0 0 12px;\n             color:var(--warn)">&nbsp;</div>\n        <div id="dbList" class="modlist"><div class="empty">Loading&hellip;</div></div>\n      </div>\n      <!-- DBCARD:END -->\n    </section>\n\n    <!-- ================= world ================= -->\n    <section class="pane" data-pane="world">\n      <div class="card">\n        <h2>Traffic and pedestrians <span class="hint">applies live, no restart</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          Free roam only. <b>Apply</b> changes it now and saves it for the next\n          restart. <span class="mono">Ambient off</span> overrides both.</p>\n        <div class="row"><span class="k" style="flex:0 0 130px">Traffic</span>\n          <input id="trafficR" type="range" min="0" max="100" step="5" class="grow" oninput="markWDirty(\'traffic\')">\n          <span class="v" id="trafficV" style="min-width:52px">-</span></div>\n        <div class="row"><span class="k" style="flex:0 0 130px">Pedestrians</span>\n          <input id="peopleR" type="range" min="0" max="100" step="5" class="grow" oninput="markWDirty(\'people\')">\n          <span class="v" id="peopleV" style="min-width:52px">-</span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="applyWorld(this)">Apply</button>\n          <span class="muted" id="worldNote">the server reports: -</span>\n        </div>\n      </div>\n\n      <div class="card">\n        <h2>Time and weather</h2>\n        <div class="flex" style="margin-bottom:12px">\n          <input id="time" placeholder="HH:MM" style="width:104px">\n          <button onclick="act(this,\'time\', document.getElementById(\'time\').value)">Set time</button>\n          <span class="muted">in-game clock, e.g. <span class="mono">14:30</span></span>\n        </div>\n        <div class="flex" style="margin-bottom:12px">\n          <input id="weather" class="grow" placeholder="sunny / clear / rain / cycle / none">\n          <button onclick="act(this,\'weather\', document.getElementById(\'weather\').value)">Set weather</button>\n        </div>\n        <div class="flex">\n          <button onclick="act(this,\'ambient\',\'on\')">Ambient on</button>\n          <button onclick="act(this,\'ambient\',\'off\')">Ambient off</button>\n          <span class="muted">game traffic and pedestrians</span>\n        </div>\n      </div>\n\n      <div class="card">\n        <h2>Free roam <span class="hint">takes effect on restart</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          How free roam plays.</p>\n        <div class="row"><span class="k" style="flex:0 0 170px">Wanted levels</span>\n          <label class="autoopt"><input type="checkbox" id="flWanted"\n                 onchange="markSetDirty(\'free\')">\n            <span class="muted">stars and the police they bring (off: neither)</span></label></div>\n        <div class="row" data-field="max_wanted"><span class="k" style="flex:0 0 170px">Most wanted</span>\n          <span class="flex" style="gap:10px">\n            <input id="b195MaxWanted" style="width:96px" maxlength="1" inputmode="numeric"\n                   oninput="markSetDirty(\'free\')">\n            <span class="muted">0&ndash;6: the highest wanted level allowed while\n            wanted levels are on</span></span></div>\n        <div class="row" data-field="cops"><span class="k" style="flex:0 0 170px">Cops</span>\n          <label class="autoopt"><input type="checkbox" id="b195Cops"\n                 onchange="markSetDirty(\'free\')">\n            <span class="muted">the game&rsquo;s own street police (off: none &mdash;\n            for servers whose police are players)</span></label></div>\n        <div class="row" data-field="empty_world"><span class="k" style="flex:0 0 170px">Empty world</span>\n          <label class="autoopt"><input type="checkbox" id="b194Empty"\n                 onchange="markSetDirty(\'free\')">\n            <span class="muted">no map icons, story tabs or money &mdash; just the\n            map and the players</span></label></div>\n        <div class="row" data-field="hide_cash,hide_map_icons,hide_map_tabs,hide_story_feeds,block_weapon_wheel,block_phone,block_shops,unlimited_stamina,disable_focus,unlock_doors"><span class="k" style="flex:0 0 170px">Empty world parts</span>\n          <span class="muted">what the empty world leaves out, each on its own\n          (only used while Empty world is on)</span></div>\n        <div class="row" data-field="hide_cash,hide_map_icons,hide_map_tabs,hide_story_feeds,block_weapon_wheel,block_phone,block_shops,unlimited_stamina,disable_focus,unlock_doors"><span class="k" style="flex:0 0 170px">&nbsp;</span><label class="autoopt"><input type="checkbox" id="b195PartCash" onchange="markSetDirty(\'free\')"><span class="muted">cash and bank</span></label><label class="autoopt"><input type="checkbox" id="b195PartIcons" onchange="markSetDirty(\'free\')"><span class="muted">map icons</span></label><label class="autoopt"><input type="checkbox" id="b195PartTabs" onchange="markSetDirty(\'free\')"><span class="muted">map tabs</span></label></div>\n        <div class="row" data-field="hide_cash,hide_map_icons,hide_map_tabs,hide_story_feeds,block_weapon_wheel,block_phone,block_shops,unlimited_stamina,disable_focus,unlock_doors"><span class="k" style="flex:0 0 170px">&nbsp;</span><label class="autoopt"><input type="checkbox" id="b195PartFeeds" onchange="markSetDirty(\'free\')"><span class="muted">story feeds</span></label><label class="autoopt"><input type="checkbox" id="b195PartWheel" onchange="markSetDirty(\'free\')"><span class="muted">weapon wheel</span></label><label class="autoopt"><input type="checkbox" id="b195PartPhone" onchange="markSetDirty(\'free\')"><span class="muted">phone</span></label></div>\n        <div class="row" data-field="hide_cash,hide_map_icons,hide_map_tabs,hide_story_feeds,block_weapon_wheel,block_phone,block_shops,unlimited_stamina,disable_focus,unlock_doors"><span class="k" style="flex:0 0 170px">&nbsp;</span><label class="autoopt"><input type="checkbox" id="b195PartShops" onchange="markSetDirty(\'free\')"><span class="muted">shops</span></label><label class="autoopt"><input type="checkbox" id="b195PartStamina" onchange="markSetDirty(\'free\')"><span class="muted">unlimited stamina</span></label><label class="autoopt"><input type="checkbox" id="b195PartFocus" onchange="markSetDirty(\'free\')"><span class="muted">no focus</span></label></div>\n        <div class="row" data-field="hide_cash,hide_map_icons,hide_map_tabs,hide_story_feeds,block_weapon_wheel,block_phone,block_shops,unlimited_stamina,disable_focus,unlock_doors"><span class="k" style="flex:0 0 170px">&nbsp;</span><label class="autoopt"><input type="checkbox" id="b195PartDoors" onchange="markSetDirty(\'free\')"><span class="muted">doors unlocked</span></label></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveSet(\'free\', this)">Save</button>\n          <span class="muted" id="freeNote"></span>\n        </div>\n      </div>\n      <div class="card" data-field="nameplates">\n        <h2>Nameplates <span class="hint">takes effect on restart</span></h2>\n        <p class="muted" style="margin:0 0 14px">\n          Names, health and armour over other players&rsquo; heads, in every game\n          that knows the setting. Off, admins&rsquo; names go too; a player&rsquo;s\n          own setting can still hide them.</p>\n        <div class="row" data-field="nameplates"><span class="k" style="flex:0 0 170px">Show nameplates</span>\n          <label class="autoopt"><input type="checkbox" id="b195Nameplates"\n                 onchange="markSetDirty(\'names\')">\n            <span class="muted">draw them over other players</span></label></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveSet(\'names\', this)">Save</button>\n          <span class="muted" id="namesNote"></span>\n        </div>\n      </div>\n\n    </section>\n\n    <!-- ================= mods / resources ================= -->\n    <section class="pane" data-pane="resources">\n      <!-- OPTSTART --><div class="card" id="optCard">\n        <h2>Optional resources <span class="hint">extra game modes</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          Shipped with FasterMP, off until you turn one on.</p>\n__OPTIONAL_ROWS__        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveOptional(this)">Save</button>\n          <span class="muted" id="optNote"></span>\n        </div>\n      </div><!-- OPTEND -->\n\n      <div class="card">\n        <h2>Server resources <span class="hint" id="resHint">&ndash;</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          Everything in the server\'s resources folder. The switch turns a\n          resource on or off now and at boot. <b>Refresh</b> asks the server to\n          look at the folder again.</p>\n        <div id="resWarn" class="muted" style="display:none;margin:0 0 12px;\n             color:var(--warn);">&nbsp;</div>\n        <div class="resbox">\n          <input id="resSearch" type="search" placeholder="Search resources&hellip;"\n                 autocomplete="off" spellcheck="false" oninput="resFilter()"\n                 aria-label="Search resources">\n          <span class="muted" id="resCount"></span>\n          <button onclick="resRefresh(this)" title="ask the server to look at its resources folder again">Refresh</button>\n        </div>\n        <div id="resList" class="reslist"><div class="empty">Loading&hellip;</div></div>\n      </div>\n\n    </section>\n\n    <!-- ================= files ================= -->\n    <section class="pane" data-pane="files">\n      <div class="card">\n        <h2>Server files <span class="hint" id="fileHint">&ndash;</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          The server\'s data folder (the container\'s\n          <span class="mono">/data</span>): settings, admins, resources and the\n          stores they keep. Open, edit, upload, delete. A\n          <span class="mono">.key</span> file is listed but never shown or\n          changed. <b>Export</b> zips the whole folder; key files stay out of\n          that archive too.</p>\n        <div class="flex" style="margin-bottom:12px">\n          <button id="fileUp" onclick="fileUp()" disabled>Up</button>\n          <span class="mono grow" id="filePath" style="font-size:12.5px">/</span>\n          <button onclick="fileReload()">Reload</button>\n          <button onclick="fileExport(this)"\n                  title="zip the whole data folder and download it">Export</button>\n          <button onclick="fileFtp(this)"\n                  title="connection details for FTP / SFTP">FTP</button>\n        </div>\n        <div class="flex" style="margin-bottom:12px">\n          <input id="fileNew" class="grow" maxlength="64" autocomplete="off"\n                 spellcheck="false" placeholder="name for a new file or folder">\n          <button onclick="fileCreate(\'file\')">New file</button>\n          <button onclick="fileCreate(\'dir\')">New folder</button>\n        </div>\n        <div class="flex" style="margin-bottom:12px">\n          <input id="fileUpload" type="file" class="grow" multiple\n                 onchange="fileUploadPicked()">\n          <button onclick="fileUploadGo(this)">Upload</button>\n          <span class="muted" id="fileUploadNote"></span>\n        </div>\n        <div id="fileList" class="modlist"><div class="empty">Loading&hellip;</div></div>\n      </div>\n\n      <div class="card" id="ftpCard" style="display:none">\n        <h2>FTP <span class="hint">SFTP access to this server\'s files</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          Connect with any SFTP client (FileZilla, WinSCP, Cyberduck, or\n          <span class="mono">sftp</span>). The account belongs to this instance\n          and only sees its data folder, starting at the path below &mdash; the\n          same files as this tab.</p>\n        <div id="ftpDetails">\n          <div class="row"><span class="k" style="flex:0 0 130px">Protocol</span>\n            <span class="v mono" id="ftpProto">-</span></div>\n          <div class="row"><span class="k" style="flex:0 0 130px">Host</span>\n            <span class="v mono" id="ftpHost">-</span></div>\n          <div class="row"><span class="k" style="flex:0 0 130px">Port</span>\n            <span class="v mono" id="ftpPort">-</span></div>\n          <div class="row"><span class="k" style="flex:0 0 130px">Username</span>\n            <span class="v mono" id="ftpUser">-</span></div>\n          <div class="row"><span class="k" style="flex:0 0 130px">Password</span>\n            <span class="v mono" id="ftpPass">-</span></div>\n          <div class="row"><span class="k" style="flex:0 0 130px">Path</span>\n            <span class="v mono" id="ftpPath">-</span></div>\n        </div>\n        <p class="muted" id="ftpNone" style="display:none">\n          This instance has no file transfer account yet.</p>\n        <div class="flex" style="margin-top:12px">\n          <button class="primary" id="ftpCopyBtn" onclick="ftpCopy(this)">Copy details</button>\n          <button onclick="fileFtpHide()">Hide</button>\n          <span class="muted" id="ftpNote"></span>\n        </div>\n      </div>\n\n      <div class="card" id="fileViewCard" style="display:none">\n        <h2><span id="fileName">&ndash;</span> <span class="hint" id="fileMeta"></span></h2>\n        <pre class="reply" id="fileView" style="max-height:460px"></pre>\n        <textarea id="fileEdit" class="fileedit" rows="16" spellcheck="false"\n                  style="display:none"></textarea>\n        <div class="flex" style="margin-top:12px">\n          <button id="fileEditBtn" onclick="fileStartEdit()">Edit</button>\n          <button class="primary" id="fileSaveBtn" onclick="fileSave(this)"\n                  style="display:none">Save</button>\n          <button id="fileCancelBtn" onclick="fileCancelEdit()"\n                  style="display:none">Cancel</button>\n          <span class="muted" id="fileNote"></span>\n        </div>\n        <p class="muted" style="margin:12px 0 0">\n          Up to 256&nbsp;kB is shown and 1&nbsp;MB can be saved; a binary file is\n          not shown at all.</p>\n      </div>\n    </section>\n\n    <!-- DEVPANE:START -->\n    <!-- ================= developers ================= -->\n    <section class="pane" data-pane="dev">\n      <div class="card">\n        <h2>Resource repository <span class="hint">pull resources straight from git</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          Point this at a git repository and a pull copies its resource folders\n          into the server\'s resources folder &mdash; push to the repository and\n          press <b>Pull</b>, nothing to upload by hand. Every folder in the\n          repository that has a <span class="mono">resource.toml</span> (or an\n          <span class="mono">fxmanifest.lua</span>) is one resource.</p>\n        <div class="row"><span class="k" style="flex:0 0 130px">Repository</span>\n          <input id="devRepo" class="grow" maxlength="300" autocomplete="off"\n                 spellcheck="false"\n                 placeholder="https://github.com/you/fastermp-resources.git"></div>\n        <div class="row"><span class="k" style="flex:0 0 130px">Branch</span>\n          <span class="flex" style="gap:10px">\n            <select id="devBranch" class="grow"></select>\n            <button onclick="devListBranches(this)">List branches</button>\n          </span></div>\n        <div class="row"><span class="k" style="flex:0 0 130px">Folder</span>\n          <input id="devSubdir" class="grow" maxlength="200" autocomplete="off"\n                 spellcheck="false"\n                 placeholder="where they live inside the repo - blank = the repo root"></div>\n        <div class="row"><span class="k" style="flex:0 0 130px">Token</span>\n          <span class="flex" style="gap:10px">\n            <input id="devToken" class="grow" type="password" maxlength="200"\n                   autocomplete="new-password"\n                   placeholder="only for a private repository">\n            <button onclick="devForgetToken(this)">Forget token</button>\n          </span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="devSave(this)">Save</button>\n          <span class="muted" id="devNote"></span>\n        </div>\n      </div>\n\n      <div class="card">\n        <h2>Pull <span class="hint" id="devHint">&ndash;</span></h2>\n        <div class="row"><span class="k">Checked out</span><span class="v" id="devLocal">&ndash;</span></div>\n        <div class="row"><span class="k">Upstream</span><span class="v" id="devRemote">&ndash;</span></div>\n        <div class="row"><span class="k">Status</span><span class="v" id="devState">&ndash;</span></div>\n        <div class="row"><span class="k">Last pull</span><span class="v" id="devLast">&ndash;</span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button onclick="devCheck(this)">Check for updates</button>\n          <button class="primary" id="devPullBtn" onclick="devPull(this)">Pull resources</button>\n        </div>\n        <p class="muted" style="margin:12px 0 0">\n          A pull copies every resource folder over the copy in\n          <span class="mono">resources/</span> and restarts the ones it changed.\n          A resource the repository no longer has is removed from the server.</p>\n      </div>\n\n      <div class="card">\n        <h2>Resources in the repository <span class="hint" id="devResHint"></span></h2>\n        <div id="devResList" class="modlist"><div class="empty">Loading&hellip;</div></div>\n      </div>\n    </section>\n    <!-- DEVPANE:END -->\n    <!-- ================= branding ================= -->\n    <section class="pane" data-pane="branding">\n      <div class="card">\n        <h2>Appearance <span class="hint">the panel\'s own look</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          The accent colour, text size and typeface of the admin panel. It is a\n          setting on the server, so everybody who signs in sees the same.</p>\n        <div class="row"><span class="k" style="flex:0 0 150px">Accent colour</span>\n          <span class="flex" style="gap:12px">\n            <input id="apAccent" type="color" style="width:56px;padding:2px;\n                   height:36px" oninput="apPreview()">\n            <span class="mono" id="apAccentHex">#2fe6d2</span></span></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Text size</span>\n          <select id="apSize" onchange="apPreview()">\n            <option value="13">13 px</option><option value="14">14 px</option>\n            <option value="15">15 px</option><option value="16">16 px</option>\n            <option value="17">17 px</option><option value="18">18 px</option>\n          </select></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Typeface</span>\n          <select id="apFont" onchange="apPreview()">\n            <option value="outfit">Outfit</option>\n            <option value="system">system sans</option>\n            <option value="serif">serif</option>\n            <option value="mono">monospace</option>\n            <option value="rounded">rounded</option>\n          </select></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveAppearance(this)">Save</button>\n          <button onclick="apReset()">Defaults</button>\n          <span class="muted">Preview applies to this page at once; Save stores\n            it.</span>\n        </div>\n      </div>\n\n      <div class="card">\n        <h2>Logo</h2>\n        <div class="flex">\n          <img class="svgprev" id="logoPreview" alt="" style="display:none">\n          <span class="logo badge" id="logoBadge">SM</span>\n          <input type="file" id="logoFile" accept="image/png,image/jpeg,image/webp,image/gif" class="grow">\n          <button class="primary" onclick="saveLogo(this)">Upload logo</button>\n          <button class="danger" onclick="removeLogo(this)">Remove</button>\n        </div>\n        <p class="muted" style="margin:12px 0 0">\n          Shown on the public page and in this panel\'s sidebar. PNG, JPEG, WEBP or\n          GIF, up to 512&nbsp;kB; square looks best.</p>\n      </div>\n\n      <div class="card">\n        <h2>Name and tagline</h2>\n        <div class="row"><span class="k" style="flex:0 0 130px">Community name</span>\n          <input id="brandInput" class="grow" maxlength="80" placeholder="shown next to the logo"></div>\n        <div class="row"><span class="k" style="flex:0 0 130px">Tagline</span>\n          <input id="taglineInput" class="grow" maxlength="200" placeholder="one line under it"></div>\n      </div>\n\n      <div class="card">\n        <h2>Links <span class="hint">Discord, website, community</span></h2>\n        <div id="linksBox"></div>\n        <div class="flex" style="margin-top:10px">\n          <button onclick="addLinkRowClick()">Add link</button>\n          <button class="primary" onclick="saveBranding(this)">Save</button>\n        </div>\n        <p class="muted" style="margin:12px 0 0">\n          Rows with an empty label and URL are ignored. URLs must start with\n          <span class="mono">http://</span> or <span class="mono">https://</span>.</p>\n      </div>\n\n      <!-- DEMO-CARD:START -->\n      <div class="card">\n        <h2>Demo login <span class="hint">printed on the public page</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          For a public demo: the public page then shows this login beside a link\n          to the panel, so visitors can look around. Both boxes filled and it is\n          shown; either empty and it is not. This is only the line of text - the\n          account itself is made on the <b>Users</b> tab, and it should be given\n          the <b>viewer</b> role, which can look at everything and change\n          nothing.</p>\n        <div class="row"><span class="k" style="flex:0 0 130px">Username</span>\n          <input id="demoUserInput" class="grow" maxlength="40" placeholder="demo"\n                 autocomplete="off" oninput="this.dataset.touched=1"></div>\n        <div class="row"><span class="k" style="flex:0 0 130px">Password</span>\n          <input id="demoPassInput" class="grow" maxlength="60"\n                 placeholder="the account\'s password" autocomplete="off"\n                 oninput="this.dataset.touched=1"></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveDemo(this)">Save</button>\n          <span class="muted">Stored with the branding, not a credential check.</span>\n        </div>\n      </div>\n      <!-- DEMO-CARD:END -->\n    </section>\n\n    <!-- ================= admins ================= -->\n    <section class="pane" data-pane="admins">\n      <div class="card">\n        <h2>Server admins <span class="hint">who may run in-game admin commands</span></h2>\n        <div class="flex">\n          <input id="adminname" class="grow" placeholder="player name or #id">\n          <button onclick="act(this,\'admin_add\', document.getElementById(\'adminname\').value)">Add admin</button>\n          <button class="danger" onclick="act(this,\'admin_remove\', document.getElementById(\'adminname\').value)">Remove</button>\n        </div>\n        <p class="muted" style="margin:12px 0 0">\n          This is the game server\'s own admin list (<span class="mono">admins.txt</span>),\n          separate from this panel\'s login.</p>\n      </div>\n\n      <div class="card">\n        <h2>Admin tag <span class="hint">in chat and on nameplates</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          What admins show before their name, as\n          <span class="mono">[Admin] Ann: hi</span>. Each admin can change their\n          own in game with <span class="mono">/tag</span>.</p>\n        <div class="row"><span class="k" style="flex:0 0 150px">Tag</span>\n          <label class="autoopt"><input type="checkbox" id="atEnabled"\n                 onchange="markAtDirty()">\n            <span class="muted">show a tag on admins</span></label></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Word</span>\n          <input id="atText" class="grow" maxlength="16" placeholder="Admin"\n                 oninput="markAtDirty()"></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Colour</span>\n          <span class="flex" style="gap:10px">\n            <input id="atColorPick" type="color" style="width:56px;padding:2px;\n                   height:36px" oninput="atFromPicker()">\n            <input id="atColor" style="width:150px" list="atColorList"\n                   autocomplete="off" oninput="markAtDirty()">\n            <datalist id="atColorList">\n              <option value="red"></option><option value="orange"></option>\n              <option value="yellow"></option><option value="green"></option>\n              <option value="blue"></option><option value="purple"></option>\n              <option value="pink"></option><option value="white"></option>\n              <option value="grey"></option>\n            </datalist></span></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Brackets</span>\n          <label class="autoopt"><input type="checkbox" id="atBrackets"\n                 onchange="markAtDirty()">\n            <span class="muted">[Admin] rather than Admin</span></label></div>\n        <div class="row"><span class="k" style="flex:0 0 150px">Bold</span>\n          <label class="autoopt"><input type="checkbox" id="atBold"\n                 onchange="markAtDirty()">\n            <span class="muted">bold tag</span></label></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveAdm(this)">Save</button>\n          <span class="muted">Saving restarts the server so it picks the tag up.</span>\n        </div>\n      </div>\n\n      <div class="card" data-field="console_cars,console_people,console_moves,console_code,console_tests">\n        <h2>F9 console <span class="hint">the in-game tool panel</span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          Who may use each family of tools from the F9 console in game.</p>\n        <div class="row"><span class="k" style="flex:0 0 170px">Cars</span>\n          <span class="flex" style="gap:10px">\n            <select id="b194CCars" onchange="markSetDirty(\'console\')">\n              <option value="all">every player</option>\n              <option value="admin">admins only</option>\n              <option value="off">nobody</option>\n            </select>\n            <span class="muted mono" style="font-size:12px">car, share, directcars, drop</span></span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">People</span>\n          <span class="flex" style="gap:10px">\n            <select id="b194CPeople" onchange="markSetDirty(\'console\')">\n              <option value="all">every player</option>\n              <option value="admin">admins only</option>\n              <option value="off">nobody</option>\n            </select>\n            <span class="muted mono" style="font-size:12px">spawn, clone, walker, find, del</span></span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Moves</span>\n          <span class="flex" style="gap:10px">\n            <select id="b194CMoves" onchange="markSetDirty(\'console\')">\n              <option value="all">every player</option>\n              <option value="admin">admins only</option>\n              <option value="off">nobody</option>\n            </select>\n            <span class="muted mono" style="font-size:12px">tp, spawnpoint</span></span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Code</span>\n          <span class="flex" style="gap:10px">\n            <select id="b194CCode" onchange="markSetDirty(\'console\')">\n              <option value="all">every player</option>\n              <option value="admin">admins only</option>\n              <option value="off">nobody</option>\n            </select>\n            <span class="muted mono" style="font-size:12px">eval, execute, nui press</span></span></div>\n        <div class="row"><span class="k" style="flex:0 0 170px">Tests</span>\n          <span class="flex" style="gap:10px">\n            <select id="b194CTests" onchange="markSetDirty(\'console\')">\n              <option value="all">every player</option>\n              <option value="admin">admins only</option>\n              <option value="off">nobody</option>\n            </select>\n            <span class="muted mono" style="font-size:12px">loopback, fakelook, marker, notice</span></span></div>\n        <div class="spacer"></div>\n        <div class="flex">\n          <button class="primary" onclick="saveSet(\'console\', this)">Save</button>\n          <span class="muted" id="consoleNote"></span>\n        </div>\n      </div>\n\n    </section>\n    <!-- ================= users ================= -->\n    <section class="pane" data-pane="users">\n      <div class="card">\n        <h2>Panel accounts <span class="hint" id="usersHint"></span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          People who can sign in to this panel. <b>Admin</b> does everything;\n          <b>moderator</b> can kick, ban, unban, announce and invite;\n          <b>viewer</b> can look but not change anything.</p>\n        <div id="usersList" class="modlist"><div class="empty">Loading&hellip;</div></div>\n      </div>\n\n      <div class="card">\n        <h2>Add or change an account</h2>\n        <div class="flex" style="margin-bottom:10px">\n          <input id="userName" style="width:150px" placeholder="username"\n                 autocomplete="off">\n          <input id="userPass" class="grow" type="password"\n                 placeholder="password (10+ characters)" autocomplete="new-password">\n          <select id="userRole">\n            <option value="viewer">viewer</option>\n            <option value="moderator">moderator</option>\n            <option value="admin">admin</option>\n          </select>\n          <button class="primary" onclick="saveUser(this)">Save</button>\n        </div>\n        <p class="muted" style="margin:0">\n          An existing username updates that account (leave the password empty to\n          keep it).</p>\n      </div>\n\n      <div class="card">\n        <h2>API tokens <span class="hint" id="tokHint"></span></h2>\n        <p class="muted" style="margin:0 0 12px">\n          For scripts: send <span class="mono">Authorization: Bearer &lt;token&gt;</span>\n          to any <span class="mono">/api/admin/*</span> path and the request runs\n          as the account the token belongs to. Only a hash of the token is kept\n          on the server, so a token is shown <b>once</b>, when it is made - copy\n          it then. Revoke one here and it stops working at once.</p>\n        <div class="flex" style="margin-bottom:10px">\n          <input id="tokLabel" class="grow" maxlength="60" autocomplete="off"\n                 placeholder="what it is for (a script name)">\n          <select id="tokUser"></select>\n          <button class="primary" id="tokNewBtn" onclick="newToken(this)">Create token</button>\n        </div>\n        <pre class="reply" id="tokNew" style="display:none;margin:0 0 12px"></pre>\n        <div id="tokList" class="modlist"><div class="empty">Loading&hellip;</div></div>\n      </div>\n    </section>\n  </main>\n</div>\n\n<script>\n/* ------------------------------------------------------------ helpers --- */\nfunction esc(s){return String(s === undefined || s === null ? \'\' : s)\n  .replace(/[&<>"]/g,c=>({\'&\':\'&amp;\',\'<\':\'&lt;\',\'>\':\'&gt;\',\'"\':\'&quot;\'}[c]))}\nfunction fmtUp(s){\n  if(s===null||s===undefined) return \'-\';\n  const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);\n  if(d) return d+\'d \'+h+\'h\'; if(h) return h+\'h \'+m+\'m\';\n  return m+\'m \'+(s%60)+\'s\';\n}\nfunction bytes(n){\n  if(n===null||n===undefined) return \'-\';\n  const u=[\'B\',\'KB\',\'MB\',\'GB\',\'TB\']; let i=0, v=Number(n);\n  while(v>=1024 && i<u.length-1){ v/=1024; i++; }\n  return (i===0 ? v : v.toFixed(1))+\' \'+u[i];\n}\nfunction initials(name){\n  const bits = String(name||\'S\').trim().split(/\\s+/).slice(0,2);\n  return bits.map(b=>b[0]||\'\').join(\'\').toUpperCase() || \'S\';\n}\n/* --------------------------------------------------------------- tabs --- */\nfunction sideOpen(){\n  return document.body.classList.contains(\'nav-open\');\n}\nfunction openSide(){\n  document.body.classList.add(\'nav-open\');\n  const b = document.getElementById(\'sideToggle\');\n  if(b) b.setAttribute(\'aria-expanded\', \'true\');\n}\nfunction closeSide(){\n  if(!sideOpen()) return;\n  document.body.classList.remove(\'nav-open\');\n  const b = document.getElementById(\'sideToggle\');\n  if(b) b.setAttribute(\'aria-expanded\', \'false\');\n}\nfunction toggleSide(){\n  if(sideOpen()) closeSide(); else openSide();\n}\nfunction showTab(name){\n  if(name === \'chat\'){ chatNext = 0; loadChat(); }\n  if(name === \'console\'){ conNext = 0; conLines = []; loadConsole(); }\n  if(name === \'players\'){ histLoad(); loadModeration(false); }\n  if(name === \'resources\') loadResources();\n  if(name === \'files\') loadFiles(filePath);\n/*DEVJS:START*/\n  if(name === \'dev\') loadDev();\n/*DEVJS:END*/\n  if(name === \'users\'){ loadUsers(); loadTokens(); }\n  if(name === \'settings\'){ /*BACKUPJS:START*/loadBackups();/*BACKUPJS:END*/ loadVersions(false); }\n  if(name === \'branding\') loadAppearance();\n  const tabs = document.querySelectorAll(\'#tabs button\');\n  for(const b of tabs) b.classList.toggle(\'on\', b.dataset.pane === name);\n  const panes = document.querySelectorAll(\'.pane\');\n  for(const p of panes) p.classList.toggle(\'on\', p.dataset.pane === name);\n  try{ localStorage.setItem(\'sixmTab\', name); }catch(e){}\n  closeSide();\n}\nfunction initTabs(){\n  const tabs = document.querySelectorAll(\'#tabs button\');\n  for(const b of tabs) b.onclick = () => showTab(b.dataset.pane);\n  let want = \'\';\n  try{ want = localStorage.getItem(\'sixmTab\') || \'\'; }catch(e){}\n  if(location.hash) want = location.hash.slice(1);\n  if(want && document.querySelector(\'.pane[data-pane="\'+want+\'"]\')) showTab(want);\n}\n\n/* -------------------------------------------------------------- toast --- */\nfunction toast(ok, title, text){\n  const t = document.getElementById(\'toast\');\n  t.className = \'toast \' + (ok ? \'ok\' : \'bad\');\n  t.style.display = \'block\';\n  document.getElementById(\'toastTitle\').textContent =\n    (ok ? \'OK \\u2014 \' : \'Failed \\u2014 \') + title;\n  document.getElementById(\'toastText\').textContent = text || \'\';\n}\nfunction setErr(ok, error){\n  if(ok) return;\n  toast(false, \'request\', error || \'failed\');\n}\n\n/* ------------------------------------------------------------ actions --- */\n/* A session can end while the panel is open (it expires, or the password was\n   changed in .env). Any 401 from the API means "go and sign in again". */\nconst realFetch = window.fetch.bind(window);\nwindow.fetch = async (url, opts) => {\n  const res = await realFetch(url, opts);\n  if(res.status === 401 && !window.__leaving\n     && String(url).indexOf(\'/api/admin\') === 0){\n    location.href = \'/admin/login\';\n  }\n  return res;\n};\nasync function postAction(action, args){\n  const res = await fetch(\'/api/admin/action\', {\n    method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n    body: JSON.stringify({action, args})\n  });\n  return await res.json();\n}\nasync function act(el, action, ...args){\n  const r = document.getElementById(\'reply\');\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'working...\'; }\n  r.textContent = \'...\';\n  toast(true, action, \'sent to the server console...\');\n  try{\n    const j = await postAction(action, args);\n    r.textContent = (j.ok ? \'\' : \'ERROR: \') + (j.reply || j.error || \'\');\n    setErr(j.ok, j.error);\n    toast(j.ok, action, j.ok ? (j.reply || \'done\') : (j.error || \'failed\'));\n    if(action === \'who\' && j.ok) whoTouched = false;\n  }catch(e){\n    r.textContent = \'request failed: \' + e;\n    toast(false, action, \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n  tick();\n  loadActivity();\n}\n\n/* --------------------------------------------------- server details ---- */\nconst CFG = {name:\'cfgName\', description:\'cfgDesc\', tags:\'cfgTags\',\n             max_players:\'cfgMax\', welcome:\'cfgWelcome\'};\nconst dirty = {};\nlet whoTouched = false;\nfunction markDirty(field){\n  dirty[field] = true;\n  document.getElementById(\'dirtyNote\').style.display = \'inline\';\n}\nfunction clearDirty(){\n  for(const k in dirty) delete dirty[k];\n  document.getElementById(\'dirtyNote\').style.display = \'none\';\n}\nfunction syncFields(cfg){\n  if(!cfg) return;\n  for(const [k, id] of Object.entries(CFG)){\n    if(dirty[k]) continue;\n    const el = document.getElementById(id);\n    if(!el) continue;\n    const v = (cfg[k] === undefined || cfg[k] === null) ? \'\' : String(cfg[k]);\n    if(el.value !== v) el.value = v;\n  }\n}\nfunction reloadFields(){\n  clearDirty();\n  tick();\n  toast(true, \'fields\', \'reloaded from the server, unsaved edits discarded\');\n}\nasync function saveDetails(el){\n  const values = {};\n  for(const k of Object.keys(CFG)){\n    const box = document.getElementById(CFG[k]);\n    values[k] = box ? box.value : \'\';\n  }\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  toast(true, \'saving server details\',\n        \'writing server.toml, then the server restarts (about 35 s)\');\n  try{\n    const j = await postAction(\'save_details\', [values]);\n    if(!j.ok){\n      setErr(false, j.error);\n      toast(false, \'saving server details\', j.error || \'failed\');\n      return;\n    }\n    const seq = j.config_seq;\n    let done = false;\n    for(let i = 0; i < 90 && !done; i++){\n      await new Promise(t => setTimeout(t, 2000));\n      const s = await (await fetch(\'/api/admin/config\',{cache:\'no-store\'})).json();\n      if(s.running) continue;\n      if(s.seq !== seq || !s.finished_at) continue;\n      done = true;\n      setErr(s.ok, s.error);\n      toast(s.ok, \'saving server details\', s.ok ? s.message : (s.error || \'failed\'));\n      document.getElementById(\'reply\').textContent =\n        (s.ok ? \'\' : \'ERROR: \') + (s.message || s.error || \'\');\n      if(s.ok) clearDirty();\n    }\n    if(!done) toast(false, \'saving server details\', \'no answer after 3 minutes - check the server\');\n  }catch(e){\n    toast(false, \'saving server details\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n  tick();\n}\n\n/* ---------------------------------------------------------- admin tags -- */\nconst ADM = {admin_tag_enabled:\'atEnabled\', admin_tag_text:\'atText\',\n             admin_tag_color:\'atColor\', admin_tag_brackets:\'atBrackets\',\n             admin_tag_bold:\'atBold\'};\nconst AT_HEX = {red:\'#e05555\', orange:\'#e08a3c\', yellow:\'#e9d04a\',\n                green:\'#3ecf8e\', blue:\'#3aa3ff\', purple:\'#8b6cff\',\n                pink:\'#ff7ab8\', white:\'#ffffff\', grey:\'#8b97a8\'};\nlet atDirty = false;\nfunction markAtDirty(){ atDirty = true; }\nfunction atFromPicker(){\n  document.getElementById(\'atColor\').value =\n    document.getElementById(\'atColorPick\').value;\n  markAtDirty();\n}\nfunction syncAdm(cfg){\n  if(!cfg || atDirty) return;\n  document.getElementById(\'atEnabled\').checked =\n    String(cfg.admin_tag_enabled) === \'true\';\n  document.getElementById(\'atBrackets\').checked =\n    String(cfg.admin_tag_brackets) === \'true\';\n  document.getElementById(\'atBold\').checked =\n    String(cfg.admin_tag_bold) === \'true\';\n  const t = document.getElementById(\'atText\');\n  if(document.activeElement !== t) t.value = cfg.admin_tag_text || \'Admin\';\n  const c = document.getElementById(\'atColor\');\n  if(document.activeElement !== c) c.value = cfg.admin_tag_color || \'red\';\n  const hex = AT_HEX[String(c.value).trim().toLowerCase()];\n  if(hex) document.getElementById(\'atColorPick\').value = hex;\n}\nasync function saveAdm(el){\n  const values = {};\n  for(const k of Object.keys(ADM)){\n    const box = document.getElementById(ADM[k]);\n    values[k] = !box ? \'\' : (box.type === \'checkbox\'\n      ? (box.checked ? \'true\' : \'false\') : box.value);\n  }\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  toast(true, \'saving admin tag\',\n        \'writing server.toml, then the server restarts (about 35 s)\');\n  try{\n    const j = await postAction(\'save_details\', [values]);\n    if(!j.ok){\n      setErr(false, j.error);\n      toast(false, \'saving admin tag\', j.error || \'failed\');\n    } else {\n      const seq = j.config_seq;\n      let done = false;\n      for(let i = 0; i < 90 && !done; i++){\n        await new Promise(t => setTimeout(t, 2000));\n        const s = await (await fetch(\'/api/admin/config\',{cache:\'no-store\'})).json();\n        if(s.running) continue;\n        if(s.seq !== seq || !s.finished_at) continue;\n        done = true;\n        setErr(s.ok, s.error);\n        toast(s.ok, \'saving admin tag\', s.ok ? s.message : (s.error || \'failed\'));\n        if(s.ok) atDirty = false;\n      }\n      if(!done) toast(false, \'saving admin tag\',\n                      \'no answer after 3 minutes - check the server\');\n    }\n  }catch(e){\n    toast(false, \'saving admin tag\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n  tick();\n}\n\n/* ------------------------------------------- settings saved in one go --- */\n/* A set is a group of server.toml fields with one Save: the panel writes what\n   changed and restarts the server once. Each field names the element that\n   holds it - a checkbox, a select or a text box. */\nconst SETS = {\n  build:   {same_build: \'bsSame\'},\n  net:     {idle_heartbeat: \'flIdle\', compact_voice: \'flVoice\',\n            stream_player_kib: \'b194SP\', stream_server_kib: \'b194SS\'},\n  free:    {wanted: \'flWanted\', max_wanted: \'b195MaxWanted\', cops: \'b195Cops\',\n            empty_world: \'b194Empty\', hide_cash: \'b195PartCash\',\n            hide_map_icons: \'b195PartIcons\', hide_map_tabs: \'b195PartTabs\',\n            hide_story_feeds: \'b195PartFeeds\', block_weapon_wheel: \'b195PartWheel\',\n            block_phone: \'b195PartPhone\', block_shops: \'b195PartShops\',\n            unlimited_stamina: \'b195PartStamina\', disable_focus: \'b195PartFocus\',\n            unlock_doors: \'b195PartDoors\'},\n  names:   {nameplates: \'b195Nameplates\'},\n  anti:    {anticheat: \'b195Anticheat\'},\n  console: {console_cars: \'b194CCars\', console_people: \'b194CPeople\',\n            console_moves: \'b194CMoves\', console_code: \'b194CCode\',\n            console_tests: \'b194CTests\'}\n};\nconst SETNOTES = {build: \'bsNote\', net: \'flNote\', free: \'freeNote\',\n                  names: \'namesNote\', anti: \'antiNote\', console: \'consoleNote\'};\n/* The settings this build understands, written into the page by the server\n   from the checkout\'s own Config struct. A row whose setting is not in it is\n   hidden and left out of the save - sixm refuses a server.toml key it does\n   not know. null = could not tell, so nothing is hidden. */\nconst KNOWN_FIELDS = __KNOWN_FIELDS__;\nfunction knownField(names){\n  if(KNOWN_FIELDS === null) return true;\n  return String(names || \'\').split(\',\').some(n => KNOWN_FIELDS.indexOf(n) >= 0);\n}\nfunction applyKnownFields(){\n  for(const el of document.querySelectorAll(\'[data-field]\'))\n    el.style.display = knownField(el.dataset.field) ? \'\' : \'none\';\n}\nconst setDirty = {};\nfunction markSetDirty(set){ setDirty[set] = true; }\nfunction setShown(el){\n  // a field this build does not have is hidden: do not send it, the server\n  // would refuse the whole save\n  const holder = el && el.closest ? el.closest(\'[data-field]\') : null;\n  return !holder || holder.style.display !== \'none\';\n}\n/* ------------------------------------------------- optional resources -- */\n/* The list is rendered by the server from the checkout\'s\n   apps/sixm-server/optional/ - one checkbox per resource it has. */\nlet optDirty = false;\nfunction markOptDirty(){ optDirty = true; }\nfunction optionalBoxes(){\n  return [...document.querySelectorAll(\'#optCard [data-opt]\')];\n}\nfunction syncOptional(cfg){\n  if(!cfg || optDirty) return;\n  const on = String(cfg.optional || \'\').split(\',\').map(s => s.trim());\n  for(const b of optionalBoxes()) b.checked = on.indexOf(b.dataset.opt) >= 0;\n}\nasync function saveOptional(el){\n  const names = optionalBoxes().filter(b => b.checked).map(b => b.dataset.opt);\n  const note = document.getElementById(\'optNote\');\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  if(note) note.textContent = \'saving; the server restarts (about 35 s)\';\n  try{\n    const j = await postAction(\'save_details\', [{optional: names.join(\',\')}]);\n    if(!j.ok){\n      toast(false, \'saving\', j.error || \'failed\');\n      if(note) note.textContent = j.error || \'failed\';\n      return;\n    }\n    const seq = j.config_seq;\n    let done = false;\n    for(let i = 0; i < 90 && !done; i++){\n      await new Promise(t => setTimeout(t, 2000));\n      const s = await (await fetch(\'/api/admin/config\', {cache:\'no-store\'})).json();\n      if(s.running) continue;\n      if(s.seq !== seq || !s.finished_at) continue;\n      done = true;\n      toast(s.ok, \'saving\', s.ok ? (s.message || \'saved\') : (s.error || \'failed\'));\n      if(note) note.textContent = s.ok ? (s.message || \'saved\') : (s.error || \'failed\');\n      if(s.ok) optDirty = false;\n    }\n    if(!done) toast(false, \'saving\', \'no answer after 3 minutes - check the server\');\n  }catch(e){\n    toast(false, \'saving\', \'request failed: \' + e);\n  } finally {\n    if(el){ el.disabled = false; el.textContent = label; }\n  }\n  tick();\n}\nfunction syncSets(cfg){\n  if(!cfg) return;\n  for(const set of Object.keys(SETS)){\n    if(setDirty[set]) continue;\n    for(const [field, id] of Object.entries(SETS[set])){\n      const el = document.getElementById(id);\n      if(!el) continue;\n      const v = (cfg[field] === undefined || cfg[field] === null)\n        ? \'\' : String(cfg[field]);\n      if(el.type === \'checkbox\') el.checked = (v === \'true\');\n      else if(document.activeElement !== el && v !== \'\') el.value = v;\n    }\n  }\n}\nasync function saveSet(set, el){\n  const map = SETS[set];\n  if(!map) return;\n  const values = {};\n  for(const [field, id] of Object.entries(map)){\n    const box = document.getElementById(id);\n    if(!box || !setShown(box)) continue;\n    values[field] = (box.type === \'checkbox\')\n      ? (box.checked ? \'true\' : \'false\') : box.value;\n  }\n  const note = document.getElementById(SETNOTES[set]);\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  if(note) note.textContent = \'saving; the server restarts (about 35 s)\';\n  try{\n    const j = await postAction(\'save_details\', [values]);\n    if(!j.ok){\n      toast(false, \'saving\', j.error || \'failed\');\n      if(note) note.textContent = j.error || \'failed\';\n      return;\n    }\n    const seq = j.config_seq;\n    let done = false;\n    for(let i = 0; i < 90 && !done; i++){\n      await new Promise(t => setTimeout(t, 2000));\n      const s = await (await fetch(\'/api/admin/config\', {cache:\'no-store\'})).json();\n      if(s.running) continue;\n      if(s.seq !== seq || !s.finished_at) continue;\n      done = true;\n      toast(s.ok, \'saving\', s.ok ? (s.message || \'saved\') : (s.error || \'failed\'));\n      if(note) note.textContent = s.ok ? (s.message || \'saved\') : (s.error || \'failed\');\n      if(s.ok) delete setDirty[set];\n    }\n    if(!done) toast(false, \'saving\', \'no answer after 3 minutes - check the server\');\n  }catch(e){\n    toast(false, \'saving\', \'request failed: \' + e);\n  } finally {\n    if(el){ el.disabled = false; el.textContent = label; }\n  }\n  tick();\n}\n/* ------------------------------------------------- traffic & people ---- */\nconst WORLD = {traffic:\'trafficR\', people:\'peopleR\'};\nconst wdirty = {};\nfunction showPct(k){\n  const el = document.getElementById(WORLD[k]);\n  const lb = document.getElementById(k + \'V\');\n  if(lb && el) lb.textContent = el.value + \'%\';\n}\nfunction markWDirty(k){ wdirty[k] = true; showPct(k); }\nfunction syncWorld(w){\n  if(!w || w.traffic === undefined) return;\n  for(const k of Object.keys(WORLD)){\n    const el = document.getElementById(WORLD[k]);\n    if(el && !wdirty[k]){\n      const v = String(Math.round((w[k] || 0) * 100));\n      if(el.value !== v) el.value = v;\n    }\n    showPct(k);\n  }\n  const note = document.getElementById(\'worldNote\');\n  if(note) note.textContent = \'the server reports: traffic \' +\n    Math.round(w.traffic * 100) + \'%, pedestrians \' + Math.round(w.people * 100) +\n    \'%, ambient \' + (w.ambient ? \'on\' : \'off\') +\n    (w.empty_world ? \', empty world\' : \'\');\n}\nasync function applyWorld(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'applying...\'; }\n  toast(true, \'traffic & pedestrians\', \'sending to the server console...\');\n  let ok = true, err = \'\', last = \'\';\n  const notes = [];\n  try{\n    for(const k of Object.keys(WORLD)){\n      const box = document.getElementById(WORLD[k]);\n      const j = await postAction(k, [box ? box.value + \'%\' : \'\']);\n      if(!j.ok){ ok = false; err = j.error || \'failed\'; break; }\n      const parts = (j.reply || \'\').split(\'\\n\');\n      last = parts[0] || last;\n      for(const p of parts.slice(1)){\n        if(p && notes.indexOf(p) < 0) notes.push(p);\n      }\n    }\n    if(ok && notes.length) last = last + \'\\n\' + notes.join(\'; \');\n    if(ok) for(const k in wdirty) delete wdirty[k];\n    setErr(ok, err);\n    toast(ok, \'traffic & pedestrians\', ok ? last : err);\n    document.getElementById(\'reply\').textContent = (ok ? \'\' : \'ERROR: \') + (ok ? last : err);\n  }catch(e){\n    ok = false;\n    toast(false, \'traffic & pedestrians\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n  tick();\n}\n\n/* ------------------------------------------------------------ branding -- */\nlet brandState = {brand:\'\', tagline:\'\', links:[], has_logo:false, logo_url:\'\'};\nfunction whoSelect(mode){\n  const sel = document.getElementById(\'whosel\');\n  if(!sel || !mode || whoTouched) return;\n  const want = (mode === \'private\') ? \'friends\' : mode;\n  if(![...sel.options].some(o => o.value === want)){\n    const o = document.createElement(\'option\');\n    o.value = want; o.textContent = want;\n    sel.appendChild(o);\n  }\n  if(sel.value !== want) sel.value = want;\n}\nfunction renderLinksEditor(links){\n  const box = document.getElementById(\'linksBox\');\n  if(!box) return;\n  box.innerHTML = \'\';\n  for(const l of (links && links.length ? links : [{label:\'\', url:\'\'}])){\n    addLinkRow(l.label || \'\', l.url || \'\');\n  }\n}\nfunction addLinkRow(label, url){\n  const box = document.getElementById(\'linksBox\');\n  const row = document.createElement(\'div\');\n  row.className = \'linkrow\';\n  row.innerHTML = \'<input placeholder="Label (Discord)" value="\'+esc(label)+\'">\' +\n                  \'<input placeholder="https://..." value="\'+esc(url)+\'">\' +\n                  \'<button class="ghost">Remove</button>\';\n  row.querySelector(\'button\').onclick = () => row.remove();\n  box.appendChild(row);\n  return row;\n}\nfunction addLinkRowClick(){\n  // a trailing row that is already empty is the one to type in - do not stack\n  // up blank rows every time the button is pressed\n  const rows = document.querySelectorAll(\'#linksBox .linkrow\');\n  if(rows.length){\n    const last = rows[rows.length - 1];\n    const ins = last.querySelectorAll(\'input\');\n    if(ins.length === 2 && !ins[0].value.trim() && !ins[1].value.trim()){\n      ins[0].focus();\n      return;\n    }\n  }\n  addLinkRow(\'\', \'\');\n}\nfunction collectLinks(){\n  const out = [];\n  const rows = document.querySelectorAll(\'#linksBox .linkrow\');\n  for(const row of rows){\n    const inputs = row.querySelectorAll(\'input\');\n    const label = (inputs[0] && inputs[0].value || \'\').trim();\n    const url = (inputs[1] && inputs[1].value || \'\').trim();\n    if(!label && !url) continue;\n    out.push({label, url});\n  }\n  return out;\n}\nfunction applyBranding(b){\n  if(!b) return;\n  brandState = Object.assign(brandState, b);\n  const badge = document.getElementById(\'logoBadge\');\n  const img = document.getElementById(\'logoPreview\');\n  const sideBox = document.getElementById(\'sideLogoBox\');\n  if(b.logo_url){\n    if(img){ img.src = b.logo_url; img.style.display = \'block\'; }\n    if(badge) badge.style.display = \'none\';\n    if(sideBox) sideBox.innerHTML =\n      \'<img class="logo" src="\' + esc(b.logo_url) + \'" alt="">\';\n  } else {\n    if(img) img.style.display = \'none\';\n    if(badge) badge.style.display = \'flex\';\n    if(sideBox) sideBox.innerHTML =\n      \'<span class="logo badge">\' + esc(initials(b.brand || \'FasterMP\')) + \'</span>\';\n  }\n  const bn = document.getElementById(\'brandInput\');\n  const tl = document.getElementById(\'taglineInput\');\n  if(bn && !bn.dataset.touched) bn.value = b.brand || \'\';\n  if(tl && !tl.dataset.touched) tl.value = b.tagline || \'\';\n/*DEMOJS:START*/  const du = document.getElementById(\'demoUserInput\');\n  const dp = document.getElementById(\'demoPassInput\');\n  if(du && !du.dataset.touched) du.value = b.demo_user || \'\';\n  if(dp && !dp.dataset.touched) dp.value = b.demo_pass || \'\';\n/*DEMOJS:END*/  const sb = document.getElementById(\'sideBrand\');\n  if(sb) sb.textContent = b.brand || \'FasterMP\';\n}\nasync function refreshBranding(force){\n  try{\n    const b = await (await fetch(\'/api/admin/branding\',{cache:\'no-store\'})).json();\n    applyBranding(b);\n    if(force) renderLinksEditor(b.links);\n  }catch(e){}\n}\nasync function saveBranding(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  try{\n    const res = await fetch(\'/api/admin/branding\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({\n        brand: document.getElementById(\'brandInput\').value,\n        tagline: document.getElementById(\'taglineInput\').value,\n        links: collectLinks()\n      })\n    });\n    const j = await res.json();\n    if(j.ok){\n      toast(true, \'branding\', \'saved - the public page picks it up\');\n      applyBranding(j.branding);\n      renderLinksEditor(j.branding.links);\n    } else {\n      toast(false, \'branding\', j.error || \'failed\');\n    }\n  }catch(e){\n    toast(false, \'branding\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n/*DEMOJS:START*/async function saveDemo(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  try{\n    const res = await fetch(\'/api/admin/branding\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({\n        demo_user: document.getElementById(\'demoUserInput\').value,\n        demo_pass: document.getElementById(\'demoPassInput\').value\n      })\n    });\n    const j = await res.json();\n    toast(j.ok, \'demo login\',\n          j.ok ? \'saved - the public page shows it when both boxes are filled\'\n               : (j.error || \'failed\'));\n    if(j.ok) applyBranding(j.branding);\n  }catch(e){\n    toast(false, \'demo login\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}/*DEMOJS:END*/\nfunction readFileDataURL(file, cb){\n  const fr = new FileReader();\n  fr.onload = () => cb(fr.result);\n  fr.onerror = () => cb(null);\n  fr.readAsDataURL(file);\n}\nasync function saveLogo(el){\n  const input = document.getElementById(\'logoFile\');\n  const file = input && input.files && input.files[0];\n  if(!file){ toast(false, \'logo\', \'choose an image file first\'); return; }\n  if(file.size > 512 * 1024){\n    toast(false, \'logo\', \'that file is \' + Math.round(file.size/1024) +\n                  \' kB; the limit is 512 kB\'); return;\n  }\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'uploading...\'; }\n  readFileDataURL(file, async (dataUrl) => {\n    if(!dataUrl){ toast(false, \'logo\', \'could not read that file\'); return; }\n    try{\n      const res = await fetch(\'/api/admin/branding\', {\n        method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n        body: JSON.stringify({logo: dataUrl})\n      });\n      const j = await res.json();\n      if(j.ok){\n        toast(true, \'logo\', \'uploaded\');\n        applyBranding(j.branding);\n        input.value = \'\';\n      } else {\n        toast(false, \'logo\', j.error || \'failed\');\n      }\n    }catch(e){\n      toast(false, \'logo\', \'request failed: \' + e);\n    }\n    if(el){ el.disabled = false; el.textContent = label; }\n  });\n}\nasync function removeLogo(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'removing...\'; }\n  try{\n    const res = await fetch(\'/api/admin/branding\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({logo: \'\'})\n    });\n    const j = await res.json();\n    toast(j.ok, \'logo\', j.ok ? \'removed\' : (j.error || \'failed\'));\n    if(j.ok) applyBranding(j.branding);\n  }catch(e){\n    toast(false, \'logo\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n\n/* ------------------------------------------------------------- metrics -- */\nfunction bar(id, pct){\n  const box = document.getElementById(id);\n  if(!box) return;\n  const fill = box.querySelector(\'i\');\n  if(fill) fill.style.width = Math.max(0, Math.min(100, Number(pct) || 0)) + \'%\';\n  box.classList.toggle(\'warn\', pct >= 75 && pct < 90);\n  box.classList.toggle(\'bad\', pct >= 90);\n}\nfunction renderHost(h){\n  if(!h) return;\n  const cpu = document.getElementById(\'hostCpu\');\n  if(cpu) cpu.textContent = (h.cpu_pct === null || h.cpu_pct === undefined)\n    ? \'-\' : h.cpu_pct.toFixed(1) + \'%\';\n  bar(\'hostCpuBar\', h.cpu_pct || 0);\n  const load = document.getElementById(\'hostLoad\');\n  if(load) load.textContent = \'load \' + (h.load1 === null ? \'-\' : h.load1);\n  const mem = document.getElementById(\'hostMem\');\n  if(mem) mem.textContent = (h.mem_pct === null) ? \'-\' : h.mem_pct.toFixed(0) + \'%\';\n  bar(\'hostMemBar\', h.mem_pct || 0);\n  const memSub = document.getElementById(\'hostMemSub\');\n  if(memSub) memSub.textContent = h.mem_total\n    ? bytes(h.mem_used) + \' of \' + bytes(h.mem_total) : \'-\';\n  const disk = document.getElementById(\'hostDisk\');\n  if(disk) disk.textContent = (h.disk_pct === null) ? \'-\' : h.disk_pct.toFixed(0) + \'%\';\n  bar(\'hostDiskBar\', h.disk_pct || 0);\n  const diskSub = document.getElementById(\'hostDiskSub\');\n  if(diskSub) diskSub.textContent = h.disk_total\n    ? bytes(h.disk_used) + \' of \' + bytes(h.disk_total) : \'-\';\n  const ctc = document.getElementById(\'ctCpu\');\n  if(ctc) ctc.textContent = (h.container_cpu_pct === null ||\n    h.container_cpu_pct === undefined) ? \'-\' : h.container_cpu_pct.toFixed(1) + \'% CPU\';\n  bar(\'ctMemBar\', h.container_mem_pct || 0);\n  const ctm = document.getElementById(\'ctMem\');\n  if(ctm) ctm.textContent = h.container_mem\n    ? h.container_mem + (h.container_mem_pct !== null\n        ? \' (\' + h.container_mem_pct.toFixed(0) + \'%)\' : \'\') : \'-\';\n  const up = document.getElementById(\'hostUp\');\n  if(up) up.textContent = fmtUp(h.host_uptime);\n}\n\n/* ------------------------------------------------------ server version -- */\n/* The pin lives in /home/sixm/version, which update.sh reads: the panel\n   only writes it and starts the same update.sh the Update button runs,\n   so there is one rebuild path. */\nlet verList = [];\nlet verPin = \'\';\nfunction verLabel(v){\n  return \'build \' + (v.build === null || v.build === undefined ? \'?\' : v.build) +\n    \'  \' + v.tag + (v.published ? \'  (\' + v.published + \')\' : \'\');\n}\nfunction renderVersions(j){\n  if(!j) return;\n  verList = j.versions || [];\n  verPin = j.pin || \'\';\n  const ins = j.installed || {};\n  document.getElementById(\'verInstalled\').textContent =\n    \'build \' + (ins.build === null || ins.build === undefined ? \'?\' : ins.build) +\n    (ins.tag ? \'  \' + ins.tag : \'\') + (ins.commit ? \'  \' + ins.commit : \'\');\n  const ch = j.channel || \'development\';\n  const rel = j.release || null;\n  const fx = j.fixes || null;\n  document.getElementById(\'verTracking\').textContent =\n    ch === \'release\'\n      ? (\'release channel\' + (rel ? \'  \\u2014 newest \' + rel.tag +\n           (rel.build === null || rel.build === undefined ? \'\' : \' (build \' + rel.build + \')\') : \'\'))\n      : (ch === \'fixes\'\n         ? (\'release + fixes\' + (rel ? \'  \\u2014 \' + rel.tag : \'\') +\n            (fx && fx.commit ? \', fixes at \' + fx.commit : \'\'))\n         : (ch === \'tag\'\n            ? (\'held on \' + verPin + (j.pin_build === null || j.pin_build === undefined\n                ? \'\' : \'  (build \' + j.pin_build + \')\'))\n            : \'development \\u2014 newest code on main\'));\n  const sel = document.getElementById(\'verSelect\');\n  if(sel){\n    const newest = (j.release && j.release.tag) || (verList[0] && verList[0].tag) || \'\';\n    const sig = verList.length + \':\' + ch + \':\' + verPin + \':\' + newest + \':\' +\n      verList.map(v => v.tag + (v.build === null ? \'?\' : v.build)).join(\',\');\n    if(sel.dataset.sig !== sig){\n      sel.innerHTML =\n        \'<option value="release">Release\' +\n          (newest ? \' \\u2014 \' + esc(newest) : \'\') + \'</option>\' +\n        \'<option value="fixes">Release + fixes \\u2014 newest code on the release\\\'s build</option>\' +\n        \'<option value="development">Development \\u2014 newest code on main</option>\' +\n        verList.map(v => \'<option value="\' + esc(v.tag) + \'">Hold \' +\n                          esc(verLabel(v)) + \'</option>\').join(\'\');\n      sel.dataset.sig = sig;\n    }\n    sel.value = (ch === \'tag\') ? verPin : ch;\n  }\n  const note = document.getElementById(\'verNote\');\n  if(note && j.error) note.textContent = j.error;\n}\nasync function loadVersions(force){\n  try{\n    renderVersions(await (await fetch(\'/api/admin/versions\' +\n                                      (force ? \'?refresh=1\' : \'\'),\n                                      {cache:\'no-store\'})).json());\n  }catch(e){}\n}\nfunction verShowLog(lines){\n  const el = document.getElementById(\'verLog\');\n  el.style.display = \'block\';\n  el.textContent = lines.join(\'\\n\');\n  el.scrollTop = el.scrollHeight;\n}\nasync function verPoll(){\n  try{\n    const r = await fetch(\'/api/admin/update/log?since=0\', {cache:\'no-store\'});\n    const j = await r.json();\n    if(j.lines && j.lines.length){\n      verShowLog(j.lines.slice(-40));\n      document.getElementById(\'verNote\').textContent =\n        j.running ? \'rebuilding...\' : (j.ok ? \'done\' : \'the rebuild failed - see above\');\n    }\n    if(j.running){ setTimeout(verPoll, 1500); return; }\n    loadVersions(true);\n    tick();\n    loadActivity();\n  }catch(e){ setTimeout(verPoll, 2500); }\n}\nasync function applyVersion(el){\n  const sel = document.getElementById(\'verSelect\');\n  const tag = sel ? (sel.value || \'\') : \'\';\n  const what = tag === \'release\' ? \'follow the newest release\'\n    : (tag === \'fixes\' ? \'follow the release plus its fixes\'\n       : (tag === \'development\' ? \'follow the newest code (development)\'\n          : (tag ? (\'hold \' + tag) : \'follow the newest code\')));\n  if(!confirm(\'Rebuild the server to \' + what + \'?\\n\\n\' +\n              \'The image is rebuilt and the container recreated (2-3 min).\\n\' +\n              \'Players are dropped. A build change means they need the\\n\' +\n              \'matching game mod.\')) return;\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'starting...\'; }\n  document.getElementById(\'verNote\').textContent = \'starting...\';\n  try{\n    const r = await fetch(\'/api/admin/versions\', {method:\'POST\',\n                          headers:{\'Content-Type\':\'application/json\'},\n                          body: JSON.stringify({tag: tag})});\n    const j = await r.json();\n    if(!j.ok){\n      toast(false, \'server version\', j.error || \'failed\');\n      document.getElementById(\'verNote\').textContent = j.error || \'failed\';\n      renderVersions(j.versions);\n    } else {\n      toast(true, \'server version\',\n            (tag === \'release\' ? \'release channel\'\n             : (tag === \'fixes\' ? \'release + fixes channel\'\n                : (tag === \'development\' ? \'development channel\'\n                   : (tag ? \'held on \' + tag : \'development channel\')))) +\n            (j.started ? \' - rebuilding\' : \' - \' + (j.error || \'nothing to do\')));\n      document.getElementById(\'verNote\').textContent =\n        j.started ? \'rebuilding...\' : (j.error || \'saved\');\n      renderVersions(j.versions);\n      if(j.started) setTimeout(verPoll, 800);\n    }\n  }catch(e){\n    toast(false, \'server version\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n/* ------------------------------------------------------------- updates -- */\nlet updLogParts = [];\n/* ------------------------------------------------------- upgrade route -- */\n/* What a move to the upstream commit changes: resources the new build no\n   longer ships, a migration script that must run on the stopped server, new\n   server.toml keys. Needs review -> the button says so and only starts once\n   the box is ticked; if a migration is needed it has to be run first. */\nlet updRouteState = null;\nlet updRouteCan = false;\nfunction updAckChanged(){\n  const box = document.getElementById(\'updAck\');\n  updRouteCan = !!(box && box.checked);\n  checkUpdate(false);\n}\nfunction updRouteRender(s){\n  const card = document.getElementById(\'updRouteBox\');\n  if(!card) return;\n  const r = (s && s.route) || null;\n  updRouteState = r;\n  if(!r || !r.needed || s.running){ card.style.display = \'none\'; return; }\n  card.style.display = \'block\';\n  const from = (r.from_build === null || r.from_build === undefined) ? \'?\' : r.from_build;\n  const to = (r.to_build === null || r.to_build === undefined) ? \'?\' : r.to_build;\n  document.getElementById(\'updRouteTitle\').textContent =\n    \'build \' + from + \' \\u2192 \' + to +\n    (r.needs_review ? \'  ·  review needed\' : \'  ·  nothing to prepare\');\n  const ul = document.getElementById(\'updRouteSteps\');\n  ul.innerHTML = (r.steps || []).map(t => \'<li>\' + esc(t) + \'</li>\').join(\'\');\n  document.getElementById(\'updRouteNote\').textContent = r.notes || \'\';\n  const prep = document.getElementById(\'updPrepareBtn\');\n  if(prep){\n    const need = !!(r.scripts && r.scripts.length);\n    prep.style.display = need ? \'\' : \'none\';\n    prep.disabled = !!r.prepared;\n    prep.textContent = r.prepared ? \'Migration done\' : \'Prepare upgrade\';\n  }\n  const ackRow = document.getElementById(\'updAckRow\');\n  if(ackRow) ackRow.style.display = r.needs_review ? \'\' : \'none\';\n  if(!r.needs_review) updRouteCan = true;\n}\nfunction updAfterRender(s){\n  const card = document.getElementById(\'updAfter\');\n  if(!card) return;\n  const a = (s && s.after) || {};\n  const handled = a.handled || [];\n  if(!a.to_build || handled.indexOf(\'done\') >= 0){ card.style.display = \'none\'; return; }\n  const bits = [];\n  if(a.dropped && a.dropped.length && handled.indexOf(\'dropped\') < 0)\n    bits.push(\'Build \' + a.to_build + \' no longer ships: \' + a.dropped.join(\', \') +\n              \'. They are still on disk and were started by the new build - \' +\n              \'turn them off.\');\n  if(a.scripts && a.scripts.length && handled.indexOf(\'staged\') < 0)\n    bits.push(\'Migration \' + a.scripts.map(p => p.split(\'/\').pop()).join(\', \') +\n              \' was not run before the rebuild. Online will not import the old \' +\n              \'XP now (it armed its import slot as empty) - the old stores are \' +\n              \'still in the snapshot.\');\n  if(!bits.length){ card.style.display = \'none\'; return; }\n  card.style.display = \'block\';\n  document.getElementById(\'updAfterTitle\').textContent =\n    \'build \' + a.to_build + \'  ·  \' + (a.auto ? \'automatic\' : \'manual\');\n  document.getElementById(\'updAfterList\').innerHTML =\n    bits.map(t => \'<li>\' + esc(t) + \'</li>\').join(\'\');\n  const fix = document.getElementById(\'updFixBtn\');\n  if(fix) fix.style.display =\n    (a.dropped && a.dropped.length && handled.indexOf(\'dropped\') < 0) ? \'\' : \'none\';\n}\nasync function updPrepare(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'preparing...\'; }\n  const log = document.getElementById(\'updLog\');\n  log.style.display = \'block\';\n  log.textContent = \'stopping the server, running the migration...\';\n  try{\n    const r = await fetch(\'/api/admin/upgrade\', {method:\'POST\',\n      headers:{\'Content-Type\':\'application/json\'}, body: JSON.stringify({op:\'prepare\'})});\n    const j = await r.json();\n    log.textContent = (j.message || j.error || \'\') + \'\\n\' + (j.log || []).join(\'\\n\');\n    toast(j.ok, \'prepare upgrade\', j.message || j.error || \'failed\');\n    if(j.ok) updRouteCan = true;\n    checkUpdate(false);\n  }catch(e){\n    toast(false, \'prepare upgrade\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function updFix(el){\n  const a = (srvUpd && srvUpd.after) || {};\n  const names = a.dropped || [];\n  const label = el ? el.textContent : \'\';\n  if(!names.length) return;\n  if(el){ el.disabled = true; el.textContent = \'disabling...\'; }\n  let ok = 0, bad = \'\';\n  for(const n of names){\n    try{\n      const r = await fetch(\'/api/admin/resources\', {method:\'POST\',\n        headers:{\'Content-Type\':\'application/json\'},\n        body: JSON.stringify({name: n, enabled: false})});\n      const j = await r.json();\n      if(j.ok) ok++; else bad = j.error || \'failed\';\n    }catch(e){ bad = String(e); }\n  }\n  toast(!bad, \'disable dropped resources\',\n        bad || (ok + \' resource\' + (ok === 1 ? \'\' : \'s\') + \' turned off\'));\n  await updHandled(\'dropped\');\n  if(el){ el.disabled = false; el.textContent = label; }\n  loadResources();\n}\nasync function updHandled(what){\n  try{\n    await fetch(\'/api/admin/upgrade\', {method:\'POST\',\n      headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({op:\'handled\', what: what})});\n  }catch(e){}\n  checkUpdate(false);\n}\nfunction updDone(el){ updHandled(\'done\'); }\n\nfunction updRender(s){\n  document.getElementById(\'updInstalled\').textContent =\n    (s.installed_commit || \'-\') + \'  build \' + (s.installed_build === null ? \'?\' : s.installed_build);\n  document.getElementById(\'updLatest\').textContent =\n    (s.latest_commit || \'-\') + \'  build \' + (s.latest_build === null ? \'?\' : s.latest_build);\n  const st = document.getElementById(\'updState\');\n  const btn = document.getElementById(\'updBtn\');\n  btn.disabled = true;\n  if (s.running)          { st.textContent = \'updating...\'; }\n  else if (s.checking)    { st.textContent = \'checking...\'; }\n  else if (s.error)       { st.textContent = s.error; }\n  else if (s.channel === \'tag\') { st.textContent = \'held on build \' +\n      (s.pin_build === null || s.pin_build === undefined ? \'?\' : s.pin_build) +\n      \' (\' + s.pin + \') - not updating\'; }\n  else if (s.available)   {\n    const r = s.route || {};\n    if (r.needs_review) {\n      btn.disabled = !updRouteCan;\n      btn.textContent = updRouteCan ? \'Start upgrade\' : \'Review upgrade\';\n      st.textContent = updRouteCan ? \'Update available  ·  reviewed\'\n                                   : \'Update available  ·  review it first\';\n    } else {\n      btn.disabled = false;\n      btn.textContent = \'Update\';\n      st.textContent = \'Update available\';\n    }\n  }\n  else                    { st.textContent = \'Up to date\'; }\n  updRouteRender(s);\n  updAfterRender(s);\n  showUpdateNotice(s);\n}\n/* The notice in the sidebar: open Server settings and scroll the updates\n   card into view, with a brief outline so it is obvious where it went. */\nfunction flashCard(id){\n  const el = document.getElementById(id);\n  if(!el) return;\n  // the pane was hidden until a moment ago: wait for layout, then scroll\n  requestAnimationFrame(() => {\n    el.scrollIntoView({block: \'start\', behavior: \'smooth\'});\n    el.classList.remove(\'flash\');\n    void el.offsetWidth;                 // restart the animation\n    el.classList.add(\'flash\');\n    setTimeout(() => el.classList.remove(\'flash\'), 1800);\n  });\n}\nfunction openUpdates(){\n  const st = updNoticeState();\n  showTab(\'settings\');\n  flashCard(st.srv || !st.dash ? \'updCard\' : \'dashUpdCard\');\n}\n/* One notice for both kinds of update: it names whichever is waiting, and\n   when both are it says so - the two cards sit next to each other on Server\n   settings, so the one click reaches both. */\nlet srvUpd = null, dashUpd = null;\nfunction updNoticeState(){\n  return {\n    srv: !!(srvUpd && srvUpd.available && !srvUpd.running\n            && srvUpd.channel !== \'tag\'),\n    dash: !!(dashUpd && dashUpd.available && !dashUpd.running && !dashUpd.dirty),\n  };\n}\nfunction renderNotices(){\n  const n = document.getElementById(\'updNotice\');\n  if(!n) return;\n  const st = updNoticeState();\n  if(!st.srv && !st.dash){ n.style.display = \'none\'; return; }\n  n.style.display = \'block\';\n  const title = document.getElementById(\'updNoticeTitle\');\n  const sub = document.getElementById(\'updNoticeSub\');\n  const from = srvUpd ? srvUpd.installed_build : null;\n  const to = srvUpd ? srvUpd.latest_build : null;\n  const fc = srvUpd ? srvUpd.installed_commit : \'\';\n  const lc = srvUpd ? srvUpd.latest_commit : \'\';\n  const srvSub = (from !== null && from !== undefined && to !== null &&\n                  to !== undefined && from !== to)\n    ? (\'server build \' + from + \' \\u2192 \' + to)\n    : ((fc && lc && fc !== lc) ? (\'server \' + fc + \' \\u2192 \' + lc) : \'\');\n  const dashSub = \'dashboard \' + ((dashUpd && dashUpd.installed_commit) || \'?\') +\n    \' \\u2192 \' + ((dashUpd && dashUpd.latest_commit) || \'?\');\n  const open = \'click to open Server settings\';\n  if(st.srv && st.dash){\n    title.textContent = \'FasterMP server and dashboard updates are available\';\n    sub.textContent = (srvSub ? srvSub + \' \\u00b7 \' : \'\') + dashSub + \' \\u00b7 \' + open;\n  } else if(st.srv){\n    title.textContent = \'A FasterMP server update is available\';\n    sub.textContent = srvSub ? srvSub + \' \\u00b7 \' + open : open;\n  } else {\n    title.textContent = \'A FasterMP Dashboard update is available\';\n    sub.textContent = dashSub + \' \\u00b7 \' + open;\n  }\n}\nfunction updAckCan(){\n  const r = updRouteState || {};\n  if(!r.needs_review) return true;\n  const box = document.getElementById(\'updAck\');\n  return !!(box && box.checked);\n}\nfunction showUpdateNotice(s){\n  srvUpd = s || null;\n  renderNotices();\n}\nasync function checkUpdate(refresh){\n  try{\n    const r = await fetch(\'/api/admin/update\' + (refresh ? \'?refresh=1\' : \'\'),\n                          {cache:\'no-store\'});\n    const s = await r.json();\n    updRender(s);\n    if (s.checking) setTimeout(() => checkUpdate(false), 1200);\n    if (s.running)  setTimeout(pollUpdLog, 800);\n  }catch(e){ document.getElementById(\'updState\').textContent = \'check failed\'; }\n}\nfunction updShowLog(){\n  const el = document.getElementById(\'updLog\');\n  el.style.display = \'block\';\n  el.textContent = updLogParts.join(\'\\n\');\n  el.scrollTop = el.scrollHeight;\n}\nasync function pollUpdLog(){\n  try{\n    const r = await fetch(\'/api/admin/update/log?since=\' + updLogParts.length,\n                          {cache:\'no-store\'});\n    const j = await r.json();\n    if (j.lines && j.lines.length){ updLogParts = updLogParts.concat(j.lines); updShowLog(); }\n    if (j.running) setTimeout(pollUpdLog, 800);\n    else { checkUpdate(false); }\n  }catch(e){ setTimeout(pollUpdLog, 1500); }\n}\nasync function startUpdate(){\n  const r0 = updRouteState || {};\n  if(r0.needs_review && !updAckCan()) return;\n  if(!confirm(\'Update the FasterMP server now? It rebuilds and restarts; \' +\n              \'players are dropped briefly.\')) return;\n  updLogParts = []; updShowLog();\n  document.getElementById(\'updState\').textContent = \'updating...\';\n  document.getElementById(\'updBtn\').disabled = true;\n  const route = updRouteState || {};\n  const body = {};\n  if(route.needs_review) body.ack = route.id;\n  try{\n    const r = await fetch(\'/api/admin/update\', {method:\'POST\',\n                          headers:{\'Content-Type\':\'application/json\'},\n                          body: JSON.stringify(body)});\n    const j = await r.json();\n    if (!j.ok){\n      updLogParts.push(\'Update could not start: \' + (j.error || \'unknown\'));\n      updShowLog(); checkUpdate(false); return;\n    }\n    setTimeout(pollUpdLog, 600);\n  }catch(e){\n    updLogParts.push(\'Request failed: \' + e); updShowLog();\n  }\n}\n\n/*DASHUPDJS:START*//* ------------------------------------------------------ dashboard update -- */\n/* The panel pulls its own repository and restarts itself. The request that\n   starts it is answered before the restart, then the process is gone for a\n   second or two - hence a poll that ignores the failed fetches. */\nfunction dashWhen(ts){\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return d.getFullYear()+\'-\'+p(d.getMonth()+1)+\'-\'+p(d.getDate())+\' \'+\n         p(d.getHours())+\':\'+p(d.getMinutes());\n}\nfunction dashShowNotice(s){\n  dashUpd = s || null;\n  renderNotices();\n}\nfunction dashRender(s){\n  if(!s) return;\n  document.getElementById(\'dashInstalled\').textContent = s.installed_commit || \'-\';\n  document.getElementById(\'dashLatest\').textContent = s.latest_commit || \'-\';\n  const st = document.getElementById(\'dashState\');\n  const btn = document.getElementById(\'dashUpdBtn\');\n  btn.disabled = true;\n  if (s.running)         { st.textContent = \'updating...\'; }\n  else if (s.checking)   { st.textContent = \'checking...\'; }\n  else if (s.error)      { st.textContent = s.error; }\n  else if (s.dirty)      { st.textContent = \'uncommitted changes in the checkout - not updated\'; }\n  else if (s.available)  { st.textContent = \'Update available\' +\n      (s.behind ? \' (\' + s.behind + \' commit\' + (s.behind === 1 ? \'\' : \'s\') + \')\' : \'\');\n      btn.disabled = false; }\n  else                   { st.textContent = \'Up to date\'; }\n  const last = s.last || {};\n  document.getElementById(\'dashLast\').textContent = last.at\n    ? dashWhen(last.at) + \'  \' + (last.from || \'?\') + \' \\u2192 \' + (last.to || \'?\') +\n      (last.note ? \'  (\' + last.note + \')\' : \'\')\n    : \'-\';\n  dashShowNotice(s);\n}\nasync function loadDashUpdate(force){\n  try{\n    const r = await fetch(\'/api/admin/dashboard\' + (force ? \'?refresh=1\' : \'\'),\n                          {cache:\'no-store\'});\n    dashRender(await r.json());\n  }catch(e){}\n}\nasync function dashStartUpdate(){\n  if(!confirm(\'Update the dashboard to the newest commit?\\n\\n\' +\n              \'The panel pulls its repository and restarts itself (about 2 s).\\n\' +\n              \'The game server and its players are not touched.\')) return;\n  const log = document.getElementById(\'dashUpdLog\');\n  log.style.display = \'block\';\n  log.textContent = \'starting...\';\n  document.getElementById(\'dashUpdBtn\').disabled = true;\n  try{\n    const r = await fetch(\'/api/admin/dashboard\', {method:\'POST\',\n      headers:{\'Content-Type\':\'application/json\'}, body: JSON.stringify({op:\'update\'})});\n    const j = await r.json();\n    if(j.log && j.log.length) log.textContent = j.log.join(\'\\n\');\n    if(!j.ok){\n      toast(false, \'dashboard update\', j.error || \'failed\');\n      dashRender(j.update);\n      return;\n    }\n    dashRender(j.update);\n    if(!j.restarting){\n      toast(true, \'dashboard update\', \'already up to date\');\n      return;\n    }\n    toast(true, \'dashboard update\', \'restarting the panel...\');\n    dashWaitRestart();\n  }catch(e){\n    toast(false, \'dashboard update\', \'request failed: \' + e);\n  }\n}\nasync function dashWaitRestart(){\n  const log = document.getElementById(\'dashUpdLog\');\n  for(let i = 0; i < 30; i++){\n    await new Promise(t => setTimeout(t, 1000));\n    try{\n      const r = await fetch(\'/api/admin/dashboard\', {cache:\'no-store\'});\n      if(!r.ok) continue;\n      const s = await r.json();\n      if(s.running || s.checking) continue;\n      dashRender(s);\n      log.textContent = (log.textContent ? log.textContent + \'\\n\' : \'\') +\n        \'panel back on \' + (s.installed_commit || \'?\');\n      toast(!s.error, \'dashboard update\',\n            s.error || (\'panel restarted on \' + (s.installed_commit || \'?\')));\n      tick();\n      return;\n    }catch(e){ /* the panel is restarting - its port is closed */ }\n  }\n  toast(false, \'dashboard update\', \'the panel did not come back - check dash.log\');\n}\n/*DASHUPDJS:END*//* ----------------------------------------------------------------- chat -- */\nlet chatNext = 0;\nconst CHAT_KIND = {me:\'me\', near:\'near\', server:\'server\'};\nfunction chatLine(msg){\n  const cls = \'chatmsg \' + (CHAT_KIND[msg.kind] || \'say\');\n  const body = msg.kind === \'server\'\n    ? \'<span class="chattext">\' + esc(msg.text) + \'</span>\'\n    : \'<b class="chatauthor">\' + esc(msg.author) + \'</b>\' +\n      (msg.kind === \'me\' ? \' <i>\' + esc(msg.text) + \'</i>\'\n                         : \' <span class="chattext">\' + esc(msg.text) + \'</span>\');\n  const tag = msg.kind === \'near\' ? \' <span class="chattag">near</span>\' : \'\';\n  const badge = msg.tag\n    ? \'<span class="chatadm">\' + esc(msg.tag) + \'</span> \' : \'\';\n  const t = (msg.time || \'\').slice(0, 5);\n  return \'<div class="\' + cls + \'"><span class="chattime">\' + esc(t) + \'</span>\' +\n         \'<span class="chatbody">\' +\n         (msg.kind === \'server\' ? \'<b class="chatauthor">server</b> \' : \'\') +\n         badge + body + tag + \'</span></div>\';\n}\nfunction chatReplace(all){\n  const box = document.getElementById(\'chatList\');\n  if(!box) return;\n  if(!all.length){ box.innerHTML = \'<div class="empty">No chat yet.</div>\'; return; }\n  box.innerHTML = all.map(chatLine).join(\'\');\n  box.scrollTop = box.scrollHeight;\n}\nfunction chatAppend(msgs){\n  const box = document.getElementById(\'chatList\');\n  if(!box) return;\n  const empty = box.querySelector(\'.empty\');\n  if(empty) box.innerHTML = \'\';\n  box.innerHTML += msgs.map(chatLine).join(\'\');\n  box.scrollTop = box.scrollHeight;\n}\nasync function loadChat(){\n  const box = document.getElementById(\'chatList\');\n  if(!box) return;\n  try{\n    const r = await fetch(\'/api/admin/chat?since=\' + chatNext, {cache:\'no-store\'});\n    const j = await r.json();\n    if(j.next === undefined) return;\n    if(chatNext === 0) chatReplace(j.messages || []);\n    else if(j.messages && j.messages.length) chatAppend(j.messages);\n    chatNext = j.next;\n    const hint = document.getElementById(\'chatHint\');\n    if(hint) hint.textContent = j.total ? (j.total + \' messages\') : \'live from the server console\';\n  }catch(e){}\n}\n\n/*BACKUPJS:START*//* ------------------------------------------------------------- backups -- */\nlet bkDirty = false;\nfunction markBkDirty(){ bkDirty = true; }\nfunction bkWhen(ts){\n  if(!ts) return \'-\';\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return d.getFullYear()+\'-\'+p(d.getMonth()+1)+\'-\'+p(d.getDate())+\' \'+\n         p(d.getHours())+\':\'+p(d.getMinutes());\n}\nfunction bkRow(s){\n  return \'<div class="modrow">\' +\n    \'<b class="mono">\' + esc(s.id) + \'</b>\' +\n    \'<span class="modname">\' + esc(s.kind) + \'</span>\' +\n    \'<span class="modmeta">\' + esc(bkWhen(s.at)) + \' &middot; \' +\n      s.files + \' files</span>\' +\n    \'<button class="ghost" onclick="bkVerify(this, \\\'\' + esc(s.id) + \'\\\')">Verify</button>\' +\n    \'<button class="ghost" onclick="bkRestore(this, \\\'\' + esc(s.id) + \'\\\')">Restore</button>\' +\n    \'<button class="ghost" onclick="bkDelete(this, \\\'\' + esc(s.id) + \'\\\')">Delete</button>\' +\n  \'</div>\';\n}\nfunction renderBackups(j){\n  const box = document.getElementById(\'bkList\');\n  if(!box || !j) return;\n  if(!bkDirty){\n    document.getElementById(\'bkEnabled\').checked = !!j.enabled;\n    const t = document.getElementById(\'bkTime\');\n    if(t && document.activeElement !== t) t.value = j.time || \'03:00\';\n    const k = document.getElementById(\'bkKeep\');\n    if(k) k.value = String(j.keep === undefined ? 7 : j.keep);\n  }\n  const snaps = j.snapshots || [];\n  document.getElementById(\'bkHint\').textContent = snaps.length\n    ? (snaps.length + \' snapshot\' + (snaps.length === 1 ? \'\' : \'s\') +\n       (j.last_result ? \' \\u00b7 last: \' + j.last_result : \'\'))\n    : (j.last_result || \'\');\n  document.getElementById(\'bkNote\').textContent = j.dir ? j.dir : \'\';\n  const bkR = document.getElementById(\'bkRemote\');\n  if(bkR) bkR.textContent = (j.remote && j.remote.configured)\n    ? (j.remote.target + \'/\' + j.remote.name) : \'not configured\';\n  const bkRL = document.getElementById(\'bkRemoteLast\');\n  if(bkRL){\n    bkRL.textContent = j.remote_result || \'-\';\n    bkRL.style.color = (j.remote_ok === false) ? \'var(--bad)\' : \'\';\n  }\n  box.innerHTML = snaps.length ? snaps.map(bkRow).join(\'\')\n    : \'<div class="empty">No snapshots yet.</div>\';\n}\nasync function loadBackups(){\n  try{\n    renderBackups(await (await fetch(\'/api/admin/backups\',\n                                     {cache:\'no-store\'})).json());\n  }catch(e){}\n}\nasync function saveBk(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  try{\n    const r = await fetch(\'/api/admin/backups\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({op:\'schedule\',\n        enabled: document.getElementById(\'bkEnabled\').checked,\n        time: document.getElementById(\'bkTime\').value,\n        keep: Number(document.getElementById(\'bkKeep\').value)})});\n    const j = await r.json();\n    bkDirty = false;\n    renderBackups(j.backups);\n    toast(j.ok, \'backup schedule\', j.ok ? \'saved\' : (j.error || \'failed\'));\n  }catch(e){\n    toast(false, \'backup schedule\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function bkCall(el, op, id, label){\n  const was = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  try{\n    const r = await fetch(\'/api/admin/backups\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({op: op, id: id})});\n    const j = await r.json();\n    toast(j.ok, label, j.ok ? (j.message || \'done\') : (j.error || \'failed\'));\n    renderBackups(j.backups);\n    loadActivity();\n  }catch(e){\n    toast(false, label, \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = was; }\n}\nfunction bkCreate(el){ bkCall(el, \'create\', null, \'create snapshot\'); }\nfunction bkVerify(el, id){ bkCall(el, \'verify\', id, \'verify \' + id); }\nfunction bkDelete(el, id){ bkCall(el, \'delete\', id, \'delete \' + id); }\nfunction bkRestore(el, id){\n  if(!confirm(\'Restore snapshot \' + id + \' over the server data?\\n\\n\' +\n              \'The server must be stopped. A safety snapshot of the current \' +\n              \'state is taken first.\')) return;\n  bkCall(el, \'restore\', id, \'restore \' + id);\n}\n\n/*BACKUPJS:END*//*DBJS:START*//* ---------------------------------------------------------- databases -- */\nlet dbData = null;\nfunction dbWhen(ts){\n  if(!ts) return \'-\';\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return d.getFullYear()+\'-\'+p(d.getMonth()+1)+\'-\'+p(d.getDate())+\' \'+\n         p(d.getHours())+\':\'+p(d.getMinutes());\n}\nfunction dbBase(name){ return String(name || \'\').replace(/\\.db$/, \'\'); }\nfunction dbSnapRows(d){\n  const snaps = (dbData && dbData.backups && dbData.backups[d.name]) || [];\n  return snaps.map(s =>\n    \'<div class="modrow" style="border-top:0">\' +\n      \'<b class="mono">\' + esc(s.name) + \'</b>\' +\n      \'<span class="modmeta">\' + esc(dbWhen(s.mtime)) + \' &middot; \' +\n        esc(bytes(s.bytes)) + \'</span>\' +\n      \'<span class="rowacts"><button class="ghost" data-op="restore" data-name="\' +\n        esc(dbBase(d.name)) + \'" data-snap="\' + esc(s.name) +\n        \'" onclick="dbRun(this)">Restore</button></span>\' +\n    \'</div>\').join(\'\');\n}\nfunction dbRow(d){\n  return \'<div class="dbrow">\' +\n    \'<div class="modrow">\' +\n      \'<b class="mono">\' + esc(d.name) + \'</b>\' +\n      \'<span class="modmeta">\' + esc(bytes(d.bytes)) + \' &middot; \' +\n        esc(dbWhen(d.mtime)) + \'</span>\' +\n      \'<span class="rowacts">\' +\n        \'<button class="ghost" data-op="backup" data-name="\' + esc(dbBase(d.name)) +\n          \'" onclick="dbRun(this)">Back up now</button>\' +\n        \'<button class="ghost" data-op="export" data-name="\' + esc(dbBase(d.name)) +\n          \'" onclick="dbRun(this)">Export .sql</button>\' +\n      \'</span>\' +\n    \'</div>\' + dbSnapRows(d) +\n  \'</div>\';\n}\nfunction renderDatabases(j){\n  const box = document.getElementById(\'dbList\');\n  if(!box || !j) return;\n  dbData = j;\n  const hint = document.getElementById(\'dbHint\');\n  const warn = document.getElementById(\'dbWarn\');\n  if(warn){\n    const bad = !!j.postgres || !!j.error;\n    warn.style.display = bad ? \'block\' : \'none\';\n    if(j.postgres) warn.textContent = \'This server keeps its data in PostgreSQL \' +\n      \'([database] url in server.toml) - there is nothing in data/db for the \' +\n      \'panel to show. Back it up and restore it with psql and pg_dump.\';\n    else if(j.error) warn.textContent = j.error;\n  }\n  if(j.postgres){ box.innerHTML = \'\'; if(hint) hint.textContent = \'PostgreSQL\'; return; }\n  const rows = j.databases || [];\n  if(hint) hint.textContent = rows.length\n    ? (rows.length + \' database\' + (rows.length === 1 ? \'\' : \'s\')) : \'\';\n  box.innerHTML = rows.length ? rows.map(dbRow).join(\'\')\n    : \'<div class="empty">No database yet - a resource makes one on its first \' +\n      \'db call.</div>\';\n}\nasync function loadDatabases(){\n  const box = document.getElementById(\'dbList\');\n  if(!box) return;\n  try{\n    const r = await fetch(\'/api/admin/databases\', {cache:\'no-store\'});\n    if(r.status === 403){\n      box.innerHTML = \'<div class="empty">only an admin can see the \' +\n        \'server\\\'s databases</div>\';\n      return;\n    }\n    if(r.status === 404) return;\n    renderDatabases(await r.json());\n  }catch(e){}\n}\nfunction dbRun(el){\n  const op = el.dataset.op || \'\';\n  const name = el.dataset.name || \'\';\n  const snap = el.dataset.snap || \'\';\n  if(!op || !name) return;\n  const cmd = (\'db \' + op + \' \' + name + (snap ? \' \' + snap : \'\')).trim();\n  if(op === \'restore\' && !confirm(\'Restore the database \' + name + \' from \' +\n      snap + \'?\\n\\nFasterMP refuses while a resource is using that file. \' +\n      \'The result is printed in the Console tab.\')) return;\n  const label = el.textContent;\n  el.disabled = true; el.textContent = \'...\';\n  (async () => {\n    try{\n      const r = await fetch(\'/api/admin/console\', {method:\'POST\',\n        headers:{\'Content-Type\':\'application/json\'},\n        body: JSON.stringify({command: cmd})});\n      const j = await r.json();\n      toast(j.ok, cmd, j.ok ? (j.reply || \'sent to the console\')\n                            : (j.error || \'failed\'));\n    }catch(e){ toast(false, cmd, \'request failed: \' + e); }\n    el.disabled = false; el.textContent = label;\n    loadDatabases();\n  })();\n}\n/*DBJS:END*//* -------------------------------------------------------------- users -- */\nfunction userRow(u, you){\n  return \'<div class="modrow"><b class="mono">\' + esc(u.name) + \'</b>\' +\n    \'<span class="modname">\' + esc(u.role) + \'</span>\' +\n    (u.name === you ? \'<span class="histnote">you</span>\' : \'\') +\n    (u.name === you ? \'\' :\n      \'<button class="ghost" onclick="removeUser(this, \\\'\' + esc(u.name) +\n      \'\\\')">Remove</button>\') +\n  \'</div>\';\n}\nasync function loadUsers(){\n  const box = document.getElementById(\'usersList\');\n  if(!box) return;\n  try{\n    const j = await (await fetch(\'/api/admin/users\', {cache:\'no-store\'})).json();\n    if(j.error){ box.innerHTML = \'<div class="empty">\' + esc(j.error) + \'</div>\'; return; }\n    const rows = j.users || [];\n    document.getElementById(\'usersHint\').textContent = rows.length\n      ? (rows.length + \' account\' + (rows.length === 1 ? \'\' : \'s\')) : \'\';\n    box.innerHTML = rows.length ? rows.map(u => userRow(u, j.you)).join(\'\')\n      : \'<div class="empty">No accounts yet - add the first one below; it has \' +\n        \'to be an admin. Until then the .env login still works.</div>\';\n    if(!rows.length) document.getElementById(\'userRole\').value = \'admin\';\n  }catch(e){}\n}\nasync function saveUser(el){\n  const name = (document.getElementById(\'userName\').value || \'\').trim();\n  const pass = document.getElementById(\'userPass\').value || \'\';\n  const role = document.getElementById(\'userRole\').value;\n  const label = el ? el.textContent : \'\';\n  if(!name){ toast(false, \'account\', \'give a username\'); return; }\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  try{\n    const r = await fetch(\'/api/admin/users\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({name: name, password: pass || null, role: role})});\n    const j = await r.json();\n    toast(j.ok, \'account \' + name, j.ok ? \'saved\' : (j.error || \'failed\'));\n    if(j.ok){\n      document.getElementById(\'userName\').value = \'\';\n      document.getElementById(\'userPass\').value = \'\';\n      loadUsers();\n      loadActivity();\n    }\n  }catch(e){\n    toast(false, \'account \' + name, \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function removeUser(el, name){\n  if(!confirm(\'Remove the account "\' + name + \'"?\')) return;\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  try{\n    const r = await fetch(\'/api/admin/users\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({remove: name})});\n    const j = await r.json();\n    toast(j.ok, \'account \' + name, j.ok ? \'removed\' : (j.error || \'failed\'));\n    loadUsers();\n    loadActivity();\n  }catch(e){\n    toast(false, \'account \' + name, \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n\n/* ------------------------------------------------------------ API tokens -- */\nfunction tokWhen(ts){\n  if(!ts) return \'never\';\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return d.getFullYear()+\'-\'+p(d.getMonth()+1)+\'-\'+p(d.getDate())+\' \'+\n         p(d.getHours())+\':\'+p(d.getMinutes());\n}\nfunction tokRow(t){\n  return \'<div class="modrow"><b class="mono">\' + esc(t.label || t.id) + \'</b>\' +\n    \'<span class="modname">\' + esc(t.user || \'the .env login\') + \'</span>\' +\n    \'<span class="histnote">\' + esc(t.role || \'\') + \'</span>\' +\n    \'<span class="modmeta">made \' + esc(tokWhen(t.created)) +\n      \' &middot; last used \' + esc(t.last_used ? tokWhen(t.last_used) : \'never\') +\n      \'</span>\' +\n    \'<button class="ghost" data-id="\' + esc(t.id) +\n      \'" onclick="revokeToken(this)">Revoke</button>\' +\n  \'</div>\';\n}\nasync function loadTokens(){\n  const box = document.getElementById(\'tokList\');\n  if(!box) return;\n  try{\n    const j = await (await fetch(\'/api/admin/tokens\', {cache:\'no-store\'})).json();\n    if(j.error){ box.innerHTML = \'<div class="empty">\' + esc(j.error) + \'</div>\'; return; }\n    const accounts = j.accounts || [];\n    const any = accounts.length > 0 || !!j.env_admin;\n    const sel = document.getElementById(\'tokUser\');\n    if(sel){\n      const sig = accounts.join(\',\') + \':\' + (j.env_admin ? \'1\' : \'0\');\n      if(sel.dataset.sig !== sig){\n        const opts = accounts.map(n => \'<option value="\' + esc(n) + \'">\' + esc(n) + \'</option>\');\n        if(j.env_admin) opts.push(\'<option value="">the .env login</option>\');\n        sel.innerHTML = opts.length ? opts.join(\'\') : \'<option value="">no account to bind to</option>\';\n        sel.dataset.sig = sig;\n      }\n      sel.disabled = !any;\n    }\n    const btn = document.getElementById(\'tokNewBtn\');\n    if(btn) btn.disabled = !any;\n    const rows = j.tokens || [];\n    const hint = document.getElementById(\'tokHint\');\n    if(hint) hint.textContent = rows.length ? (rows.length + \' active\') : \'\';\n    box.innerHTML = rows.length ? rows.map(tokRow).join(\'\')\n      : \'<div class="empty">\' + (any ? \'No tokens yet.\'\n          : \'Create an account first - a token belongs to one.\') + \'</div>\';\n  }catch(e){}\n}\nasync function newToken(el){\n  const label = (document.getElementById(\'tokLabel\').value || \'\').trim();\n  const sel = document.getElementById(\'tokUser\');\n  const user = sel ? sel.value : \'\';\n  if(!label){ toast(false, \'token\', \'give it a label first\'); return; }\n  const was = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'creating...\'; }\n  try{\n    const r = await fetch(\'/api/admin/tokens\', {method:\'POST\',\n      headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({label: label, user: user})});\n    const j = await r.json();\n    if(j.ok){\n      const out = document.getElementById(\'tokNew\');\n      out.style.display = \'block\';\n      out.textContent = j.token;\n      document.getElementById(\'tokLabel\').value = \'\';\n      toast(true, \'token\', \'created - copy it now: it is not shown again\');\n      loadTokens();\n      loadActivity();\n    } else {\n      toast(false, \'token\', j.error || \'failed\');\n    }\n  }catch(e){\n    toast(false, \'token\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = was; }\n}\nasync function revokeToken(el){\n  const id = el && el.dataset ? el.dataset.id : \'\';\n  if(!id) return;\n  if(!confirm(\'Revoke this token? Anything using it stops working at once.\')) return;\n  el.disabled = true;\n  try{\n    const r = await fetch(\'/api/admin/tokens\', {method:\'POST\',\n      headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({revoke: id})});\n    const j = await r.json();\n    toast(j.ok, \'token\', j.ok ? \'revoked\' : (j.error || \'failed\'));\n    loadTokens();\n    loadActivity();\n  }catch(e){\n    toast(false, \'token\', \'request failed: \' + e);\n  }\n  el.disabled = false;\n}\n/* ---------------------------------------------------------- staff tools -- */\n/* A private notice or a warning, sent through the stafftools resource. Both\n   the id and the short key go, so a reconnect that reuses the number cannot\n   deliver the message to somebody else. */\nasync function tellPlayer(el, id, key, name, kind){\n  const label = el ? el.textContent : \'\';\n  const text = prompt(kind === \'warn\'\n    ? \'Warn \' + name + \' (only they see it):\'\n    : \'Message \' + name + \' (only they see it):\');\n  if(text === null) return;\n  const trimmed = text.trim();\n  if(!trimmed){ toast(false, kind, \'type something first\'); return; }\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  try{\n    const j = await postAction(kind, [String(id), key, trimmed]);\n    toast(j.ok, kind + \' \' + name,\n          j.ok ? (j.reply || (\'sent to #\' + id)).slice(0, 200) : (j.error || \'failed\'));\n    loadActivity();\n  }catch(e){\n    toast(false, kind + \' \' + name, \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n\n/* --------------------------------------------------------- appearance -- */\nconst AP_FONTS = {\n  outfit: \'Outfit,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif\',\n  system: \'system-ui,-apple-system,"Segoe UI",Roboto,sans-serif\',\n  serif: \'Georgia,"Times New Roman",serif\',\n  mono: \'ui-monospace,SFMono-Regular,Menlo,Consolas,monospace\',\n  rounded: \'"Nunito","Avenir Next",system-ui,sans-serif\',\n};\nlet apLoaded = false;\nfunction apRead(){\n  return {\n    accent: document.getElementById(\'apAccent\').value,\n    size: Number(document.getElementById(\'apSize\').value),\n    font: document.getElementById(\'apFont\').value,\n  };\n}\nfunction apPreview(){\n  const a = apRead();\n  document.documentElement.style.setProperty(\'--accent\', a.accent);\n  document.documentElement.style.setProperty(\'--accent2\', a.accent);\n  document.body.style.fontSize = a.size + \'px\';\n  document.body.style.fontFamily = AP_FONTS[a.font] || AP_FONTS.system;\n  document.getElementById(\'apAccentHex\').textContent = a.accent;\n}\nfunction renderAppearance(j){\n  if(!j || !j.theme) return;\n  if(!apLoaded){\n    document.getElementById(\'apAccent\').value = j.theme.accent || \'#2fe6d2\';\n    document.getElementById(\'apSize\').value = String(j.theme.size || 15);\n    document.getElementById(\'apFont\').value = j.theme.font || \'outfit\';\n    document.getElementById(\'apAccentHex\').textContent =\n      j.theme.accent || \'#2fe6d2\';\n    apLoaded = true;\n  }\n  apPreview();\n}\nasync function loadAppearance(){\n  try{\n    renderAppearance(await (await fetch(\'/api/admin/appearance\',\n                                        {cache:\'no-store\'})).json());\n  }catch(e){}\n}\nfunction apReset(){\n  document.getElementById(\'apAccent\').value = \'#2fe6d2\';\n  document.getElementById(\'apSize\').value = \'15\';\n  document.getElementById(\'apFont\').value = \'outfit\';\n  apPreview();\n}\nasync function saveAppearance(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  const a = apRead();\n  try{\n    const r = await fetch(\'/api/admin/appearance\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify(a)});\n    const j = await r.json();\n    toast(j.ok, \'appearance\', j.ok ? \'saved\' : (j.error || \'failed\'));\n    if(j.ok){ apLoaded = false; renderAppearance(j.appearance); loadActivity(); }\n  }catch(e){\n    toast(false, \'appearance\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n\n/* ----------------------------------------------------------- watchdog -- */\nfunction renderWatchdog(w){\n  if(!w) return;\n  document.getElementById(\'wdEnabled\').checked = !!w.enabled;\n  const st = document.getElementById(\'wdState\');\n  if(st) st.textContent = w.enabled\n    ? (\'silent \' + (w.silent_for === null ? \'-\' : w.silent_for + \'s\') +\n       \' / \' + w.threshold + \'s \\u00b7 \' + w.attempts_this_hour + \'/\' +\n       w.max_restarts + \' restarts this hour\' +\n       (w.last_result ? \' \\u00b7 \' + w.last_result : \'\'))\n    : \'off\';\n}\nasync function loadWatchdog(){\n  try{\n    renderWatchdog(await (await fetch(\'/api/admin/watchdog\',\n                                      {cache:\'no-store\'})).json());\n  }catch(e){}\n}\nasync function saveWatchdog(el){\n  el.disabled = true;\n  try{\n    const r = await fetch(\'/api/admin/watchdog\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({enabled: el.checked})});\n    const j = await r.json();\n    toast(j.ok, \'watchdog\', j.ok ? (el.checked ? \'on\' : \'off\') : (j.error || \'failed\'));\n    renderWatchdog(j.watchdog);\n  }catch(e){\n    toast(false, \'watchdog\', \'request failed: \' + e);\n  }\n  el.disabled = false;\n}\n\n/* ------------------------------------------------------------ history -- */\nlet histLatest = 0;\nfunction histWhen(ts){\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return d.getFullYear()+\'-\'+p(d.getMonth()+1)+\'-\'+p(d.getDate())+\' \'+\n         p(d.getHours())+\':\'+p(d.getMinutes());\n}\nfunction histRow(p){\n  return \'<details class="histrow" data-key="\' + esc(p.key) + \'">\' +\n    \'<summary>\' +\n      (p.online ? \'<span class="dot"></span>\' : \'<span class="dot off"></span>\') +\n      \'<b class="histname">\' + esc(p.name || \'?\') + \'</b>\' +\n      \'<span class="histkey">\' + esc(p.key) + \'</span>\' +\n      \'<span class="histmeta">\' + fmtUp(p.playtime) + \' &middot; \' +\n        p.visits + \' visit\' + (p.visits === 1 ? \'\' : \'s\') + \' &middot; last \' +\n        esc(histWhen(p.last_seen)) + \'</span>\' +\n      (p.notes ? \'<span class="histnote">note</span>\' : \'\') +\n    \'</summary>\' +\n    \'<div class="histbody">\' +\n      \'<div class="histvisits" id="hv-\' + esc(p.key) + \'">loading visits&hellip;</div>\' +\n      \'<textarea class="histnotes" id="hn-\' + esc(p.key) +\n        \'" rows="2" placeholder="a private note about this player">\' +\n        esc(p.notes || \'\') + \'</textarea>\' +\n      \'<button class="primary" onclick="histSave(this, \\\'\' + esc(p.key) +\n        \'\\\')">Save note</button>\' +\n    \'</div>\' +\n  \'</details>\';\n}\nasync function histLoad(){\n  const box = document.getElementById(\'histList\');\n  if(!box) return;\n  const q = (document.getElementById(\'histSearch\') || {value: \'\'}).value.trim();\n  try{\n    const r = await fetch(\'/api/admin/history?limit=50&q=\' + encodeURIComponent(q),\n                          {cache:\'no-store\'});\n    const j = await r.json();\n    const rows = j.players || [];\n    histLatest = rows.length;\n    const hint = document.getElementById(\'histHint\');\n    if(hint) hint.textContent = rows.length ? (rows.length + \' shown\') : \'\';\n    if(!rows.length){\n      box.innerHTML = \'<div class="empty">\' + (q ? \'No player matches "\' + esc(q) + \'".\'\n                                                    : \'No player seen yet.\') + \'</div>\';\n      return;\n    }\n    box.innerHTML = rows.map(histRow).join(\'\');\n    for(const d of box.querySelectorAll(\'.histrow\')){\n      d.addEventListener(\'toggle\', () => histVisits(d.dataset.key));\n    }\n  }catch(e){}\n}\nasync function histVisits(key){\n  const el = document.getElementById(\'hv-\' + key);\n  if(!el || el.dataset.loaded) return;\n  el.dataset.loaded = \'1\';\n  try{\n    const r = await fetch(\'/api/admin/history/visits?key=\' + encodeURIComponent(key),\n                          {cache:\'no-store\'});\n    const j = await r.json();\n    const v = j.visits || [];\n    el.innerHTML = v.length ? v.map(x =>\n      \'<div class="histvisit">\' + esc(histWhen(x.started)) + \' &middot; \' +\n      fmtUp(x.seconds) + (x.ended ? \'\' : \' <span class="muted">(still on)</span>\') +\n      \'</div>\').join(\'\') : \'<span class="muted">no visits recorded</span>\';\n  }catch(e){\n    el.textContent = \'could not load visits\';\n  }\n}\nasync function histSave(el, key){\n  const box = document.getElementById(\'hn-\' + key);\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  try{\n    const r = await fetch(\'/api/admin/history\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({key: key, notes: box ? box.value : \'\'})});\n    const j = await r.json();\n    toast(j.ok, \'note\', j.ok ? \'saved\' : (j.error || \'failed\'));\n    if(j.ok) histLoad();\n  }catch(e){\n    toast(false, \'note\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n\n/* the round trip FasterMP prints for each player, once a minute */\nfunction pingTag(ms){\n  if(ms === null || ms === undefined) return \'\';\n  const c = ms < 60 ? \'good\' : (ms < 150 ? \'mid\' : \'bad\');\n  return \'<span class="pping \' + c + \'">\' + ms + \' ms</span>\';\n}\n/* ---------------------------------------------------------- moderation -- */\nlet modData = null;\nfunction modAction(el, action, args, label){\n  const was = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  (async () => {\n    try{\n      const j = await postAction(action, args);\n      if(j.ok) toast(true, label || action, j.reply || \'done\');\n      else toast(false, label || action, j.error || \'failed\');\n    }catch(e){\n      toast(false, label || action, \'request failed: \' + e);\n    }\n    if(el){ el.disabled = false; el.textContent = was; }\n    loadModeration(true);\n    loadActivity();\n  })();\n}\nfunction wlInvite(el, n){ modAction(el, \'whitelist\', [\'add r\' + n], \'invite r\' + n); }\nfunction unban(el, n){ modAction(el, \'unban\', [String(n)], \'unban \' + n); }\nfunction renderModeration(d){\n  const list = document.getElementById(\'banList\');\n  if(!list || !d) return;\n  if(!d.ok){\n    list.innerHTML = \'<div class="empty">\' + esc(d.error || \'unavailable\') + \'</div>\';\n    const refBox = document.getElementById(\'refList\');\n    if(refBox) refBox.innerHTML = \'\';\n    return;\n  }\n  // ---- bans\n  const bans = (d.bans && d.bans.items) || [];\n  document.getElementById(\'banCount\').textContent = bans.length\n    ? (bans.length + (d.bans.more_after ? \'+\' : \'\') + \' shown\') : \'\';\n  list.innerHTML = bans.length ? bans.map(b =>\n    \'<div class="modrow"><b>#\' + b.number + \'</b>\' +\n    \'<span class="modname">\' + esc(b.name) + \'</span>\' +\n    \'<span class="modmeta">\' + esc(b.date) + \' &middot; by \' + esc(b.by) + \'</span>\' +\n    \'<span class="modreason">\' + esc(b.reason || \'\') + \'</span>\' +\n    \'<button class="ghost" onclick="unban(this,\' + b.number + \')">Unban</button>\' +\n    \'</div>\').join(\'\')\n    : \'<div class="empty">\' + ((d.bans && d.bans.warning) || \'Nobody is banned.\') + \'</div>\';\n  if(d.bans && d.bans.warning && bans.length){\n    list.innerHTML += \'<div class="empty" style="color:var(--warn)">\' +\n      esc(d.bans.warning) + \'</div>\';\n  }\n\n  // ---- refusals\n  const ref = d.refused || [];\n  document.getElementById(\'refList\').innerHTML = ref.length ? ref.map(r =>\n    \'<div class="modrow"><b>r\' + r.number + \'</b>\' +\n    \'<span class="modname">\' + esc(r.name) + \'</span>\' +\n    \'<span class="modmeta">\' + esc(r.date) + \' \' + esc(r.utc) + \' UTC</span>\' +\n    \'<button class="ghost" onclick="wlInvite(this,\' + r.number + \')">Invite</button>\' +\n    \'</div>\').join(\'\')\n    : \'<div class="empty">No recent refusals.</div>\';\n}\nasync function loadModeration(force){\n  try{\n    const r = await fetch(\'/api/admin/moderation\' + (force ? \'?refresh=1\' : \'\'),\n                          {cache:\'no-store\'});\n    modData = await r.json();\n    renderModeration(modData);\n  }catch(e){}\n}\n\n/* ------------------------------------------------------------- console -- */\nlet conNext = 0;\nlet conPaused = false;\nlet conLines = [];\nconst conHistory = [];\nlet conHistAt = -1;\nfunction conStore(){\n  try{ localStorage.setItem(\'sixmConHistory\', JSON.stringify(conHistory.slice(-50))); }catch(e){}\n}\nfunction conLoadHistory(){\n  try{\n    const raw = localStorage.getItem(\'sixmConHistory\');\n    if(raw) conHistory.push(...JSON.parse(raw));\n  }catch(e){}\n}\nfunction conVisible(l){\n  if(document.getElementById(\'conNoStats\').checked && l.k === \'stats\') return false;\n  const q = (document.getElementById(\'conFilter\').value || \'\').trim().toLowerCase();\n  if(q && !(l.text || \'\').toLowerCase().includes(q) &&\n     !(l.t || \'\').includes(q)) return false;\n  return true;\n}\nfunction conRow(l){\n  return \'<div class="conline k-\' + esc(l.k || \'out\') + \'">\' +\n    \'<span class="contime">\' + esc(l.t || \'\') + \'</span>\' +\n    \'<span class="context">\' + esc(l.text || \'\') + \'</span></div>\';\n}\nfunction conRedraw(){\n  const box = document.getElementById(\'conLog\');\n  if(!box) return;\n  const shown = conLines.filter(conVisible);\n  if(!shown.length){\n    box.innerHTML = \'<div class="empty">Nothing to show\' +\n      (conLines.length ? \' with that filter.\' : \' yet.\') + \'</div>\';\n    return;\n  }\n  box.innerHTML = shown.map(conRow).join(\'\');\n  box.scrollTop = box.scrollHeight;\n}\nfunction conAtBottom(){\n  const box = document.getElementById(\'conLog\');\n  if(!box) return true;\n  return box.scrollHeight - box.scrollTop - box.clientHeight < 40;\n}\nfunction conApply(lines){\n  if(!lines || !lines.length) return;\n  const stick = conAtBottom();\n  conLines = conLines.concat(lines);\n  if(conLines.length > 3000) conLines = conLines.slice(-3000);\n  const box = document.getElementById(\'conLog\');\n  if(!box) return;\n  const shown = lines.filter(conVisible);\n  if(shown.length){\n    const empty = box.querySelector(\'.empty\');\n    if(empty) box.innerHTML = \'\';\n    box.innerHTML += shown.map(conRow).join(\'\');\n    if(box.children.length > 3000) box.innerHTML = box.innerHTML;\n    if(stick) box.scrollTop = box.scrollHeight;\n  }\n}\nasync function loadConsole(){\n  const box = document.getElementById(\'conLog\');\n  if(!box || conPaused) return;\n  try{\n    const r = await fetch(\'/api/admin/console?since=\' + conNext, {cache:\'no-store\'});\n    const j = await r.json();\n    if(j.next === undefined) return;\n    if(conNext === 0){\n      conLines = j.lines || [];\n      conRedraw();\n    } else if(j.lines && j.lines.length){\n      conApply(j.lines);\n    }\n    conNext = j.next;\n    const hint = document.getElementById(\'conHint\');\n    if(hint) hint.textContent = j.total + \' lines seen\';\n    const kept = document.getElementById(\'conKept\');\n    if(kept) kept.textContent = j.max;\n  }catch(e){}\n}\nfunction conTogglePause(){\n  conPaused = !conPaused;\n  document.getElementById(\'conPause\').textContent = conPaused ? \'Resume\' : \'Pause\';\n  if(!conPaused) loadConsole();\n}\nfunction conClear(){\n  conLines = [];\n  conRedraw();\n}\nfunction conKey(ev){\n  const el = ev.target;\n  if(ev.key === \'Enter\'){\n    ev.preventDefault();\n    conSend(null);\n    return;\n  }\n  if(ev.key === \'ArrowUp\'){\n    if(!conHistory.length) return;\n    ev.preventDefault();\n    conHistAt = conHistAt < 0 ? conHistory.length - 1 : Math.max(0, conHistAt - 1);\n    el.value = conHistory[conHistAt] || \'\';\n  }\n  if(ev.key === \'ArrowDown\'){\n    if(conHistAt < 0) return;\n    ev.preventDefault();\n    conHistAt += 1;\n    if(conHistAt >= conHistory.length){ conHistAt = -1; el.value = \'\'; }\n    else el.value = conHistory[conHistAt] || \'\';\n  }\n}\nasync function conSend(btn){\n  const el = document.getElementById(\'conCmd\');\n  const cmd = (el.value || \'\').trim();\n  if(!cmd) return;\n  const label = btn ? btn.textContent : \'\';\n  if(btn){ btn.disabled = true; btn.textContent = \'...\'; }\n  if(conHistory[conHistory.length - 1] !== cmd){ conHistory.push(cmd); conStore(); }\n  conHistAt = -1;\n  el.value = \'\';\n  try{\n    const r = await fetch(\'/api/admin/console\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({command: cmd})});\n    const j = await r.json();\n    if(!j.ok) toast(false, \'console\', j.error || \'failed\');\n    else toast(true, \'console\', cmd + (j.reply ? \'\\n\' + j.reply : \'\\n(sent)\'));\n  }catch(e){\n    toast(false, \'console\', \'request failed: \' + e);\n  }\n  if(btn){ btn.disabled = false; btn.textContent = label; }\n  loadConsole();\n  loadActivity();\n}\nasync function conSearch(){\n  const q = (document.getElementById(\'conSearchQ\').value || \'\').trim();\n  const out = document.getElementById(\'conSearchOut\');\n  if(!q){ out.style.display = \'none\'; return; }\n  out.style.display = \'block\';\n  out.innerHTML = \'<div class="empty">Searching&hellip;</div>\';\n  try{\n    const r = await fetch(\'/api/admin/console/search?q=\' + encodeURIComponent(q) +\n                          \'&limit=200\', {cache:\'no-store\'});\n    const j = await r.json();\n    if(!j.matches || !j.matches.length){\n      out.innerHTML = \'<div class="empty">No line contains "\' + esc(q) + \'".</div>\';\n      return;\n    }\n    out.innerHTML = j.matches.map(conRow).join(\'\') +\n      (j.more ? \'<div class="empty">Showing the newest 200 matches.</div>\' : \'\');\n    out.scrollTop = 0;\n  }catch(e){\n    out.innerHTML = \'<div class="empty">Search failed: \' + esc(e) + \'</div>\';\n  }\n}\n\n/* ----------------------------------------------------------- resources -- */\nlet resSig = \'\';\nfunction resRow(r){\n  const state = r.running === null || r.running === undefined\n    ? \'<span class="pill neutral resstate">unknown</span>\'\n    : (r.running ? \'<span class="pill on resstate"><span class="dot"></span>running</span>\'\n                 : \'<span class="pill off resstate"><span class="dot"></span>stopped</span>\');\n  const meta = [];\n  if(r.memory_kib) meta.push(r.memory_kib + \' KiB\');\n  if(r.generation) meta.push(\'gen \' + r.generation);\n  if(r.has_client) meta.push(\'client files\');\n  const sw = r.toggleable\n    ? \'<label class="switch" title="turn this resource on or off">\' +\n        \'<input type="checkbox" data-res="\' + esc(r.name) + \'"\' +\n        (r.autostart ? \' checked\' : \'\') + \' onchange="toggleRes(this)">\' +\n        \'<span class="track"></span></label>\'\n    : \'<span class="switch off" title="a FiveM-style resource has no autostart switch"></span>\';\n  const rs = \'<button class="ghost resrestart" title="restart this resource now" \' +\n    \'onclick="resRestart(this, \\\'\' + esc(r.name) + \'\\\')">Restart</button>\';\n  return \'<div class="resrow\' + (r.running ? \' isrun\' : \'\') + \'">\' + sw +\n    \'<div class="resmain"><div class="restop"><b>\' + esc(r.name) + \'</b>\' +\n      (r.version ? \' <span class="resver">\' + esc(r.version) + \'</span>\' : \'\') +\n      state + \'</div>\' +\n      \'<div class="muted resdesc">\' + esc(r.description || \'\') + \'</div></div>\' +\n    \'<span class="resmeta">\' + esc(meta.join(\' \\u00b7 \')) + \'</span>\' + rs + \'</div>\';\n}\nlet resAll = [];\nfunction resFilter(){\n  const box = document.getElementById(\'resList\');\n  if(!box) return;\n  const q = (document.getElementById(\'resSearch\') || {value: \'\'}).value\n    .trim().toLowerCase();\n  const terms = q ? q.split(/\\s+/).filter(Boolean) : [];\n  // every term has to match somewhere in the row: name, description, version\n  const shown = resAll.filter(r => terms.every(t =>\n    (r.name || \'\').toLowerCase().includes(t) ||\n    (r.description || \'\').toLowerCase().includes(t) ||\n    (r.version || \'\').toLowerCase().includes(t)));\n  const count = document.getElementById(\'resCount\');\n  if(count) count.textContent = q\n    ? (shown.length + \' of \' + resAll.length + \' match\')\n    : \'\';\n  if(!shown.length){\n    box.innerHTML = \'<div class="empty">No resource matches "\' +\n      esc(q) + \'".</div>\';\n    return;\n  }\n  box.innerHTML = shown.map(resRow).join(\'\');\n}\nfunction renderResources(j){\n  const box = document.getElementById(\'resList\');\n  if(!box || !j) return;\n  const sig = j.total + \':\' + (j.status_age === null ? \'x\' : \'y\') + \':\' +\n    (j.resources || []).filter(r => r.running || r.running === false)\n      .map(r => r.name + (r.running ? \'1\' : \'0\') + (r.autostart ? \'1\' : \'0\')).join(\',\');\n  const hint = document.getElementById(\'resHint\');\n  if(hint) hint.textContent = j.total + \' in \' + j.dir +\n    (j.status_age === null ? \'\' : \' \\u00b7 status \' + j.status_age + \'s old\');\n  const warn = document.getElementById(\'resWarn\');\n  if(warn){\n    const off = !j.server_running;\n    warn.style.display = off ? \'block\' : \'none\';\n    if(off) warn.textContent = \'The server is not running - showing what is on \' +\n      \'disk. Live status and the immediate start/stop are unavailable.\';\n  }\n  if(sig === resSig) return;\n  resSig = sig;\n  resAll = j.resources || [];\n  if(!resAll.length){\n    box.innerHTML = \'<div class="empty">No resources found.</div>\';\n    return;\n  }\n  resFilter();                 // keep whatever is in the search box applied\n}\nasync function loadResources(){\n  try{\n    renderResources(await (await fetch(\'/api/admin/resources\',\n                                       {cache:\'no-store\'})).json());\n  }catch(e){}\n}\nasync function resRefresh(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  try{\n    const r = await fetch(\'/api/admin/resources\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({op: \'refresh\'})});\n    const j = await r.json();\n    if(j.ok) toast(true, \'resources\', j.message || \'refreshed\');\n    else toast(false, \'resources\', j.error || \'failed\');\n    resSig = \'\';\n    renderResources(j.resources);\n    loadActivity();\n  }catch(e){\n    toast(false, \'resources\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function resRestart(el, name){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  try{\n    const r = await fetch(\'/api/admin/resources\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({name: name, op: \'restart\'})});\n    const j = await r.json();\n    if(j.ok) toast(true, name + \' restart\', j.message || \'restarted\');\n    else toast(false, name + \' restart\', j.error || \'failed\');\n    resSig = \'\';\n    renderResources(j.resources);\n    loadActivity();\n  }catch(e){\n    toast(false, name + \' restart\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function toggleRes(el){\n  const name = el.dataset.res;\n  const want = el.checked;\n  el.disabled = true;\n  try{\n    const r = await fetch(\'/api/admin/resources\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({name: name, enabled: want})});\n    const j = await r.json();\n    if(j.ok){\n      toast(true, \'resource \' + name,\n            (want ? \'enabled - started now and at boot\'\n                  : \'disabled - stopped now and at boot\') +\n            (j.message && j.message.indexOf(\'\\n\') >= 0\n              ? \'\\n\' + j.message.split(\'\\n\').slice(1).join(\' \').trim() : \'\'));\n      resSig = \'\';\n      renderResources(j.resources);\n      loadActivity();\n    } else {\n      el.checked = !want;\n      toast(false, \'resource \' + name, j.error || \'failed\');\n    }\n  }catch(e){\n    el.checked = !want;\n    toast(false, \'resource \' + name, \'request failed: \' + e);\n  }\n  el.disabled = false;\n}\n\n/* --------------------------------------------------------- file manager -- */\n/* The server\'s data folder, as paths relative to it. The server refuses\n   anything that resolves outside it, and never reads or writes a .key file. */\nlet filePath = \'\';\nlet fileShown = {path: \'\', text: \'\', truncated: false};\nfunction fileSize(n){\n  if(n === null || n === undefined) return \'-\';\n  if(n < 1024) return n + \' B\';\n  if(n < 1024 * 1024) return (n / 1024).toFixed(1) + \' kB\';\n  return (n / (1024 * 1024)).toFixed(2) + \' MB\';\n}\nfunction fileWhen(ts){\n  if(!ts) return \'\';\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return d.getFullYear()+\'-\'+p(d.getMonth()+1)+\'-\'+p(d.getDate())+\' \'+\n         p(d.getHours())+\':\'+p(d.getMinutes());\n}\nfunction fileRow(e){\n  const full = filePath ? filePath + \'/\' + e.name : e.name;\n  const isDir = e.kind === \'dir\';\n  const meta = isDir ? \'folder\' : fileSize(e.size) + \'  \' + fileWhen(e.mtime);\n  const tag = e.locked ? \'<span class="histnote">key</span>\' : \'\';\n  const acts = [];\n  if(isDir){\n    acts.push(\'<button class="ghost" onclick="fileRowOpen(this)">Open</button>\');\n  } else if(!e.locked){\n    acts.push(\'<button class="ghost" onclick="fileRowOpen(this)">View</button>\');\n    acts.push(\'<button class="ghost" onclick="fileRowEdit(this)">Edit</button>\');\n  }\n  if(!e.locked)\n    acts.push(\'<button class="ghost" onclick="fileRowDelete(this)">Delete</button>\');\n  return \'<div class="modrow" data-path="\' + esc(full) +\n         \'" data-kind="\' + esc(e.kind) + \'">\' +\n    \'<b class="mono">\' + (isDir ? \'/\' : \'\') + \'</b>\' +\n    \'<span class="modname">\' + esc(e.name) + \'</span>\' + tag +\n    \'<span class="modmeta">\' + esc(meta) + \'</span>\' +\n    (acts.length ? \'<span class="rowacts">\' + acts.join(\'\') + \'</span>\' : \'\') +\n    \'</div>\';\n}\n/* ---------------------------------------------------------- ftp card ---- */\n/* The instance\'s SFTP account, from /api/admin/ftp (data/ftp.json, written\n   by sixm-sftp-account.sh on the host). Admin only, because it shows the\n   password. */\nlet ftpLast = null;\nfunction fileFtpHide(){\n  document.getElementById(\'ftpCard\').style.display = \'none\';\n}\nfunction ftpText(j){\n  return [\'Protocol: \' + String(j.protocol || \'sftp\').toUpperCase(),\n          \'Host: \' + (j.host || \'\'),\n          \'Port: \' + j.port,\n          \'Username: \' + (j.user || \'\'),\n          \'Password: \' + (j.password || \'\'),\n          \'Path: \' + (j.path || \'/\')].join(\'\\n\');\n}\nfunction ftpShow(j){\n  ftpLast = j;\n  const ok = !!(j && j.configured);\n  document.getElementById(\'ftpDetails\').style.display = ok ? \'\' : \'none\';\n  document.getElementById(\'ftpNone\').style.display = ok ? \'none\' : \'block\';\n  document.getElementById(\'ftpCopyBtn\').style.display = ok ? \'\' : \'none\';\n  if(!ok) return;\n  document.getElementById(\'ftpProto\').textContent =\n    String(j.protocol || \'sftp\').toUpperCase();\n  document.getElementById(\'ftpHost\').textContent = j.host || \'-\';\n  document.getElementById(\'ftpPort\').textContent = j.port;\n  document.getElementById(\'ftpUser\').textContent = j.user;\n  document.getElementById(\'ftpPass\').textContent = j.password;\n  document.getElementById(\'ftpPath\').textContent = j.path || \'/\';\n}\nasync function fileFtp(){\n  const card = document.getElementById(\'ftpCard\');\n  card.style.display = \'block\';\n  document.getElementById(\'ftpNote\').textContent = \'loading\\u2026\';\n  try{\n    const r = await fetch(\'/api/admin/ftp\', {cache:\'no-store\'});\n    if(r.status === 403){\n      document.getElementById(\'ftpDetails\').style.display = \'none\';\n      document.getElementById(\'ftpNone\').style.display = \'block\';\n      document.getElementById(\'ftpNone\').textContent =\n        \'only an admin can see the file transfer account\';\n      document.getElementById(\'ftpCopyBtn\').style.display = \'none\';\n      document.getElementById(\'ftpNote\').textContent = \'\';\n      return;\n    }\n    ftpShow(await r.json());\n    document.getElementById(\'ftpNote\').textContent = \'\';\n  }catch(e){\n    document.getElementById(\'ftpNote\').textContent =\n      \'could not load the FTP details: \' + e;\n  }\n  card.scrollIntoView({block:\'nearest\'});\n}\nasync function ftpCopy(el){\n  if(!ftpLast || !ftpLast.configured) return;\n  const text = ftpText(ftpLast);\n  const label = el ? el.textContent : \'\';\n  try{\n    if(navigator.clipboard && navigator.clipboard.writeText){\n      await navigator.clipboard.writeText(text);\n    } else {\n      throw new Error(\'no clipboard\');\n    }\n    toast(true, \'ftp\', \'details copied\');\n  }catch(e){\n    /* the clipboard needs a secure page: show the block to copy by hand */\n    const note = document.getElementById(\'ftpNote\');\n    note.textContent = text.replace(/\\n/g, \'  \\u00b7  \');\n    toast(false, \'ftp\', \'copy by hand - the details are shown beside the button\');\n  }\n  if(el){ el.textContent = label; }\n}\n\nasync function filePost(body){\n  const r = await fetch(\'/api/admin/files\', {method:\'POST\',\n    headers:{\'Content-Type\':\'application/json\'}, body: JSON.stringify(body)});\n  return await r.json();\n}\nasync function loadFiles(path){\n  const box = document.getElementById(\'fileList\');\n  if(!box) return;\n  try{\n    const r = await fetch(\'/api/admin/files?path=\' + encodeURIComponent(path || \'\'),\n                          {cache:\'no-store\'});\n    const j = await r.json();\n    if(!j.ok){\n      box.innerHTML = \'<div class="empty">\' + esc(j.error || \'failed\') + \'</div>\';\n      return;\n    }\n    filePath = j.path || \'\';\n    document.getElementById(\'filePath\').textContent = \'/\' + filePath;\n    document.getElementById(\'fileUp\').disabled = !filePath;\n    const rows = (j.entries || []).map(fileRow);\n    if(j.more) rows.push(\'<div class="empty">and \' + j.more +\n                         \' more not shown</div>\');\n    box.innerHTML = rows.length ? rows.join(\'\')\n      : \'<div class="empty">This folder is empty.</div>\';\n    const n = (j.entries || []).length;\n    document.getElementById(\'fileHint\').textContent =\n      n + \' entr\' + (n === 1 ? \'y\' : \'ies\');\n  }catch(e){\n    box.innerHTML = \'<div class="empty">could not list that folder: \' +\n                    esc(e) + \'</div>\';\n  }\n}\nfunction fileOpen(path){\n  document.getElementById(\'fileViewCard\').style.display = \'none\';\n  loadFiles(path);\n}\nfunction fileUp(){\n  if(!filePath) return;\n  const i = filePath.lastIndexOf(\'/\');\n  fileOpen(i < 0 ? \'\' : filePath.slice(0, i));\n}\nfunction fileReload(){ loadFiles(filePath); }\nfunction fileRowFrom(el){\n  return el && el.closest ? el.closest(\'.modrow\') : null;\n}\nfunction fileRowOpen(el){\n  const row = fileRowFrom(el);\n  if(!row) return;\n  if(row.dataset.kind === \'dir\') fileOpen(row.dataset.path);\n  else fileRead(row.dataset.path);\n}\nfunction fileRowEdit(el){\n  const row = fileRowFrom(el);\n  if(!row) return;\n  fileRead(row.dataset.path).then(ok => { if(ok) fileStartEdit(); });\n}\nfunction fileRowDelete(el){\n  const row = fileRowFrom(el);\n  if(!row) return;\n  const path = row.dataset.path;\n  const isDir = row.dataset.kind === \'dir\';\n  if(!confirm(\'Delete /\' + path + (isDir ? \' and everything in it\' : \'\') + \'?\')) return;\n  fileDelete(path, el);\n}\nasync function fileDelete(path, el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  try{\n    const j = await filePost({op: \'delete\', path: path});\n    toast(j.ok, \'delete\', j.ok ? (j.message || \'deleted\') : (j.error || \'failed\'));\n    if(j.ok){\n      if(fileShown.path === path || fileShown.path.indexOf(path + \'/\') === 0)\n        document.getElementById(\'fileViewCard\').style.display = \'none\';\n      loadFiles(filePath);\n      loadActivity();\n    }\n  }catch(e){\n    toast(false, \'delete\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function fileRead(path){\n  const card = document.getElementById(\'fileViewCard\');\n  document.getElementById(\'fileName\').textContent = \'/\' + path;\n  document.getElementById(\'fileMeta\').textContent = \'\';\n  document.getElementById(\'fileNote\').textContent = \'\';\n  document.getElementById(\'fileView\').textContent = \'loading\\u2026\';\n  document.getElementById(\'fileView\').style.display = \'\';\n  document.getElementById(\'fileEdit\').style.display = \'none\';\n  document.getElementById(\'fileEditBtn\').style.display = \'none\';\n  document.getElementById(\'fileSaveBtn\').style.display = \'none\';\n  document.getElementById(\'fileCancelBtn\').style.display = \'none\';\n  fileShown = {path: path, text: \'\', truncated: false};\n  card.style.display = \'block\';\n  card.scrollIntoView({block:\'nearest\'});\n  try{\n    const r = await fetch(\'/api/admin/files/read?path=\' + encodeURIComponent(path),\n                          {cache:\'no-store\'});\n    const j = await r.json();\n    if(!j.ok){\n      document.getElementById(\'fileView\').textContent =\n        j.error || \'could not read that file\';\n      return false;\n    }\n    fileShown = {path: path, text: j.text || \'\', truncated: !!j.truncated};\n    document.getElementById(\'fileView\').textContent = j.text || \'\';\n    document.getElementById(\'fileMeta\').textContent =\n      fileSize(j.size) + (j.truncated ? \'  \\u00b7  first 256 kB shown\' : \'\');\n    if(!j.truncated) document.getElementById(\'fileEditBtn\').style.display = \'\';\n    return true;\n  }catch(e){\n    document.getElementById(\'fileView\').textContent = \'request failed: \' + e;\n    return false;\n  }\n}\nfunction fileStartEdit(){\n  if(!fileShown.path) return;\n  const box = document.getElementById(\'fileEdit\');\n  box.value = fileShown.text || \'\';\n  box.style.display = \'\';\n  document.getElementById(\'fileView\').style.display = \'none\';\n  document.getElementById(\'fileEditBtn\').style.display = \'none\';\n  document.getElementById(\'fileSaveBtn\').style.display = \'\';\n  document.getElementById(\'fileCancelBtn\').style.display = \'\';\n  document.getElementById(\'fileNote\').textContent = \'editing\';\n  box.focus();\n}\nfunction fileCancelEdit(){\n  document.getElementById(\'fileEdit\').style.display = \'none\';\n  document.getElementById(\'fileView\').style.display = \'\';\n  document.getElementById(\'fileEditBtn\').style.display = fileShown.path ? \'\' : \'none\';\n  document.getElementById(\'fileSaveBtn\').style.display = \'none\';\n  document.getElementById(\'fileCancelBtn\').style.display = \'none\';\n}\nasync function fileSave(el){\n  const label = el ? el.textContent : \'\';\n  const text = document.getElementById(\'fileEdit\').value;\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  try{\n    const j = await filePost({op: \'write\', path: fileShown.path, text: text});\n    toast(j.ok, \'save\', j.ok ? (j.message || \'saved\') : (j.error || \'failed\'));\n    if(j.ok){\n      fileShown.text = text;\n      document.getElementById(\'fileView\').textContent = text;\n      fileCancelEdit();\n      document.getElementById(\'fileNote\').textContent = \'saved\';\n      loadFiles(filePath);\n      loadActivity();\n    } else {\n      document.getElementById(\'fileNote\').textContent = j.error || \'failed\';\n    }\n  }catch(e){\n    toast(false, \'save\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function fileCreate(kind){\n  const box = document.getElementById(\'fileNew\');\n  const name = (box.value || \'\').trim();\n  const what = kind === \'dir\' ? \'new folder\' : \'new file\';\n  if(!name){ toast(false, what, \'type a name first\'); box.focus(); return; }\n  try{\n    const j = await filePost({op: \'create\', dir: filePath, name: name, kind: kind});\n    toast(j.ok, what, j.ok ? (j.message || \'created\') : (j.error || \'failed\'));\n    if(j.ok){\n      box.value = \'\';\n      loadFiles(filePath);\n      loadActivity();\n      if(kind === \'file\') fileRead(filePath ? filePath + \'/\' + name : name);\n    }\n  }catch(e){\n    toast(false, what, \'request failed: \' + e);\n  }\n}\nfunction fileExport(el){\n  const was = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'zipping...\'; }\n  toast(true, \'export\', \'zipping the data folder...\');\n  location.href = \'/api/admin/files/export\';\n  setTimeout(() => { if(el){ el.disabled = false; el.textContent = was; } }, 2500);\n}\nfunction fileUploadPicked(){\n  const inp = document.getElementById(\'fileUpload\');\n  const n = inp && inp.files ? inp.files.length : 0;\n  document.getElementById(\'fileUploadNote\').textContent =\n    n ? (n + \' file\' + (n === 1 ? \'\' : \'s\') + \' picked\') : \'\';\n}\nasync function fileUploadGo(el){\n  const inp = document.getElementById(\'fileUpload\');\n  const files = inp && inp.files ? Array.from(inp.files) : [];\n  if(!files.length){ toast(false, \'upload\', \'choose a file first\'); return; }\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'uploading...\'; }\n  let done = 0, failed = \'\';\n  for(const f of files){\n    try{\n      const r = await fetch(\'/api/admin/files/upload?path=\' +\n                            encodeURIComponent(filePath) +\n                            \'&name=\' + encodeURIComponent(f.name),\n                            {method:\'POST\',\n                             headers:{\'Content-Type\':\'application/octet-stream\'},\n                             body: f});\n      const j = await r.json();\n      if(j.ok) done++; else failed = j.error || \'failed\';\n      document.getElementById(\'fileUploadNote\').textContent =\n        j.ok ? (j.message || \'uploaded\') : (j.error || \'failed\');\n    }catch(e){\n      failed = String(e);\n    }\n  }\n  toast(!failed, \'upload\',\n        failed || (done + \' file\' + (done === 1 ? \'\' : \'s\') + \' uploaded\'));\n  if(el){ el.disabled = false; el.textContent = label; }\n  if(done){\n    inp.value = \'\';\n    document.getElementById(\'fileUploadNote\').textContent =\n      done + \' file\' + (done === 1 ? \'\' : \'s\') + \' uploaded\';\n    loadFiles(filePath);\n    loadActivity();\n  }\n}\n/* ------------------------------------------------------------ activity -- */\n/* The server keeps the last actions in <data>/activity.json, so the card still\n   has something to show after a reload - it used to be this tab\'s JS only. */\nlet activitySig = \'\';\nfunction actWhen(ts){\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return p(d.getHours()) + \':\' + p(d.getMinutes()) + \':\' + p(d.getSeconds());\n}\nfunction actRow(e, open){\n  const cls = \'actrow \' + (e.ok ? \'ok\' : \'bad\');\n  return \'<details class="\' + cls + \'"\' + (open ? \' open\' : \'\') + \'>\' +\n    \'<summary>\' +\n      \'<span class="acttime">\' + esc(actWhen(e.ts)) + \'</span>\' +\n      \'<b class="actname">\' + esc(e.action) + \'</b>\' +\n      (e.args ? \'<span class="actargs">\' + esc(e.args) + \'</span>\' : \'\') +\n      \'<span class="actpill">\' + (e.ok ? \'ok\' : \'failed\') + \'</span>\' +\n    \'</summary>\' +\n    (e.text ? \'<pre class="acttext">\' + esc(e.text) + \'</pre>\' : \'\') +\n  \'</details>\';\n}\nfunction renderActivity(j){\n  const box = document.getElementById(\'activityList\');\n  if(!box) return;\n  const rows = (j && j.entries) || [];\n  const sig = rows.length + \':\' + (rows[0] ? rows[0].seq : 0);\n  const hint = document.getElementById(\'activityHint\');\n  if(hint) hint.textContent = j && j.total\n    ? (j.total === rows.length ? rows.length + \' recorded\'\n                               : rows.length + \' of \' + j.total + \' recorded\')\n    : \'\';\n  if(sig === activitySig) return;          // nothing new: leave the page alone\n  activitySig = sig;\n  if(!rows.length){\n    box.innerHTML = \'<div class="empty">Nothing done from the panel yet.</div>\';\n    return;\n  }\n  box.innerHTML = rows.map((e, i) => actRow(e, i === 0)).join(\'\');\n}\nasync function loadActivity(){\n  try{\n    renderActivity(await (await fetch(\'/api/admin/activity?limit=15\',\n                                      {cache:\'no-store\'})).json());\n  }catch(e){}\n}\n\n/* -------------------------------------------------- automatic updates -- */\nconst AUTODAYS = [\'Mon\',\'Tue\',\'Wed\',\'Thu\',\'Fri\',\'Sat\',\'Sun\'];\nlet autoDirty = false;\nfunction markAutoDirty(){ autoDirty = true; }\nfunction autoMode(){\n  const ev = document.getElementById(\'autoModeEvery\');\n  return (ev && ev.checked) ? \'interval\' : \'schedule\';\n}\n/* Only one schedule is in use at a time: the other group\'s inputs are\n   disabled, and saveAuto does not send them, so the two can never be set\n   together. Their values are kept on the server for switching back. */\nfunction setAutoMode(){\n  const every = autoMode() === \'interval\';\n  const off = {autoRowTime: every, autoRowDays: every, autoRowEvery: !every};\n  for(const id of Object.keys(off)){\n    const row = document.getElementById(id);\n    if(row) row.classList.toggle(\'off\', off[id]);\n  }\n  const t = document.getElementById(\'autoTime\');\n  if(t) t.disabled = every;\n  for(const c of document.querySelectorAll(\'#autoDays input[data-day]\'))\n    c.disabled = every;\n  const e = document.getElementById(\'autoEvery\');\n  if(e) e.disabled = !every;\n}\nfunction autoModeChanged(){ markAutoDirty(); setAutoMode(); }\nfunction buildAutoDays(){\n  const box = document.getElementById(\'autoDays\');\n  if(!box || box.dataset.built) return;\n  box.innerHTML = AUTODAYS.map((d,i) =>\n    \'<label class="autoopt"><input type="checkbox" data-day="\'+i+\n    \'" onchange="markAutoDirty()"><span class="muted">\'+d+\'</span></label>\').join(\'\');\n  box.dataset.built = \'1\';\n}\nfunction autoDaysChosen(){\n  return [...document.querySelectorAll(\'#autoDays input[data-day]\')]\n    .filter(c => c.checked).map(c => Number(c.dataset.day));\n}\nfunction autoWhen(ts){\n  if(!ts) return \'off\';\n  const d = new Date(ts * 1000);\n  const pad = n => (n < 10 ? \'0\' : \'\') + n;\n  const left = ts - Math.floor(Date.now()/1000);\n  return d.getFullYear()+\'-\'+pad(d.getMonth()+1)+\'-\'+pad(d.getDate())+\' \'+\n         pad(d.getHours())+\':\'+pad(d.getMinutes())+\n         \'  (\' + (left > 5 ? \'in \' + fmtUp(left) : \'due now\') + \')\';\n}\nfunction renderAuto(a){\n  if(!a) return;\n  buildAutoDays();\n  if(!autoDirty){\n    document.getElementById(\'autoEnabled\').checked = !!a.enabled;\n    const sc = document.getElementById(\'autoModeSched\');\n    const ev = document.getElementById(\'autoModeEvery\');\n    if(sc) sc.checked = a.mode !== \'interval\';\n    if(ev) ev.checked = a.mode === \'interval\';\n    const t = document.getElementById(\'autoTime\');\n    if(t && document.activeElement !== t) t.value = a.time || \'04:00\';\n    const e = document.getElementById(\'autoEvery\');\n    if(e && document.activeElement !== e)\n      e.value = (a.interval_hours === undefined || a.interval_hours === null)\n        ? 6 : a.interval_hours;\n    document.getElementById(\'autoEmpty\').checked = !!a.only_when_empty;\n    for(const c of document.querySelectorAll(\'#autoDays input[data-day]\'))\n      c.checked = (a.days || []).includes(Number(c.dataset.day));\n  }\n  setAutoMode();\n  document.getElementById(\'autoNext\').textContent =\n    a.enabled ? autoWhen(a.next_run) : \'off\';\n  document.getElementById(\'autoLast\').textContent = a.last_result || \'-\';\n  document.getElementById(\'autoNote\').textContent =\n    a.script_ok ? \'\' : (\'no update script at \' + a.script);\n}\nasync function loadAuto(){\n  try{\n    renderAuto(await (await fetch(\'/api/admin/autoupdate\',{cache:\'no-store\'})).json());\n  }catch(e){}\n}\nasync function saveAuto(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  /* the mode decides which fields are sent: the other group is left alone\n     on the server, so the two schedules cannot both be set */\n  const mode = autoMode();\n  const body = {\n    enabled: document.getElementById(\'autoEnabled\').checked,\n    mode: mode,\n    only_when_empty: document.getElementById(\'autoEmpty\').checked\n  };\n  if(mode === \'interval\'){\n    body.interval_hours = document.getElementById(\'autoEvery\').value;\n  } else {\n    body.time = document.getElementById(\'autoTime\').value;\n    body.days = autoDaysChosen();\n  }\n  try{\n    const r = await fetch(\'/api/admin/autoupdate\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify(body)});\n    const j = await r.json();\n    if(j.ok){\n      autoDirty = false;\n      renderAuto(j.autoupdate);\n      toast(true, \'automatic server updates\',\n            j.autoupdate.enabled\n              ? (\'on, next \' + autoWhen(j.autoupdate.next_run))\n              : \'off\');\n    } else {\n      toast(false, \'automatic server updates\', j.error || \'failed\');\n    }\n  }catch(e){\n    toast(false, \'automatic server updates\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n\n/* -------------------------------------------------------- daily restarts -- */\nlet rsDirty = false;\nfunction markRsDirty(){ rsDirty = true; }\nfunction rsWhen(ts){\n  if(!ts) return \'off\';\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return d.getFullYear()+\'-\'+p(d.getMonth()+1)+\'-\'+p(d.getDate())+\' \'+\n         p(d.getHours())+\':\'+p(d.getMinutes())+\n         \'  (in \' + fmtUp(Math.max(0, ts - Math.floor(Date.now()/1000))) + \')\';\n}\nfunction renderRestarts(r){\n  if(!r) return;\n  if(!rsDirty){\n    document.getElementById(\'rsEnabled\').checked = !!r.enabled;\n    const t = document.getElementById(\'rsTimes\');\n    if(t && document.activeElement !== t) t.value = (r.times || []).join(\', \');\n    document.getElementById(\'rsWarn\').checked = !!r.warn;\n  }\n  document.getElementById(\'rsNext\').textContent =\n    r.enabled ? rsWhen(r.next) : \'off\';\n  document.getElementById(\'rsLast\').textContent = r.last_result || \'-\';\n}\nasync function loadRestarts(){\n  try{\n    renderRestarts(await (await fetch(\'/api/admin/restarts\',\n                                      {cache:\'no-store\'})).json());\n  }catch(e){}\n}\nasync function saveRestarts(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  const times = (document.getElementById(\'rsTimes\').value || \'\')\n    .split(/[,\\s]+/).map(s => s.trim()).filter(Boolean);\n  try{\n    const r = await fetch(\'/api/admin/restarts\', {\n      method:\'POST\', headers:{\'Content-Type\':\'application/json\'},\n      body: JSON.stringify({\n        enabled: document.getElementById(\'rsEnabled\').checked,\n        times: times,\n        warn: document.getElementById(\'rsWarn\').checked})});\n    const j = await r.json();\n    if(j.ok){\n      rsDirty = false;\n      renderRestarts(j.restarts);\n      toast(true, \'daily restarts\', j.restarts.enabled\n        ? (\'on, next \' + rsWhen(j.restarts.next))\n        : \'off\');\n      loadActivity();\n    } else {\n      toast(false, \'daily restarts\', j.error || \'failed\');\n    }\n  }catch(e){\n    toast(false, \'daily restarts\', \'request failed: \' + e);\n  }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n\n/* ---------------------------------------------------------------- tick -- */\nasync function tick(){\n  try{\n    const s = await (await fetch(\'/api/status\',{cache:\'no-store\'})).json();\n    const nm = document.getElementById(\'name\');\n    if(nm) nm.textContent = s.name;\n    const n2 = document.getElementById(\'name2\');\n    if(n2) n2.textContent = s.name;\n    document.title = \'Admin - \' + s.name;\n\n    const pill = document.getElementById(\'statePill\');\n    pill.className = \'pill \' + (s.online ? \'on\' : \'off\');\n    document.getElementById(\'stateText\').textContent = s.online ? \'Online\' : \'Offline\';\n\n    document.getElementById(\'state2\').textContent = s.online ? \'Online\' : \'Offline\';\n    document.getElementById(\'uptime\').textContent = fmtUp(s.uptime_seconds);\n    document.getElementById(\'who\').textContent = s.who || \'-\';\n    document.getElementById(\'invite\').textContent = s.invite || \'-\';\n    document.getElementById(\'seen\').textContent =\n      s.console_seen_ago===null ? \'-\' : s.console_seen_ago+\'s ago\';\n\n    if(s.branding) applyBranding(s.branding);\n    whoSelect(s.who);\n    syncWorld(s.world);\n    syncFields(s.config);\n    syncAdm(s.config);\n    syncSets(s.config);\n    syncOptional(s.config);\n    applyKnownFields();\n    const bsb = document.getElementById(\'bsBuild\');\n    if(bsb) bsb.textContent = \'build \' + (s.build === null || s.build === undefined ? \'?\' : s.build);\n\n    const ul = document.getElementById(\'players\');\n    const hint = document.getElementById(\'pcountHint\');\n    const maxp = parseInt((s.config && s.config.max_players) || \'\', 10);\n    if(hint) hint.textContent = s.player_count + (maxp ? \' / \' + maxp : \'\') + \' online\';\n    const ovp = document.getElementById(\'ovPlayers\');\n    if(ovp){\n      ovp.textContent = s.player_count + (maxp ? \' / \' + maxp : \'\');\n      const pct = maxp ? (100 * s.player_count / maxp) : 0;\n      bar(\'ovPlayersBar\', pct);\n      document.getElementById(\'ovPlayersSub\').textContent =\n        s.player_count ? s.players.map(p => p.name).join(\', \') : \'nobody connected\';\n    }\n    if(!s.players.length){\n      ul.innerHTML = \'<li class="empty">Nobody connected.</li>\';\n    } else {\n      ul.innerHTML = s.players.map(p =>\n        \'<li><span class="avatar">\'+esc(initials(p.name))+\'</span>\'+\n        \'<span class="pname">\'+esc(p.name)+\'</span>\'+\n        \'<span class="psince">\' + (p.connected_s === null || p.connected_s === undefined\n            ? \'\' : \'connected \' + fmtUp(p.connected_s)) + \'</span>\'+\n        pingTag(p.ping_ms)+\n        \'<span class="pmeta">#\'+p.id+\' &middot; \'+esc(p.key)+\'</span>\'+\n        \'<button class="ghost pbtn" onclick="tellPlayer(this, \' + p.id + \', \\\'\' +\n          esc(p.key) + \'\\\', \\\'\' + esc(p.name) + \'\\\', \\\'notice\\\')">Message</button>\'+\n        \'<button class="ghost pbtn" onclick="tellPlayer(this, \' + p.id + \', \\\'\' +\n          esc(p.key) + \'\\\', \\\'\' + esc(p.name) + \'\\\', \\\'warn\\\')">Warn</button></li>\').join(\'\');\n    }\n  }catch(e){}\n  try{\n    const h = await (await fetch(\'/api/admin/host\',{cache:\'no-store\'})).json();\n    renderHost(h);\n  }catch(e){}\n  loadAuto();\n  loadRestarts();\n/*BACKUPJS:START*/  loadBackups();\n/*BACKUPJS:END*//*DASHUPDJS:START*/  loadDashUpdate(false);\n/*DASHUPDJS:END*/\n  if(document.querySelector(\'.pane[data-pane="settings"]\').classList.contains(\'on\')) loadVersions(false);\n/*DBJS:START*/  if(document.querySelector(\'.pane[data-pane="settings"]\').classList.contains(\'on\')) loadDatabases();/*DBJS:END*/\n  loadWatchdog();\n  loadActivity();\n  loadResources();\n  if(document.querySelector(\'.pane[data-pane="console"]\').classList.contains(\'on\')) loadConsole();\n  if(document.querySelector(\'.pane[data-pane="players"]\').classList.contains(\'on\')) loadModeration(false);\n  if(document.querySelector(\'.pane[data-pane="chat"]\').classList.contains(\'on\')) loadChat();\n/*DEVJS:START*/\n  if(document.querySelector(\'.pane[data-pane="dev"]\').classList.contains(\'on\')) loadDev();\n/*DEVJS:END*/\n}\n\ndocument.addEventListener(\'keydown\', (e) => {\n  if(e.key === \'Escape\') closeSide();\n});\nwindow.addEventListener(\'resize\', () => {\n  if(window.innerWidth > 900) closeSide();\n});\ninitTabs(); applyKnownFields(); conLoadHistory();\ntick(); setInterval(tick, 4000); checkUpdate(true); refreshBranding(true);\nsetInterval(() => checkUpdate(true), 3600000);\n/*DEVJS:START*/\n/* ---------------------------------------------------------- developers -- */\nfunction devWhen(ts){\n  if(!ts) return \'-\';\n  const d = new Date(ts * 1000);\n  const p = n => (n < 10 ? \'0\' : \'\') + n;\n  return d.getFullYear()+\'-\'+p(d.getMonth()+1)+\'-\'+p(d.getDate())+\' \'+\n         p(d.getHours())+\':\'+p(d.getMinutes());\n}\nfunction renderDev(j){\n  if(!j) return;\n  const repo = document.getElementById(\'devRepo\');\n  const br = document.getElementById(\'devBranch\');\n  const sub = document.getElementById(\'devSubdir\');\n  if(repo && document.activeElement !== repo) repo.value = j.repo || \'\';\n  if(sub && document.activeElement !== sub) sub.value = j.subdir || \'\';\n  if(br){\n    const list = [j.branch || \'\'].concat(j.branches || []);\n    const sig = list.join(\',\');\n    if(br.dataset.sig !== sig){\n      const seen = {};\n      const opts = [];\n      for(const b of list){\n        if(!b || seen[b]) continue;\n        seen[b] = 1;\n        opts.push(\'<option value="\' + esc(b) + \'">\' + esc(b) + \'</option>\');\n      }\n      opts.push(\'<option value="">the repo default</option>\');\n      br.innerHTML = opts.join(\'\');\n      br.dataset.sig = sig;\n    }\n    if(document.activeElement !== br) br.value = j.branch || \'\';\n  }\n  const tok = document.getElementById(\'devToken\');\n  if(tok) tok.placeholder = j.has_token ? \'a token is saved - leave blank to keep it\'\n                                        : \'only for a private repository\';\n  document.getElementById(\'devLocal\').textContent = j.local_sha || \'-\';\n  document.getElementById(\'devRemote\').textContent = j.remote_sha || \'-\';\n  const st = document.getElementById(\'devState\');\n  if(st){\n    if(!j.repo)            st.textContent = \'no repository set\';\n    else if(j.error)       st.textContent = j.error;\n    else if(j.behind)      st.textContent = \'Update available (\' + j.behind +\n                                           \' commit\' + (j.behind === 1 ? \'\' : \'s\') + \')\';\n    else if(!j.clone)      st.textContent = \'not pulled yet\';\n    else if(j.available)   st.textContent = \'Update available\';\n    else                   st.textContent = \'Up to date\';\n  }\n  document.getElementById(\'devLast\').textContent = j.last_pull_at\n    ? devWhen(j.last_pull_at) + (j.last_result ? \'  \' + j.last_result : \'\')\n    : (j.last_result || \'-\');\n  document.getElementById(\'devHint\').textContent = j.installed.length\n    ? (j.installed.length + \' installed from this repo\') : \'\';\n  const box = document.getElementById(\'devResList\');\n  const rows = j.repo_resources || [];\n  const hint = document.getElementById(\'devResHint\');\n  if(hint) hint.textContent = rows.length ? (rows.length + \' resource\' +\n                                              (rows.length === 1 ? \'\' : \'s\'))\n                                          : \'\';\n  if(box){\n    if(!j.repo){ box.innerHTML = \'<div class="empty">Set a repository above.</div>\'; }\n    else if(!rows.length){\n      box.innerHTML = \'<div class="empty">\' + (j.clone\n        ? \'No resource folder in the checkout - a folder with a resource.toml inside it.\'\n        : \'Nothing pulled yet - press Pull.\') + \'</div>\';\n    } else {\n      box.innerHTML = rows.map(n =>\n        \'<div class="modrow"><b class="mono">\' + esc(n) + \'</b>\' +\n        (j.installed.indexOf(n) >= 0 ? \'<span class="histnote">on the server</span>\' : \'\') +\n        \'</div>\').join(\'\');\n    }\n  }\n  const btn = document.getElementById(\'devPullBtn\');\n  if(btn) btn.disabled = !j.repo;\n}\nasync function loadDev(){\n  try{\n    renderDev(await (await fetch(\'/api/admin/dev\', {cache:\'no-store\'})).json());\n  }catch(e){}\n}\nasync function devPost(body){\n  const r = await fetch(\'/api/admin/dev\', {method:\'POST\',\n    headers:{\'Content-Type\':\'application/json\'}, body: JSON.stringify(body)});\n  return await r.json();\n}\nasync function devListBranches(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  try{\n    const j = await devPost({op:\'branches\'});\n    if(j.ok) toast(true, \'branches\', (j.branches || []).length + \' found\');\n    else toast(false, \'branches\', j.error || \'failed\');\n    if(j.dev && j.ok) j.dev.branches = j.branches;\n    renderDev(j.dev);\n  }catch(e){ toast(false, \'branches\', \'request failed: \' + e); }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function devSave(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'saving...\'; }\n  try{\n    const j = await devPost({\n      repo: document.getElementById(\'devRepo\').value,\n      branch: document.getElementById(\'devBranch\').value,\n      subdir: document.getElementById(\'devSubdir\').value,\n      token: document.getElementById(\'devToken\').value\n    });\n    toast(j.ok, \'resource repository\', j.ok\n      ? \'saved\' : (j.error || \'failed\'));\n    if(j.ok) document.getElementById(\'devToken\').value = \'\';\n    renderDev(j.dev);\n  }catch(e){ toast(false, \'resource repository\', \'request failed: \' + e); }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function devForgetToken(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'...\'; }\n  try{\n    const j = await devPost({clear_token: true});\n    toast(j.ok, \'token\', j.ok ? \'forgotten\' : (j.error || \'failed\'));\n    renderDev(j.dev);\n  }catch(e){ toast(false, \'token\', \'request failed: \' + e); }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function devCheck(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'checking...\'; }\n  try{\n    const j = await devPost({op:\'check\'});\n    const d = j.dev || {};\n    const say = j.ok\n      ? (d.behind ? d.behind + \' new commit\' + (d.behind === 1 ? \'\' : \'s\') : \'up to date\')\n      : (j.error || \'failed\');\n    toast(j.ok, \'check\', say);\n    renderDev(d);\n  }catch(e){ toast(false, \'check\', \'request failed: \' + e); }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\nasync function devPull(el){\n  const label = el ? el.textContent : \'\';\n  if(el){ el.disabled = true; el.textContent = \'pulling...\'; }\n  try{\n    const j = await devPost({op:\'pull\'});\n    toast(j.ok, \'pull\', j.ok ? (j.message || \'pulled\') : (j.error || \'failed\'));\n    renderDev(j.dev);\n    loadResources();\n    loadActivity();\n  }catch(e){ toast(false, \'pull\', \'request failed: \' + e); }\n  if(el){ el.disabled = false; el.textContent = label; }\n}\n/*DEVJS:END*/\n</script>\n</body></html>\n'

LOGIN_HTML = '''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#12072a">
<meta name="robots" content="noindex">
<title>Sign in &mdash; __NAME__</title>
<style>__CSS__</style></head>
<body class="pub">
<div class="loginwrap">
  <div class="brand" style="justify-content:center">
    __LOGO__
    <div>
      <div class="brandname">__BRAND__</div>
      <div class="brandsub">admin panel</div>
    </div>
  </div>
  <form class="card logincard" method="post" action="/admin/login">
    <h2>Sign in</h2>
    <label for="user">Username</label>
    <input id="user" name="user" autocomplete="username" autofocus required>
    <label for="password">Password</label>
    <input id="password" name="password" type="password"
           autocomplete="current-password" required>
    __ERROR__
    <div class="spacer"></div>
    <button class="primary" type="submit" style="width:100%">Sign in</button>
    <p class="muted" style="margin:14px 0 0;text-align:center">
      <a href="/">&larr; back to the public page</a></p>
  </form>
</div>
</body></html>
'''


def render_login(error="", setup=False):
    """The sign-in page. setup=True is the very first run: create the admin."""
    page = render_page(LOGIN_HTML)
    page = page.replace("__ERROR__", ('<div class="loginerr">%s</div>'
                                      % html.escape(error)) if error else "")
    if setup:
        page = page.replace("<h2>Sign in</h2>",
                            "<h2>Create the first account</h2>")
        page = page.replace('action="/admin/login"', 'action="/admin/setup"')
        page = page.replace("    <label for=\"password\">Password</label>",
                            "    <label for=\"password\">Password "
                            "<span class=\"muted\">(10 characters or more)</span></label>")
        page = page.replace('<input id="password" name="password" type="password"\n'
                            '           autocomplete="current-password" required>',
                            '<input id="password" name="password" type="password"\n'
                            '           minlength="10" autocomplete="new-password" required>\n'
                            '    <label for="password2">Password again</label>\n'
                            '    <input id="password2" name="password2" type="password"\n'
                            '           minlength="10" autocomplete="new-password" required>')
        page = page.replace('<button class="primary" type="submit" style="width:100%">Sign in</button>',
                            '<button class="primary" type="submit" style="width:100%">Create account</button>')
        page = page.replace("      <a href=\"/\">&larr; back to the public page</a></p>",
                            "      This account is an admin. Add more people under "
                            "<span class=\"mono\">Users</span> once you are in.</p>")
    return page


def render_page(template, user=None, role=None, public=False):
    """Fill a page template in. Both pages get the same branding, so the public
    page and the panel can never disagree about the logo or the links.

    `user` is the account that is signed in; the panel shows it in the sidebar.
    It used to be filled from the .env login instead, which is the wrong name
    whenever somebody else is signed in (a viewer saw "signed in as admin")."""
    name, desc = read_toml_name()
    settings = load_settings()
    brand = branding_payload()
    label = settings["brand"] or name or "FasterMP"
    initials = "".join(w[0] for w in label.split()[:2]).upper() or "S"
    if brand["logo_url"]:
        logo = ('<img class="logo" src="%s" alt="" id="sideLogo">'
                % html.escape(brand["logo_url"]))
    else:
        logo = ('<span class="logo badge" id="sideLogo">%s</span>'
                % html.escape(initials))
    links = "".join(
        '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>'
        % (html.escape(l["url"]), html.escape(l["label"]))
        for l in settings["links"])
    # the public page prints the credited title; the panel keeps the plain
    # name from server.toml, because that is the one it lets you edit
    shown = (public_server_name(name) if public
             else (bare_server_name(name) or "FasterMP server"))
    title = ("%s - %s" % (settings["brand"], shown)
             if settings["brand"] else shown)
    page = template
    page = page.replace("__CSS__", COMMON_CSS + appearance_css())
    page = page.replace("__TITLE__", html.escape(title))
    page = page.replace("__NAME__", html.escape(shown))
    page = page.replace("__DEVNAME__", html.escape(public_server_name(name)))
    page = page.replace("__DESC__", html.escape(desc or ""))
    page = page.replace("__BRAND__", html.escape(settings["brand"] or name or "FasterMP"))
    page = page.replace("__TAGLINE__", html.escape(settings["tagline"] or ""))
    page = page.replace("__LOGO__", logo)
    page = page.replace("__LINKS__", links)
    page = page.replace("__USER__", html.escape(
        user if user is not None else (load_credentials()[0] or "")))
    # the settings this build understands, and the optional resources it has:
    # both read from the installed checkout, so the page follows the build
    page = page.replace("__KNOWN_FIELDS__", json.dumps(known_panel_fields()))
    opt_rows = optional_rows()
    if not opt_rows:
        page = re.sub(r"<!-- OPTSTART -->.*?<!-- OPTEND -->", "", page,
                      flags=re.S)
    page = page.replace("__OPTIONAL_ROWS__", opt_rows)
    if not demo_mode():
        # the demo login - the card, the public line and their JS - belongs
        # only to an instance that asked for it (SIXM_DEMO), so none is served
        for pat in (r"<!-- DEMO-CARD:START -->.*?<!-- DEMO-CARD:END -->",
                    r"<!-- DEMOSEC:START -->.*?<!-- DEMOSEC:END -->",
                    r"/\*DEMOJS:START\*/.*?/\*DEMOJS:END\*/",
                    r"/\*DEMOJS2:START\*/.*?/\*DEMOJS2:END\*/"):
            page = re.sub(pat, "", page, flags=re.S)
    if hosting_mode():
        # a hosted instance: the host updates the panel and takes the backups,
        # so neither card is served - and neither is the JS that drives them
        for pat in (r"<!-- DASHUPD:START -->.*?<!-- DASHUPD:END -->",
                    r"<!-- BACKUP:START -->.*?<!-- BACKUP:END -->",
                    r"<!-- DBCARD:START -->.*?<!-- DBCARD:END -->",
                    r"/\*DASHUPDJS:START\*/.*?/\*DASHUPDJS:END\*/",
                    r"/\*BACKUPJS:START\*/.*?/\*BACKUPJS:END\*/",
                    r"/\*DBJS:START\*/.*?/\*DBJS:END\*/"):
            page = re.sub(pat, "", page, flags=re.S)
    if not dev_mode() or role_rank(role or "") < ROLE_RANK["admin"]:
        # the Developers tab and its code belong to an instance with SIXM_DEV,
        # and to an admin: it reads and writes a git repository
        for pat in (r"<!-- DEVNAV:START -->.*?<!-- DEVNAV:END -->",
                    r"<!-- DEVPANE:START -->.*?<!-- DEVPANE:END -->",
                    r"<!-- DEVNOTE:START -->.*?<!-- DEVNOTE:END -->",
                    r"/\*DEVJS:START\*/.*?/\*DEVJS:END\*/"):
            page = re.sub(pat, "", page, flags=re.S)
    # the markers themselves are build plumbing, never served
    for token in ("<!-- DEMO-CARD:START -->", "<!-- DEMO-CARD:END -->",
                  "<!-- DEMOSEC:START -->", "<!-- DEMOSEC:END -->",
                  "/*DEMOJS:START*/", "/*DEMOJS:END*/",
                  "/*DEMOJS2:START*/", "<!-- DEVNAV:START -->", "<!-- DEVNAV:END -->",
                  "<!-- DEVPANE:START -->", "<!-- DEVPANE:END -->",
                  "<!-- DEVNOTE:START -->", "<!-- DEVNOTE:END -->",
                  "<!-- DASHUPD:START -->", "<!-- DASHUPD:END -->",
                  "<!-- BACKUP:START -->", "<!-- BACKUP:END -->",
                  "<!-- DBCARD:START -->", "<!-- DBCARD:END -->",
                  "<!-- OPTSTART -->", "<!-- OPTEND -->",
                  "/*DBJS:START*/", "/*DBJS:END*/",
                  "/*DASHUPDJS:START*/", "/*DASHUPDJS:END*/",
                  "/*BACKUPJS:START*/", "/*BACKUPJS:END*/",
                  "/*DEVJS:START*/", "/*DEVJS:END*/",
                  "/*DEMOJS2:END*/"):
        page = page.replace(token, "")
    return page


# ----------------------------------------------------------------- actions ---

SAFE = re.compile(r"[\r\n]")


def server_start():
    """Start the stopped server container."""
    if container_info()["running"]:
        return False, "", "the server is already running"
    out = docker("start", CONTAINER, timeout=90)
    if not out:
        return False, "", "docker could not start %s" % CONTAINER
    return True, "started %s; the console supervisor re-attaches by itself" % CONTAINER, ""


def server_stop():
    """Stop the server container cleanly (SIGTERM, then the 15 s grace)."""
    if not container_info()["running"]:
        return False, "", "the server is already stopped"
    out = docker("stop", "-t", "15", CONTAINER, timeout=90)
    if not out:
        return False, "", "docker could not stop %s" % CONTAINER
    # the run is over: drop the player list so nothing stale is shown
    STATE["players"] = []
    STATE["run"] = None
    return True, "stopped %s" % CONTAINER, ""


def run_action(body):
    """Translate a dashboard action into a console command and run it."""
    action = (body.get("action") or "").strip()
    args = body.get("args") or []
    if isinstance(args, str):
        args = [args]

    def joined(sep=" "):
        return sep.join(str(a).strip() for a in args if str(a).strip())

    if action == "server_start":
        return server_start()
    if action == "server_stop":
        return server_stop()
    if action == "restart_in":
        # restart 90 (seconds) or restart 5m (minutes), an hour at most
        v = joined()
        m = re.match(r"^(\d{1,5})$", v) or re.match(r"^(\d{1,3})m$", v)
        if not m:
            return False, "", "give a delay like 90 (seconds) or 5m (minutes)"
        secs = int(m.group(1)) * (60 if v.endswith("m") else 1)
        if secs < 1 or secs > 3600:
            return False, "", "the delay must be between 1 second and 1 hour"
        cmd = "restart " + v
    elif action == "restart":
        # the panel has one Restart button. With players on the server it asks
        # for the 30 s warned restart; with nobody connected there is nobody to
        # warn, so it restarts at once instead of waiting out the warning.
        if players_now(container_info()):
            cmd = "restart"
        else:
            cmd = "restart now"
    elif action == "restart_now":
        cmd = "restart now"
    elif action == "restart_cancel":
        cmd = "restart cancel"
    elif action == "who":
        mode = joined()
        if mode not in ("home", "friends", "private", "everyone"):
            return False, "", "who must be home, friends or everyone"
        reply = console_ask("who " + mode, want="who can join", timeout=12)
        if reply is None:
            return False, "", "no reply from the server console"
        # the poller re-reads `who` only every 30 s, so take the new mode from
        # the reply and the panel shows it at once
        STATE["who"] = parse_who(reply) or mode
        return True, reply, ""
    elif action == "announce":
        msg = joined()
        if not msg:
            return False, "", "announce needs a message"
        cmd = "announce " + msg
    elif action in ("notice", "warn"):
        # a private message or a recorded warning, from the stafftools resource
        parts = [str(a).strip() for a in args]
        if len(parts) < 3:
            return False, "", "%s needs a player, their key and the text" % action
        pid, key, text = parts[0].lstrip("#"), parts[1], " ".join(parts[2:])
        if not re.match(r"^\d+$", pid):
            return False, "", "the player id must be a number"
        if not re.match(r"^[0-9a-f]{4,16}$", key):
            return False, "", "the player key must be the short hex key"
        if not text or len(text) > 160:
            return False, "", "the text needs 1 to 160 characters"
        if SAFE.search(text):
            return False, "", "the text must be one line"
        cmd = "%s %s %s %s" % ("staffnotice" if action == "notice" else "staffwarn",
                               pid, key, text)
    elif action in ("kick", "ban"):
        parts = joined().split(" ", 1)
        if not parts or not parts[0]:
            return False, "", "%s needs a player #id" % action
        cmd = "%s %s" % (action, joined())
    elif action == "time":
        v = joined()
        if not re.match(r"^\d{1,2}:\d{2}$", v):
            return False, "", "time must be HH:MM"
        cmd = "time " + v
    elif action == "weather":
        cmd = ("weather " + joined()).strip()
    elif action == "ambient":
        v = joined()
        if v not in ("on", "off"):
            return False, "", "ambient must be on or off"
        cmd = "ambient " + v
    elif action in WORLD_FIELDS:
        return apply_world_setting(action, joined())
    elif action in ("set_" + f for f in CONFIG_FIELDS):
        field = action[4:]
        started, _seq, err, _errors = start_config_save({field: joined()})
        if not started:
            return False, "", err
        return True, ("writing the setting; the server restarts to pick it up "
                      "(about 35 s, players are warned in game)"), ""
    elif action == "save_details":
        # the panel's single Save button: every field at once, one restart
        values = args[0] if args and isinstance(args[0], dict) else {}
        started, _seq, err, _errors = start_config_save(values)
        if not started:
            return False, "", err
        return True, ("writing the changed settings; the server restarts to "
                      "pick them up (about 35 s, players are warned in game)"), ""
    elif action == "unban":
        n = joined()
        if not re.match(r"^\d+$", n):
            return False, "", "unban needs the ban's number (see the ban list)"
        cmd = "unban " + n
    elif action == "whitelist":
        v = joined()
        word = v.split(" ", 1)[0] if v else ""
        if word not in ("on", "off", "add", "remove", "refused") and not \
                re.match(r"^\d+$", word):
            return False, "", ("whitelist takes on, off, add <#id|rN> [name], "
                               "remove <number>, refused or a page number")
        if word == "remove" and not re.match(r"^remove \d+$", v):
            return False, "", "whitelist remove needs an invitation number"
        cmd = "whitelist " + v
    elif action in ("admin_add", "admin_remove"):
        who = joined()
        if not who:
            return False, "", "needs a player name or #id"
        cmd = "admin %s %s" % ("add" if action == "admin_add" else "remove", who)
    else:
        return False, "", "unknown action: %s" % action

    if SAFE.search(cmd):
        return False, "", "control characters are not allowed"
    reply = console_ask(cmd, timeout=12)
    if reply is None:
        return False, "", "no reply from the server console"
    if action in ("notice", "warn"):
        # the resource answers on its own line; a rejection says so
        low = reply.lower()
        if ("no player" in low or "usage:" in low or "say something" in low
                or "has changed" in low):
            return False, reply, "the server refused it: %s" % reply.strip()
        return True, reply, ""
    return True, reply, ""


CONSOLE_CMD_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,400}$")


def run_console_command(command):
    """Type a line into the server console, like the Console tab does.

    This is the raw console, so anything FasterMP accepts can be sent - the same
    power the server window has. One line only, no control characters.
    """
    cmd = (command or "").strip()
    if not cmd:
        return False, "", "type a command first"
    if not CONSOLE_CMD_RE.match(cmd):
        return False, "", ("one line, up to 400 characters, no control "
                           "characters")
    reply = console_ask(cmd, timeout=15)
    if reply is None:
        reply = ""
    record_activity("console", [cmd], True, reply or "(sent, no reply)")
    return True, reply, ""



# Which release the server runs. VERSION_FILE holds either nothing (follow
# origin/main) or a git tag; update.sh reads the same file, so a pin set here
# is what the Update button, the daily --check and the automatic updates all
# work at. Nothing is rebuilt to change it here - the pin is written and
# update.sh is started, exactly like the Update button.

RELEASES_API = ("https://api.github.com/repos/traidy2222/FasterMP/releases"
                "?per_page=60")
VERSION_TAG_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
RELEASES = {"at": 0, "list": [], "error": ""}
_releases_lock = threading.Lock()
RELEASES_TTL = 600                # the list does not move every minute


def read_pin():
    """The pinned tag, or "" when the server follows origin/main."""
    try:
        with open(VERSION_FILE, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    return lines[0].strip() if lines else ""


# What the version file can ask for besides a tag: the newest published
# release, or the newest code on main. "" (what an older install has) still
# means development.
VERSION_CHANNELS = ("release", "development")
_CHANNEL_ALIASES = {"": "development", "latest": "development",
                    "development": "development", "dev": "development",
                    "main": "development", "release": "release",
                    "stable": "release", "fixes": "fixes",
                    "release+fixes": "fixes", "release-fixes": "fixes",
                    "releasefixes": "fixes"}


def version_channel(pin=None):
    """"release", "fixes", "development" or "tag" - what the version asks for."""
    pin = read_pin() if pin is None else pin
    return _CHANNEL_ALIASES.get((pin or "").strip().lower(), "tag")


def write_pin(tag):
    """Set (or clear, with "") the pin. Returns "" or an error string."""
    tag = (tag or "").strip()
    if tag and not VERSION_TAG_RE.match(tag):
        return "not a version tag: %r" % tag
    try:
        os.makedirs(os.path.dirname(VERSION_FILE) or ".", exist_ok=True)
        tmp = VERSION_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write((tag + "\n") if tag else "\n")
        os.replace(tmp, VERSION_FILE)
    except OSError as exc:
        return "could not write %s: %s" % (VERSION_FILE, exc)
    return ""


def _tag_commit(tag):
    """The commit a tag points at (fetching tags once if it is not here yet)."""
    out, rc = _git("rev-parse", "--verify", "--quiet", tag + "^{commit}")
    if rc != 0:
        _git("fetch", "--quiet", "--tags", "origin", timeout=120)
        out, rc = _git("rev-parse", "--verify", "--quiet", tag + "^{commit}")
    return out if rc == 0 and out else None


def _tag_build(tag):
    """BUILD at that tag, read from the tag's own source (None if unknown)."""
    out, rc = _git("show", "%s:crates/larp-net/src/lib.rs" % tag)
    if rc != 0:
        return None
    m = re.search(r"pub const BUILD: u32 = (\d+)", out)
    return int(m.group(1)) if m else None


_FIXES_CACHE = {"key": "", "at": 0, "sha": "", "short": "", "build": None}


def _commit_build(rev):
    """BUILD at a commit (None when it cannot be read)."""
    out, rc = _git("show", "%s:crates/larp-net/src/lib.rs" % rev, timeout=30)
    if rc != 0:
        return None
    m = re.search(r"pub const BUILD: u32 = (\d+)", out)
    return int(m.group(1)) if m else None


def _fixes_target(force=False):
    """The newest commit on main that still carries the release's BUILD.

    "Release + fixes": the fixes since the release tag, without the protocol
    change - so players are never asked for a new game mod. On a release day
    main is already the next build, and this stops at the last commit of the
    one before it. Returns (short_sha, build) or ("", None).
    """
    now = time.time()
    released, _err = _releases(force)
    if not released:
        return "", None
    tag = released[0]["tag"]
    want = released[0].get("build")
    if want is None:
        want = _tag_build(tag)
    if want is None:
        return "", None
    key = "%s:%s" % (tag, want)
    if (not force and _FIXES_CACHE["key"] == key
            and now - _FIXES_CACHE["at"] < 300):
        return _FIXES_CACHE["short"], _FIXES_CACHE["build"]
    out, rc = _git("rev-list", "--first-parent", "origin/main", "-n", "300",
                   timeout=60)
    short = ""
    if rc == 0:
        for sha in out.split():
            if _commit_build(sha) == want:
                short = sha[:7]
                break
    # no commit on main for that build (main is behind, or the release is
    # newer than this checkout knows): the release tag itself
    if not short:
        commit = _tag_commit(tag) or ""
        short = commit[:7]
    _FIXES_CACHE.update({"key": key, "at": now, "sha": short, "short": short,
                         "build": want})
    return short, want


def _releases(force=False):
    """Published releases, newest first: [{tag, build, published}].

    Cached; `force` asks GitHub again. The build number is in the release name
    ("p11.196 (build 191)") - that is what players see, and what the tag's own
    BUILD constant says, so both are checked when a version is applied.
    """
    now = time.time()
    with _releases_lock:
        if not force and RELEASES["list"] and now - RELEASES["at"] < RELEASES_TTL:
            return RELEASES["list"], RELEASES["error"]
    out, error = [], ""
    try:
        import urllib.request
        req = urllib.request.Request(RELEASES_API,
                                     headers={"User-Agent": "sixm-dash",
                                              "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = json.loads(resp.read().decode("utf-8", "replace"))
        for r in raw:
            if r.get("draft"):
                continue
            tag = str(r.get("tag_name") or "").strip()
            if not VERSION_TAG_RE.match(tag):
                continue
            m = re.search(r"\(build (\d+)\)", str(r.get("name") or ""))
            out.append({"tag": tag,
                        "build": int(m.group(1)) if m else None,
                        "published": str(r.get("published_at") or "")[:10]})
        out.sort(key=lambda r: (r["build"] if r["build"] is not None else -1,
                                r["published"]), reverse=True)
    except Exception as exc:
        error = "could not list releases: %s" % exc
    with _releases_lock:
        if out:
            RELEASES.update({"at": now, "list": out, "error": ""})
        else:
            RELEASES["error"] = error
        return RELEASES["list"], error or RELEASES["error"]


def versions_payload(force=False):
    """Installed version, the channel, and what can be picked."""
    commit, rc = _git("rev-parse", "--short", "HEAD")
    tag, trc = _git("describe", "--tags", "--exact-match", "HEAD")
    pin = read_pin()
    channel = version_channel(pin)
    released, error = _releases(force)
    newest = released[0] if released else None
    return {
        "installed": {"build": build_number(),
                      "commit": commit if rc == 0 else "",
                      "tag": tag if trc == 0 else ""},
        "pin": pin,
        "channel": channel,
        "pin_build": _tag_build(pin) if channel == "tag" else None,
        "release": ({"tag": newest["tag"], "build": newest.get("build")}
                    if newest else None),
        "fixes": ({"commit": _fixes_target()[0], "build": _fixes_target()[1]}
                  if channel == "fixes" else None),
        "versions": released,
        "error": error,
    }


def set_version(tag):
    """Choose what the server follows. Returns (ok, error).

    "release"     the newest published release (a tag, moved by a new release)
    "development" the newest code on main ("" and "latest" mean this too)
    p11.198       stay on that one release
    Writes the file; the rebuild is update.sh's job, started by the caller.
    """
    tag = (tag or "").strip()
    low = tag.lower()
    if low in _CHANNEL_ALIASES:
        tag = _CHANNEL_ALIASES[low]
    elif tag:
        if not VERSION_TAG_RE.match(tag):
            return False, "not a version tag: %r" % tag
        if not _tag_commit(tag):
            return False, ("no such release %s - check the list" % tag)
    error = write_pin(tag)
    if error:
        return False, error
    return True, ""


# ------------------------------------------------------------------ updates ---

RELEASE_INFO = ("https://github.com/traidy2222/FasterMP/releases/latest/download/update.json")

UPDATE = {
    "auto": False,          # this run was started by the scheduler, not a person
    "checking": False,
    "checked_at": 0,
    "installed_commit": "",
    "latest_commit": "",
    "installed_build": None,
    "latest_build": None,
    "available": False,
    "error": "",
    "running": False,
    "started_at": 0,
    "finished_at": 0,
    "ok": None,
    "log": [],
}
_update_lock = threading.Lock()
_log_lock = threading.Lock()


def _git(*args, timeout=90):
    try:
        out = subprocess.run(["git", "-C", SRC_DIR, *args],
                             capture_output=True, text=True, timeout=timeout)
        return out.stdout.strip(), out.returncode
    except Exception as exc:
        return str(exc), 1


def _release_build():
    """Build number in GitHub's latest release manifest (None if unreachable)."""
    try:
        import urllib.request
        req = urllib.request.Request(RELEASE_INFO,
                                     headers={"User-Agent": "sixm-dash"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return int(json.loads(resp.read().decode("utf-8", "replace"))["build"])
    except Exception:
        return None


def update_status():
    with _update_lock:
        snap = {k: v for k, v in UPDATE.items() if k != "log"}
        with _log_lock:
            snap["log_count"] = len(UPDATE["log"])
    # a tag means "do not move": the panel says so instead of offering an
    # update. The two channels do move - that is what they are for.
    pin = read_pin()
    channel = version_channel(pin)
    snap["pin"] = pin
    snap["channel"] = channel
    snap["pin_build"] = _tag_build(pin) if channel == "tag" else None
    if channel == "tag":
        snap["available"] = False
    # what a move to the fetched commit would change (empty when up to date)
    try:
        snap["route"] = upgrade_route(snap.get("installed_commit") or "",
                                      snap.get("latest_commit") or "")
    except Exception as exc:                # never break the status reply
        snap["route"] = {"needed": False, "error": str(exc)}
    snap["after"] = upgrade_after()
    return snap


def update_log(since=0):
    with _log_lock:
        lines = UPDATE["log"][since:]
        total = len(UPDATE["log"])
    with _update_lock:
        running = UPDATE["running"]
        ok = UPDATE["ok"]
        finished_at = UPDATE["finished_at"]
    return {"lines": lines, "next": total, "running": running,
            "ok": ok, "finished_at": finished_at}


def start_check():
    """Ask for a fresh comparison. Returns at once; the HTTP handler never waits."""
    with _update_lock:
        if UPDATE["checking"] or UPDATE["running"]:
            return False
        UPDATE["checking"] = True
    threading.Thread(target=_do_check, daemon=True).start()
    return True


def _do_check():
    """What the channel points at now, and whether this server is behind it."""
    try:
        _git("fetch", "--quiet", "origin", "main")
        installed, rc1 = _git("rev-parse", "--short", "HEAD")
        head_full, _ = _git("rev-parse", "HEAD")
        channel = version_channel()
        latest, latest_full, target_build, error = "", "", None, ""
        if channel == "release":
            # the newest published release: its tag, commit and build
            released, rerr = _releases()
            if released:
                tag = released[0]["tag"]
                commit = _tag_commit(tag) or ""
                latest_full = commit
                latest = commit[:7] if commit else ""
                target_build = (released[0].get("build")
                                if released[0].get("build") is not None
                                else _tag_build(tag))
                if not commit:
                    error = "could not read the commit of %s" % tag
            else:
                error = rerr or "could not list releases"
        elif channel == "fixes":
            # release + fixes: the newest commit on main for the release's build
            short, fbuild = _fixes_target(force=True)
            latest = short
            target_build = fbuild
            full, _ = _git("rev-parse", "--verify", "--quiet",
                           (short or "nope") + "^{commit}")
            latest_full = full if _ else ""
            if not short:
                error = "could not work out the newest fixes for this release"
        elif channel == "tag":
            # frozen on one release: there is never an update waiting
            tag = read_pin()
            commit = _tag_commit(tag) or ""
            latest_full = commit
            latest = commit[:7] if commit else ""
            target_build = _tag_build(tag)
        else:
            latest, rc2 = _git("rev-parse", "--short", "origin/main")
            full, _ = _git("rev-parse", "origin/main")
            if rc2 != 0 or not latest:
                error = "could not reach upstream (git fetch failed)"
            else:
                latest_full = full
                target_build = _release_build()

        with _update_lock:
            UPDATE["installed_commit"] = installed if rc1 == 0 else ""
            UPDATE["latest_commit"] = latest
            UPDATE["installed_build"] = build_number()
            UPDATE["latest_build"] = target_build
            UPDATE["channel"] = channel
            if error:
                UPDATE["error"] = error
                UPDATE["available"] = False
            else:
                UPDATE["error"] = ""
                UPDATE["available"] = bool(
                    channel != "tag" and head_full and latest_full
                    and head_full != latest_full)
            UPDATE["checked_at"] = time.time()
    except Exception as exc:
        with _update_lock:
            UPDATE["error"] = "check failed: %s" % exc
    finally:
        with _update_lock:
            UPDATE["checking"] = False


# --------------------------------------------------------- upgrade route ---
#
# A major release - one that changes the build number - can bring what a plain
# rebuild does not: a default resource the build no longer ships, an optional
# resource to opt into, a migration script that has to run on the STOPPED
# server, new server.toml keys. All of it is read from the target COMMIT with
# `git show`, so it is known before a byte of the checkout moves.

UPGRADE_FILE = os.path.join(DATA_DIR, "upgrade.json")
ROUTE_CACHE = {}
ROUTE_TTL = 300


def _route_text(rev, path):
    out, rc = _git("show", "%s:%s" % (rev, path), timeout=60)
    return out if rc == 0 else ""


def _route_build(rev):
    m = re.search(r"pub const BUILD: u32 = (\d+)",
                  _route_text(rev, "crates/larp-net/src/lib.rs"))
    return int(m.group(1)) if m else None


def _route_live_names():
    """Resource folders this instance has on disk."""
    try:
        names = os.listdir(os.path.join(SERVER_DATA, "resources"))
    except OSError:
        return set()
    return {n for n in names if RES_NAME_RE.match(n)
            and os.path.isdir(os.path.join(SERVER_DATA, "resources", n))}


def _route_bundled_names():
    """Resource names this instance's own .bundled.json says it manages.

    The game writes that manifest for the default resources it ships, so a
    name in it is a shipped resource and never something the operator added -
    which is what makes it safe to call a name missing from the target a drop.
    """
    try:
        with open(os.path.join(SERVER_DATA, "resources", ".bundled.json"),
                  encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return set()
    names = set()
    for key in (data.get("files") or {}):
        name = key.split("/", 1)[0]
        if RES_NAME_RE.match(name):
            names.add(name)
    return names


def _route_removed_resources(base, target):
    """Resource folders the target commit no longer carries.

    Read from the diff rather than by comparing one list to the other: a
    resource can stop being shipped in any commit between the two, and 194
    dropped jobs, garage and progress in one of its own (#419)."""
    out, rc = _git("diff", "--name-status", "%s..%s" % (base, target),
                   "--", "apps/sixm-server/resources/", timeout=60)
    if rc != 0:
        return set()
    gone = set()
    for line in out.splitlines():
        bits = line.split("\t")
        if len(bits) < 2 or not bits[0].strip().startswith("D"):
            continue
        rest = bits[-1].strip().split("apps/sixm-server/resources/", 1)
        if len(rest) < 2:
            continue
        name = rest[1].split("/", 1)[0]
        if RES_NAME_RE.match(name):
            gone.add(name)
    # a file removed inside a resource that is still shipped (roster's
    # coast.svg, 194) is not a dropped resource: the folder has to be gone
    return gone - _route_tree(target)


def _route_tree(rev):
    """Resource folders in the build's own resources/ tree."""
    out, rc = _git("ls-tree", "--name-only", rev,
                   "apps/sixm-server/resources/", timeout=60)
    if rc != 0 or not out:
        return set()
    names = set()
    for line in out.splitlines():
        name = line.strip().rstrip("/").split("/")[-1]
        if RES_NAME_RE.match(name):
            names.add(name)
    return names


def _route_defaults(rev):
    """Resource folder names the build ships (DEFAULT_RESOURCES)."""
    src = _route_text(rev, "apps/sixm-server/src/config.rs")
    m = re.search(r"const DEFAULT_RESOURCES[^=]*=\s*&\[(.*?)\n\];", src, re.S)
    if not m:
        return set()
    return {lit.split("/", 1)[0] for lit in re.findall(r'\("([^"]+)"', m.group(1))}


def _route_config_keys(rev):
    """Top-level keys of the Config struct: every server.toml setting."""
    src = _route_text(rev, "apps/sixm-server/src/config.rs")
    m = re.search(r"pub struct Config \{(.*?)\n\}", src, re.S)
    if not m:
        return set()
    keys = set()
    for line in m.group(1).splitlines():
        line = re.sub(r"#\[[^\]]*\]", " ", line)
        mm = re.match(r"\s*(?:pub\s+)?([a-z_][a-z0-9_]*)\s*:", line)
        if mm:
            keys.add(mm.group(1))
    return keys


def _route_optional(rev):
    """Optional resources the build can install (apps/sixm-server/optional/)."""
    out, rc = _git("ls-tree", "--name-only", rev,
                   "apps/sixm-server/optional/", timeout=60)
    if rc != 0 or not out:
        return set()
    return {line.strip().rstrip("/").split("/")[-1]
            for line in out.splitlines() if line.strip()}


def _route_scripts(base, target):
    """Migration helpers added or changed between the two commits."""
    out, rc = _git("diff", "--name-status", "%s..%s" % (base, target),
                   "--", "tools/", timeout=60)
    if rc != 0:
        return []
    found = []
    for line in out.splitlines():
        bits = line.split("\t")
        if len(bits) < 2:
            continue
        status, path = bits[0].strip(), bits[-1].strip()
        name = path.rsplit("/", 1)[-1]
        if status.startswith(("A", "M")) and re.match(r"^stage_.+\.py$", name):
            found.append(path)
    return sorted(found)


def _route_host_notes(rev):
    """Upstream's own '## For hosts' paragraph for the target commit."""
    src = _route_text(rev, ".github/release-notes.md")
    m = re.search(r"^## [^\n]*[Ff]or hosts[^\n]*\n(.*?)(?=^## |\Z)", src,
                  re.S | re.M)
    if not m:
        return ""
    lines = []
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line:
            continue
        line = re.sub(r"\s*\(#[0-9]+\)\s*$", "", line)
        line = re.sub(r"\*\*", "", line).lstrip("- ").strip()
        lines.append(line)
    return "\n".join(lines)[:2000]


def _upgrade_state():
    try:
        with open(UPGRADE_FILE, encoding="utf-8") as fh:
            st = json.load(fh)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _upgrade_save(st):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = UPGRADE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, indent=2)
        os.replace(tmp, UPGRADE_FILE)
    except OSError:
        pass


def upgrade_route(installed=None, target=None):
    """What moving from the installed checkout to `target` changes.

    Returns {"id", "needed", "needs_review", "from_build", "to_build",
    "dropped", "added", "optional", "scripts", "new_settings", "notes",
    "steps", "acked", "prepared"}. `needed` is False when nothing but the
    build number moved or both sides are the same commit.
    """
    installed = installed or _git("rev-parse", "--short", "HEAD")[0]
    target = target or _git("rev-parse", "--short", "origin/main")[0]
    out = {"id": "", "needed": False, "needs_review": False, "major": False,
           "installed": installed, "target": target, "from_build": None,
           "to_build": None, "dropped": [], "added": [], "optional": [],
           "scripts": [], "new_settings": [], "notes": "", "steps": [],
           "acked": False, "prepared": False}
    if not installed or not target or installed == target:
        return out
    key = "%s..%s" % (installed, target)
    now = time.time()
    hit = ROUTE_CACHE.get(key)
    if hit and now - hit[1] < ROUTE_TTL:
        cached = dict(hit[0])
        st = _upgrade_state()
        cached["acked"] = st.get("acked") == cached["id"]
        cached["prepared"] = st.get("prepared") == cached["id"]
        return cached

    out["from_build"] = _route_build(installed)
    out["to_build"] = _route_build(target)
    out["major"] = bool(out["from_build"] and out["to_build"]
                        and out["from_build"] != out["to_build"])
    old_def, new_def = _route_defaults(installed), _route_defaults(target)
    shipped = new_def | _route_tree(target)
    # a resource this instance has is dropped when the target no longer ships
    # it: from the diff, from the two default lists, or from the instance's
    # own .bundled.json (the names the game's updater manages - so nothing the
    # operator added by hand is ever named here)
    gone = ((old_def - new_def) | _route_removed_resources(installed, target)
            | _route_bundled_names())
    # a resource the release notes name as no longer shipped, and that this
    # instance still has: the diff cannot see one that was added and removed
    # inside the same range (jobs, garage and progress came and went between
    # 193 and 194), and a fresh 193 server has no .bundled.json entry for it
    live = _route_live_names()
    notes = _route_host_notes(target)
    for name in live:
        if name in shipped or name in gone or not notes:
            continue
        if re.search(r"\b%s\b" % re.escape(name), notes, re.I):
            gone.add(name)
    out["dropped"] = sorted(n for n in gone if n not in shipped)
    out["added"] = sorted(new_def - old_def)
    out["optional"] = sorted(_route_optional(target) - _route_optional(installed))
    out["scripts"] = _route_scripts(installed, target)

    known = set()
    for section, key_name, _kind, _label in CONFIG_FIELDS.values():
        known.add(key_name)
        if section:
            known.add(section)
    new_keys = _route_config_keys(target) - _route_config_keys(installed)
    out["new_settings"] = sorted(new_keys - known)
    out["notes"] = _route_host_notes(target)

    # what makes a person look before the rebuild starts: a BUILD change that
    # drops resources or needs a migration. A hop inside one build reports the
    # same things as follow-ups but never blocks the update - which is what
    # keeps automatic updates moving once the build is current
    out["needs_review"] = bool(out["major"]
                               and (out["dropped"] or out["scripts"]))
    out["needed"] = bool(out["needs_review"] or out["added"]
                         or out["optional"] or out["new_settings"]
                         or out["major"])
    digest = hashlib.sha1(("|".join([
        target, str(out["to_build"]), ",".join(out["dropped"]),
        ",".join(out["scripts"]), ",".join(out["optional"]),
        ",".join(out["new_settings"])])).encode()).hexdigest()[:12]
    out["id"] = digest

    steps = []
    for name in out["dropped"]:
        steps.append("Resource %s is no longer shipped by build %s: the folder "
                     "stays, so turn it off after the upgrade (the panel "
                     "offers that)." % (name, out["to_build"]))
    for path in out["scripts"]:
        steps.append("Run %s on the STOPPED server BEFORE the first start of "
                     "build %s - it moves the old stores into the new "
                     "resource. The panel's Prepare button stops the server, "
                     "runs it and moves the legacy folders aside."
                     % (path, out["to_build"]))
    for name in out["optional"]:
        steps.append("Optional resource %s: turn it on in the Build %s card "
                     "once the upgrade is done." % (name, out["to_build"]))
    if out["added"]:
        steps.append("New default resources: %s." % ", ".join(out["added"]))
    if out["new_settings"]:
        steps.append("New server.toml settings: %s." % ", ".join(out["new_settings"]))
    if out["major"]:
        steps.append("Build %s -> %s: players need the matching game mod."
                     % (out["from_build"], out["to_build"]))
    out["steps"] = steps

    st = _upgrade_state()
    out["acked"] = st.get("acked") == out["id"]
    out["prepared"] = st.get("prepared") == out["id"]
    ROUTE_CACHE[key] = (dict(out), now)
    return out


def route_ack(route_id):
    st = _upgrade_state()
    st["acked"] = route_id
    st["acked_at"] = int(time.time())
    _upgrade_save(st)


def route_acked(route_id):
    return _upgrade_state().get("acked") == route_id


def route_prepared(route_id):
    st = _upgrade_state()
    return st.get("prepared") == route_id


def route_prepare(route=None):
    """Do the pre-upgrade work a major release asks for.

    Stops the server, runs each stage_*.py - taken from the TARGET commit,
    because the checkout is still the old build and does not have the script -
    with the resources folder and a new backup folder beside the data, then
    moves the legacy folders out of resources/ so the new build cannot load
    them. On any failure the server is started again.
    """
    route = route or upgrade_route()
    log = []
    scripts = route.get("scripts") or []
    if not scripts:
        return True, "nothing to prepare", log
    target = route.get("target") or ""
    # the folders the migration consumes are the route's own dropped list
    names = [n for n in (route.get("dropped") or [])]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(os.path.dirname(SERVER_DATA), "legacy.backup-" + stamp)
    if os.path.exists(backup):
        backup += "-2"            # the script refuses an existing destination
    was_running = container_info()["running"]

    def fail(msg):
        if was_running:
            ok, said, err = server_start()
            log.append("server: %s" % (said if ok else err))
        return False, msg, log

    if was_running:
        ok, said, err = server_stop()
        log.append("server: %s" % (said if ok else err))
        if not ok:
            return False, "could not stop the server: %s" % err, log
    else:
        log.append("server: already stopped")

    stage_dir = os.path.join(DATA_DIR, "stage")
    for path in scripts:
        body = _route_text(target, path)
        if not body:
            return fail("no %s at %s" % (path, target or "the target commit"))
        try:
            os.makedirs(stage_dir, exist_ok=True)
            script = os.path.join(stage_dir, path.rsplit("/", 1)[-1])
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(body)
        except OSError as exc:
            return fail("could not write %s: %s" % (path, exc))
        args = [sys.executable, script, os.path.join(SERVER_DATA, "resources"),
                backup]
        for name in names:
            store = os.path.join(SERVER_DATA, "resources", name, "store.json")
            if not os.path.isfile(store):
                args += ["--empty", name]
                log.append("%s has no store.json - passed --empty %s"
                           % (name, name))
        try:
            done = subprocess.run(args, capture_output=True, text=True,
                                  timeout=600)
        except Exception as exc:
            return fail("%s could not run: %s" % (path, exc))
        for line in (done.stdout or "").splitlines():
            log.append("%s: %s" % (path.rsplit("/", 1)[-1], line.strip()))
        if done.returncode != 0:
            for line in (done.stderr or "").splitlines()[-3:]:
                log.append(line.strip())
            return fail("%s exited %d" % (path, done.returncode))
        log.append("%s: staged the old stores into %s"
                   % (path.rsplit("/", 1)[-1], backup))

    for name in names:
        src = os.path.join(SERVER_DATA, "resources", name)
        if not os.path.isdir(src):
            continue
        try:
            shutil.move(src, os.path.join(backup, "resources-" + name))
            log.append("moved resources/%s out of the way to %s"
                       % (name, backup))
        except OSError as exc:
            return fail("could not move resources/%s aside: %s" % (name, exc))

    # what the script and the moves wrote belongs to root: hand it back
    try:
        st_own = os.stat(os.path.join(SERVER_DATA, "server.toml"))
        owner = (st_own.st_uid, st_own.st_gid)
    except OSError:
        owner = (10001, 10001)
    subprocess.run(["chown", "-R", "%d:%d" % owner, backup],
                   capture_output=True, timeout=120)
    subprocess.run(["chown", "-R", "%d:%d" % owner,
                    os.path.join(SERVER_DATA, "resources")],
                   capture_output=True, timeout=120)

    if was_running:
        ok, said, err = server_start()
        log.append("server: %s" % (said if ok else err))
        if not ok:
            return False, "prepared, but the server did not start: %s" % err, log
    st = _upgrade_state()
    st["prepared"] = route["id"]
    st["prepared_at"] = int(time.time())
    st["backup"] = backup
    _upgrade_save(st)
    record_activity("upgrade prepare", [route["id"]], True,
                    "ran %s, backup %s" % (", ".join(scripts), backup))
    return True, ("prepared build %s: %s -> backup %s"
                  % (route.get("to_build"), ", ".join(scripts), backup)), log


def resource_autostart(name):
    """Is a resource switched on? Its own resource.toml says, as the list does."""
    try:
        with open(os.path.join(RESOURCES_DIR, name, "resource.toml"),
                  encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return False
    auto = toml_get(text, None, "autostart")
    return (auto or "true").strip().lower() != "false"


def upgrade_after():
    """What a finished upgrade still asks for, for the panel's follow-up card.

    Filtered to what is actually left to do: a resource that is already gone
    (the migration moved it aside) is not offered again, a migration that ran
    before the rebuild is not reported as skipped, and a resource that is
    already switched off is not named - the card says the new build started it,
    and one whose autostart is off was not started by the new build either (the
    folder stays, but there is nothing to turn off)."""
    st = _upgrade_state()
    after = dict(st.get("after") or {})
    if not after:
        return {}
    handled = list(after.get("handled") or [])
    live = _route_live_names()
    after["dropped"] = [n for n in (after.get("dropped") or [])
                        if n in live and resource_autostart(n)]
    if st.get("prepared") == after.get("id") and "staged" not in handled:
        handled.append("staged")
    after["handled"] = handled
    return after


def start_update(auto=False):
    """Run update.sh in the background, recording its output."""
    with _update_lock:
        if UPDATE["running"]:
            return False, "an update is already running"
        if UPDATE["checking"]:
            return False, "still checking - try again in a moment"
        UPDATE["running"] = True
        UPDATE["auto"] = bool(auto)
        UPDATE["ok"] = None
        UPDATE["started_at"] = time.time()
        UPDATE["finished_at"] = 0
    with _log_lock:
        UPDATE["log"] = []
    # remember the route this run was agreed to, so the follow-up card can
    # name the resources the new build no longer ships
    try:
        route = upgrade_route()
        st = _upgrade_state()
        st["pending"] = {
            "id": route.get("id"), "to_build": route.get("to_build"),
            "dropped": route.get("dropped"), "scripts": route.get("scripts"),
            "started_at": int(time.time()), "auto": bool(auto)}
        _upgrade_save(st)
    except Exception:
        pass
    threading.Thread(target=_run_update, daemon=True).start()
    return True, ""


def _run_update():
    def add(line):
        with _log_lock:
            UPDATE["log"].append(line.rstrip("\n"))

    add("starting update (%s)" % time.strftime("%H:%M:%S"))
    rc = 1
    try:
        proc = subprocess.Popen([UPDATE_SCRIPT], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in proc.stdout:
            add(line)
        rc = proc.wait()
    except Exception as exc:
        add("update could not run: %s" % exc)

    add("finished, exit %d (%s)" % (rc, time.strftime("%H:%M:%S")))
    if rc == 0:
        try:
            st = _upgrade_state()
            pend = st.pop("pending", None)
            if pend:
                st["after"] = dict(pend, finished_at=int(time.time()),
                                   handled=[])
                _upgrade_save(st)
        except Exception:
            pass
    with _update_lock:
        UPDATE["ok"] = (rc == 0)
        UPDATE["running"] = False
        UPDATE["finished_at"] = time.time()
        was_auto = UPDATE["auto"]
    record_activity("automatic update" if was_auto else "update", [],
                    rc == 0,
                    "update.sh exit %d (%s)" % (rc, time.strftime("%H:%M:%S")))
    if was_auto:
        _autoupdate_record(result="%s automatic update %s" % (
            time.strftime("%H:%M"), "finished" if rc == 0
            else "failed (exit %d)" % rc))
    # Refresh the comparison so the panel shows the new versions.
    start_check()


# -------------------------------------------------------- dashboard update ---
#
# The panel is itself a git checkout - this file's directory - so updating it is
# pulling its repository and starting the panel again. Nothing else: the game
# server keeps running in its container, no player is dropped. Each instance
# has its own clone, so each updates itself from its own panel.
#
# Two things decide how the restart is done:
#
#   * the process that has to die for the new code to load cannot be the one
#     that waits for it, so the restart is a small detached script;
#   * the start script decides "already running" with `pgrep -f` on this
#     checkout's own paths, so the helper's command line must not contain the
#     dashboard's path either - it is started as `bash <helper>` and the paths
#     live inside the file, not on the command line (a command line that
#     matched the guard would make the script think the panel had started).
#
# The outcome of the last update is kept in DATA_DIR/dashboard-update.json,
# because the update restarts the process that would otherwise remember it.

DASH_STATE_FILE = os.path.join(DATA_DIR, "dashboard-update.json")
DASH_CHECK_TTL = 300                    # seconds between automatic checks
DASH_UPDATE = {
    "checking": False,
    "checked_at": 0,
    "installed_commit": "",
    "latest_commit": "",
    "behind": None,                     # commits to pull
    "ahead": None,                      # local commits not on origin/main
    "dirty": False,                     # uncommitted changes to tracked files
    "error": "",
    "available": False,
    "running": False,
    "started_at": 0,
    "finished_at": 0,
    "ok": None,
    "log": [],
}
_dash_lock = threading.Lock()
_dash_log_lock = threading.Lock()


def dash_start_script():
    """This instance's start script, or "".

    SIXM_DASH_START wins. Then the instance root's own copy (a symlink to
    deploy/dash-start.sh on a normal install, which is what cron runs), and
    last the deploy/ one shipped in the repository. All three are the same
    script; its pgrep guards are this checkout's own script paths, so it only
    ever finds its own two processes when several instances share a host.
    """
    for path in (cfg("SIXM_DASH_START", ""),
                 os.path.join(APP, "dash-start.sh"),
                 os.path.join(BASE_DIR, "deploy", "dash-start.sh"),
                 os.path.join(os.path.dirname(BASE_DIR), "dash-start.sh")):
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return ""


def _dash_git(*args, timeout=60):
    """git in the dashboard's own checkout. (output, returncode)."""
    try:
        out = subprocess.run(["git", "-C", BASE_DIR, *args],
                             capture_output=True, text=True, timeout=timeout,
                             env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        return ((out.stdout.strip() or out.stderr.strip()), out.returncode)
    except Exception as exc:
        return str(exc), 1


def dash_read_state():
    """The outcome of the last dashboard update ({} if there is none)."""
    try:
        with open(DASH_STATE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _dash_write_state(data):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = DASH_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, DASH_STATE_FILE)
    except OSError:
        pass


def _dash_check():
    """Compare HEAD with origin/main. Never raises; the caller set checking."""
    try:
        installed, rc1 = _dash_git("rev-parse", "--short", "HEAD")
        fetched, rcf = _dash_git("fetch", "--quiet", "origin", "main", timeout=60)
        latest, rc2 = _dash_git("rev-parse", "--short", "origin/main")
        behind = ahead = None
        dirty = False
        error = ""
        if rcf != 0:
            error = "could not reach the dashboard repository: %s" % (
                fetched or "git fetch failed")
        elif rc2 != 0 or not latest:
            error = "no origin/main in this checkout"
        else:
            b, rcb = _dash_git("rev-list", "--count", "HEAD..origin/main")
            a, rca = _dash_git("rev-list", "--count", "origin/main..HEAD")
            behind = int(b) if rcb == 0 and b.isdigit() else None
            ahead = int(a) if rca == 0 and a.isdigit() else None
            st, _ = _dash_git("status", "--porcelain", "--untracked-files=no")
            dirty = bool(st)
        with _dash_lock:
            DASH_UPDATE["installed_commit"] = installed if rc1 == 0 else ""
            DASH_UPDATE["latest_commit"] = latest if rc2 == 0 else ""
            DASH_UPDATE["behind"] = behind
            DASH_UPDATE["ahead"] = ahead
            DASH_UPDATE["dirty"] = dirty
            DASH_UPDATE["error"] = error
            DASH_UPDATE["available"] = bool(behind and not error)
            DASH_UPDATE["checked_at"] = time.time()
    except Exception as exc:
        with _dash_lock:
            DASH_UPDATE["error"] = "check failed: %s" % exc
    finally:
        with _dash_lock:
            DASH_UPDATE["checking"] = False


def start_dash_check(force=False):
    """Ask for a fresh comparison. A plain call is rate-limited by the TTL."""
    with _dash_lock:
        if DASH_UPDATE["checking"] or DASH_UPDATE["running"]:
            return False
        if not force and DASH_UPDATE["checked_at"] and \
                time.time() - DASH_UPDATE["checked_at"] < DASH_CHECK_TTL:
            return False
        DASH_UPDATE["checking"] = True
    threading.Thread(target=_dash_check, daemon=True).start()
    return True


def dash_update_status():
    with _dash_lock:
        snap = {k: v for k, v in DASH_UPDATE.items() if k != "log"}
        with _dash_log_lock:
            snap["log_count"] = len(DASH_UPDATE["log"])
    if not snap["installed_commit"]:
        out, rc = _dash_git("rev-parse", "--short", "HEAD")
        if rc == 0:
            snap["installed_commit"] = out
    snap["last"] = dash_read_state()
    snap["script"] = dash_start_script()
    return snap


def dash_update_log(since=0):
    with _dash_log_lock:
        lines = DASH_UPDATE["log"][since:]
        total = len(DASH_UPDATE["log"])
    with _dash_lock:
        return {"lines": lines, "next": total, "running": DASH_UPDATE["running"],
                "ok": DASH_UPDATE["ok"],
                "finished_at": DASH_UPDATE["finished_at"]}


def _dash_write_helper(before, after, script):
    """Write the detached restart script. Returns (path, error)."""
    python = shutil.which("python3") or "/usr/bin/python3"
    dash_py = os.path.join(BASE_DIR, "sixm_dash.py")
    log = os.path.join(APP, "dash.log")
    lines = ["#!/bin/bash",
             "# Written by sixm_dash.py: restart this dashboard on the code it just pulled.",
             "sleep 2",
             "kill -TERM %d 2>/dev/null" % os.getpid(),
             "i=0",
             "while kill -0 %d 2>/dev/null && [ $i -lt 50 ]; do sleep 0.2; i=$((i+1)); done"
             % os.getpid(),
             "kill -KILL %d 2>/dev/null" % os.getpid(),
             "printf '%%s dashboard update: restarting on %s\\n' \"$(date -Is)\" >> %s"
             % (after, shlex.quote(log))]
    if script:
        # the instance's own start script: the documented way to start the two
        # processes, and its guards are scoped to this instance
        lines.append("exec %s" % shlex.quote(script))
    else:
        lines.append("exec setsid nohup %s %s >> %s 2>&1 < /dev/null"
                     % (shlex.quote(python), shlex.quote(dash_py), shlex.quote(log)))
    path = os.path.join(DATA_DIR, "dash-restart.sh")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(path, 0o700)
    except OSError as exc:
        return "", "could not write the restart helper: %s" % exc
    return path, ""


def _dash_spawn_restart(before, after, script):
    path, error = _dash_write_helper(before, after, script)
    if error:
        return error
    try:
        subprocess.Popen(["/bin/bash", path], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError as exc:
        return "could not start the restart helper: %s" % exc
    return ""


def start_dash_update():
    """Pull the dashboard repository and restart the panel. (ok, error)."""
    with _dash_lock:
        if DASH_UPDATE["running"]:
            return False, "a dashboard update is already running"
        if DASH_UPDATE["checking"]:
            return False, "still checking - try again in a moment"
        DASH_UPDATE["running"] = True
        DASH_UPDATE["ok"] = None
        DASH_UPDATE["started_at"] = time.time()
        DASH_UPDATE["finished_at"] = 0
        DASH_UPDATE["error"] = ""
    with _dash_log_lock:
        DASH_UPDATE["log"] = []

    def add(line):
        with _dash_log_lock:
            DASH_UPDATE["log"].append(str(line).rstrip("\n"))

    def fail(message):
        add("failed: %s" % message)
        with _dash_lock:
            DASH_UPDATE["ok"] = False
            DASH_UPDATE["running"] = False
            DASH_UPDATE["finished_at"] = time.time()
            DASH_UPDATE["error"] = message
        return False, message

    add("starting dashboard update (%s)" % time.strftime("%H:%M:%S"))
    before, rc = _dash_git("rev-parse", "--short", "HEAD")
    if rc != 0:
        return fail("not a git checkout: %s" % before)
    add("installed: %s" % before)

    # Pulling the files does not change the code already loaded in this process,
    # and it means a failure is reported here instead of after a restart.
    out, rc = _dash_git("fetch", "--quiet", "origin", "main", timeout=90)
    if rc != 0:
        return fail("git fetch failed: %s" % (out or "no detail"))
    dirty, _ = _dash_git("status", "--porcelain", "--untracked-files=no")
    if dirty:
        return fail("the checkout has uncommitted changes - commit or revert "
                    "them before updating")
    out, rc = _dash_git("merge", "--ff-only", "origin/main", timeout=90)
    if out:
        add(out)
    if rc != 0:
        return fail("could not fast-forward to origin/main: %s" % (out or "diverged"))
    after, rc = _dash_git("rev-parse", "--short", "HEAD")
    add("now at %s" % after)

    if after == before:
        add("already up to date - nothing to restart")
        _dash_write_state({"at": int(time.time()), "ok": True, "from": before,
                           "to": after, "note": "already up to date"})
        with _dash_lock:
            DASH_UPDATE["ok"] = True
            DASH_UPDATE["running"] = False
            DASH_UPDATE["finished_at"] = time.time()
            DASH_UPDATE["installed_commit"] = after
        return True, ""

    script = dash_start_script()
    error = _dash_spawn_restart(before, after, script)
    if error:
        # the files were pulled but the old code is still what runs: say so
        return fail(error)
    add("restarting the panel with %s" % (script or "python3"))
    _dash_write_state({"at": int(time.time()), "ok": True, "from": before,
                       "to": after, "note": "restarted"})
    return True, ""


# ------------------------------------------------------ automatic updates ---
#
# A schedule, in the server's local time. Kept in DATA_DIR/autoupdate.json so it
# survives a restart of the dashboard. The run itself is the same update.sh the
# Update button runs - there is no second code path to go wrong.

AUTOUPDATE_FILE = os.path.join(DATA_DIR, "autoupdate.json")
# Two ways to run, never both at once - `mode` says which one is in use. The
# mode that is not selected keeps its stored values but is never looked at.
AUTO_MODES = ("schedule", "interval")
AUTO_INTERVAL_MIN = 1                 # hours
AUTO_INTERVAL_MAX = 168               # a week
DEFAULT_AUTOUPDATE = {
    "enabled": False,
    "mode": "schedule",               # "schedule" (time + days) or "interval"
    "time": "04:00",                  # local time, 24 hour     (schedule)
    "days": [0, 1, 2, 3, 4, 5, 6],    # Monday=0 .. Sunday=6    (schedule)
    "interval_hours": 6,              # hours between attempts  (interval)
    "only_when_empty": True,          # skip while players are connected
    "last_attempt_day": "",           # "YYYY-MM-DD" - one attempt a day
    "last_attempt_at": 0,             # unix time of the last attempt (interval)
    "last_result": "",                # what happened, for the panel
    "retry_after": 0,                 # unix time before which a failed try waits
}
_autoupdate_lock = threading.Lock()


def _valid_hhmm(text):
    m = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", str(text or "").strip())
    return "%02d:%s" % (int(m.group(1)), m.group(2)) if m else None


def _valid_interval(text):
    """Hours between attempts as a number, or None if it is not one."""
    try:
        hours = float(str(text).strip())
    except (TypeError, ValueError):
        return None
    if hours != hours:                      # NaN
        return None
    if hours < AUTO_INTERVAL_MIN or hours > AUTO_INTERVAL_MAX:
        return None
    return int(hours) if hours == int(hours) else round(hours, 1)


def interval_seconds(cfg):
    """How long mode "interval" waits between attempts."""
    hours = _valid_interval(cfg.get("interval_hours"))
    if hours is None:
        hours = DEFAULT_AUTOUPDATE["interval_hours"]
    return int(round(hours * 3600))


def load_autoupdate():
    """The schedule with defaults filled in, never raises."""
    out = dict(DEFAULT_AUTOUPDATE)
    out["days"] = list(DEFAULT_AUTOUPDATE["days"])
    try:
        with open(AUTOUPDATE_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        return out
    if not isinstance(stored, dict):
        return out
    if isinstance(stored.get("enabled"), bool):
        out["enabled"] = stored["enabled"]
    when = _valid_hhmm(stored.get("time"))
    if when:
        out["time"] = when
    days = stored.get("days")
    if isinstance(days, list):
        clean = sorted({d for d in days if isinstance(d, int) and 0 <= d <= 6})
        if clean:
            out["days"] = clean
    if stored.get("mode") in AUTO_MODES:
        out["mode"] = stored["mode"]
    hours = _valid_interval(stored.get("interval_hours"))
    if hours is not None:
        out["interval_hours"] = hours
    for key in ("only_when_empty",):
        if isinstance(stored.get(key), bool):
            out[key] = stored[key]
    for key in ("last_attempt_day", "last_result"):
        if isinstance(stored.get(key), str):
            out[key] = stored[key]
    if isinstance(stored.get("last_attempt_at"), (int, float)):
        out["last_attempt_at"] = int(stored["last_attempt_at"])
    if isinstance(stored.get("retry_after"), (int, float)):
        out["retry_after"] = int(stored["retry_after"])
    return out


def _write_autoupdate(cfg):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = AUTOUPDATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        os.replace(tmp, AUTOUPDATE_FILE)
    except OSError as exc:
        return "could not write %s: %s" % (AUTOUPDATE_FILE, exc)
    return ""


def save_autoupdate(enabled=None, time_of_day=None, days=None,
                    only_when_empty=None, mode=None, interval_hours=None,
                    now=None):
    """Change the schedule. None leaves a field as it was. (ok, error).

    `mode` chooses which schedule is in use - "schedule" (a time of day on
    chosen days) or "interval" (every N hours). Only the chosen one is ever
    read; the other keeps its stored values, so switching back does not mean
    typing it all again. The panel sends only the chosen group.
    """
    now = now if now is not None else time.time()
    with _autoupdate_lock:
        cfg = load_autoupdate()
        was_enabled = cfg["enabled"]
        was_mode = cfg["mode"]
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if mode is not None:
            if mode not in AUTO_MODES:
                return False, ("mode must be one of %s (got %r)"
                               % (", ".join(AUTO_MODES), str(mode)))
            cfg["mode"] = mode
        if interval_hours is not None:
            hours = _valid_interval(interval_hours)
            if hours is None:
                return False, ("every must be %d to %d hours (got %r)"
                               % (AUTO_INTERVAL_MIN, AUTO_INTERVAL_MAX,
                                  str(interval_hours)))
            cfg["interval_hours"] = hours
        if time_of_day is not None:
            when = _valid_hhmm(time_of_day)
            if not when:
                return False, ("time must be HH:MM, 24 hour (got %r)"
                               % str(time_of_day))
            cfg["time"] = when
        if days is not None:
            if not isinstance(days, list):
                return False, "days must be a list of weekday numbers"
            clean = []
            for d in days:
                try:
                    n = int(d)
                except (TypeError, ValueError):
                    continue
                if 0 <= n <= 6 and n not in clean:
                    clean.append(n)
            if not clean:
                return False, "pick at least one day"
            cfg["days"] = sorted(clean)
        if only_when_empty is not None:
            cfg["only_when_empty"] = bool(only_when_empty)

        # turning it on - or switching to the other way of running - starts
        # the count from now: nothing fires the moment the box is ticked
        switched = cfg["mode"] != was_mode
        if switched:
            cfg["retry_after"] = 0
        if cfg["enabled"] and (not was_enabled or switched):
            lt = time.localtime(now)
            if cfg["mode"] == "interval":
                cfg["last_attempt_at"] = int(now)
                cfg["last_result"] = ("every %s hours, next %s"
                                      % (cfg["interval_hours"],
                                         time.strftime("%Y-%m-%d %H:%M",
                                                       time.localtime(
                                                           now + interval_seconds(cfg)))))
            else:
                hh, mm = (int(x) for x in cfg["time"].split(":"))
                today = time.strftime("%Y-%m-%d", lt)
                if (lt.tm_wday in cfg["days"]
                        and (lt.tm_hour, lt.tm_min) >= (hh, mm)
                        and cfg["last_attempt_day"] != today):
                    cfg["last_attempt_day"] = today
                    cfg["last_result"] = ("enabled at %s - today's slot had "
                                          "already passed"
                                          % time.strftime("%H:%M", lt))
        if not cfg["enabled"]:
            cfg["retry_after"] = 0
        error = _write_autoupdate(cfg)
        return (not error), error


def _next_run(cfg, now=None):
    """The next time the schedule fires, as a unix timestamp (None if off)."""
    if not cfg["enabled"]:
        return None
    now = now if now is not None else time.time()
    if cfg.get("mode") == "interval":
        last = cfg.get("last_attempt_at") or 0
        due = last + interval_seconds(cfg) if last else now
        # a backoff from a failed try holds it back too
        return int(max(due, cfg.get("retry_after") or 0))
    if not cfg["days"]:
        return None
    hh, mm = (int(x) for x in cfg["time"].split(":"))
    base = datetime.fromtimestamp(now)
    for offset in range(0, 9):
        day = (base + timedelta(days=offset)).date()
        if day.weekday() not in cfg["days"]:
            continue
        candidate = datetime(day.year, day.month, day.day, hh, mm)
        ts = candidate.timestamp()
        if ts > now:
            return int(ts)
    return None


def auto_update_due(cfg=None, now=None):
    """Is the schedule asking for an attempt right now?"""
    cfg = cfg if cfg is not None else load_autoupdate()
    now = now if now is not None else time.time()
    if not cfg["enabled"]:
        return False
    if now < (cfg.get("retry_after") or 0):
        return False
    if cfg.get("mode") == "interval":
        last = cfg.get("last_attempt_at") or 0
        return not last or now >= last + interval_seconds(cfg)
    if not cfg["days"]:
        return False
    lt = time.localtime(now)
    if lt.tm_wday not in cfg["days"]:
        return False
    hh, mm = (int(x) for x in cfg["time"].split(":"))
    if (lt.tm_hour, lt.tm_min) < (hh, mm):
        return False
    if cfg.get("last_attempt_day") == time.strftime("%Y-%m-%d", lt):
        return False
    return True


def _autoupdate_record(day=None, at=None, result=None, retry_after=None):
    """Write one scheduler outcome back to the schedule file."""
    with _autoupdate_lock:
        cfg = load_autoupdate()
        if day is not None:
            cfg["last_attempt_day"] = day
        if at is not None:
            cfg["last_attempt_at"] = int(at)
        if result is not None:
            cfg["last_result"] = result
        if retry_after is not None:
            cfg["retry_after"] = int(retry_after)
        return _write_autoupdate(cfg)


def autoupdate_status():
    cfg = load_autoupdate()
    nxt = _next_run(cfg)
    out = dict(cfg)
    out["next_run"] = nxt
    out["now"] = int(time.time())
    out["script"] = UPDATE_SCRIPT
    out["script_ok"] = os.path.isfile(UPDATE_SCRIPT)
    return out


def auto_update_tick(now=None):
    """One pass of the scheduler. Returns a word saying what happened."""
    now = now if now is not None else time.time()
    cfg = load_autoupdate()
    # one release held by hand must not be dragged forward by a schedule; the
    # channels (release, development) are updated just like the button does
    if version_channel() == "tag":
        note = "pinned to %s - no automatic update" % read_pin()
        if cfg.get("last_result") != note:
            _autoupdate_record(result=note)
        return "pinned"
    if not auto_update_due(cfg, now):
        return "not due"
    with _update_lock:
        if UPDATE["running"] or UPDATE["checking"]:
            return "busy"
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    clock = time.strftime("%H:%M", lt)

    # which field says "this attempt is spent": the day for the clock
    # schedule, a timestamp for the interval one
    def mark(**kw):
        if cfg.get("mode") == "interval":
            kw["at"] = now
        else:
            kw["day"] = today
        return _autoupdate_record(**kw)

    if not os.path.isfile(UPDATE_SCRIPT):
        mark(result="%s no update script at %s" % (clock, UPDATE_SCRIPT))
        return "no script"

    if cfg["only_when_empty"]:
        count = len(players_now(container_info()))
        if count:
            # leave the day unmarked: this still happens when the last player
            # leaves, until midnight
            note = "postponed: %d player%s connected" % (count,
                                                         "" if count == 1 else "s")
            if cfg.get("last_result") != note:
                _autoupdate_record(result=note)
            return "postponed"

    # Check first: there is nothing to rebuild when upstream has not moved.
    with _update_lock:
        if UPDATE["running"] or UPDATE["checking"]:
            return "busy"
        UPDATE["checking"] = True
    _do_check()
    if UPDATE["error"]:
        mark(result="%s check failed: %s" % (clock, UPDATE["error"]),
             retry_after=now + 1800)
        return "check failed"
    if not UPDATE["available"]:
        mark(result="%s checked: already up to date" % clock)
        return "up to date"

    # a release that drops resources or needs a migration script waits for a
    # person: an automatic run would rebuild the server into a half-migrated
    # state, which is what took instance 1's old XP on 194
    route = upgrade_route(UPDATE.get("installed_commit") or "",
                          UPDATE.get("latest_commit") or "")
    if route.get("needs_review") and not route.get("prepared"):
        bits = []
        if route.get("dropped"):
            bits.append("drops %s" % ", ".join(route["dropped"]))
        if route.get("scripts"):
            bits.append("needs %s" % ", ".join(
                p.rsplit("/", 1)[-1] for p in route["scripts"]))
        note = "%s held for review (build %s): %s" % (
            clock, route.get("to_build"), "; ".join(bits) or "see the panel")
        mark(result=note)
        return "held"

    ok, error = start_update(auto=True)
    if not ok:
        mark(result="%s could not start: %s" % (clock, error),
             retry_after=now + 600)
        return "could not start"
    mark(result="%s automatic update started" % clock)
    return "started"


# ------------------------------------------------------ daily restarts ---
#
# A daily restart schedule, separate from the automatic update one: a list of
# times (server local clock), announced in game ahead of time, then the stock
# `restart` command which warns players for 30 seconds and stops cleanly.

RESTARTS_FILE = os.path.join(DATA_DIR, "restarts.json")
RESTART_MAX_TIMES = 12
# seconds before the restart at which an in-game message goes out
RESTART_WARNS = (1800, 900, 600, 300, 120, 60)
DEFAULT_RESTARTS = {
    "enabled": False,
    "times": [],
    "warn": True,
    "last_result": "",
    "fired": {},                  # "04:00" -> "2026-12-15", one a day each
}
_restarts_lock = threading.Lock()
_restart_warned = set()           # (date, time, mark) - memory only


def _restarts_write(cfg):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = RESTARTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
        os.replace(tmp, RESTARTS_FILE)
    except OSError as exc:
        return "could not write %s: %s" % (RESTARTS_FILE, exc)
    return ""


def load_restarts():
    """The restart schedule, defaults filled in, never raises."""
    out = dict(DEFAULT_RESTARTS)
    out["times"] = []
    out["fired"] = {}
    try:
        with open(RESTARTS_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        return out
    if not isinstance(stored, dict):
        return out
    if isinstance(stored.get("enabled"), bool):
        out["enabled"] = stored["enabled"]
    if isinstance(stored.get("warn"), bool):
        out["warn"] = stored["warn"]
    times = stored.get("times")
    if isinstance(times, list):
        clean = []
        for t in times:
            w = _valid_hhmm(t)
            if w and w not in clean:
                clean.append(w)
        out["times"] = sorted(clean)[:RESTART_MAX_TIMES]
    fired = stored.get("fired")
    if isinstance(fired, dict):
        out["fired"] = {str(k): str(v) for k, v in fired.items()}
    if isinstance(stored.get("last_result"), str):
        out["last_result"] = stored["last_result"]
    return out


def save_restarts(enabled=None, times=None, warn=None):
    """Change the schedule. None leaves a field as it was. (ok, error)."""
    with _restarts_lock:
        cfg = load_restarts()
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if warn is not None:
            cfg["warn"] = bool(warn)
        if times is not None:
            if isinstance(times, str):
                times = [t for t in re.split(r"[,\s]+", times) if t]
            if not isinstance(times, list):
                return False, "times must be a list of HH:MM"
            clean = []
            for t in times:
                w = _valid_hhmm(t)
                if not w:
                    return False, ("%r is not a time (use HH:MM, 24 hour)" % t)
                if w not in clean:
                    clean.append(w)
            if len(clean) > RESTART_MAX_TIMES:
                return False, ("at most %d times a day" % RESTART_MAX_TIMES)
            cfg["times"] = sorted(clean)
        if cfg["enabled"] and not cfg["times"]:
            return False, "add at least one time before turning it on"
        error = _restarts_write(cfg)
        return (not error), error


def _restart_at(time_text, now):
    """Today's epoch for a HH:MM, local time, or None if it has passed."""
    hh, mm = (int(x) for x in time_text.split(":"))
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0,
                        lt.tm_wday, lt.tm_yday, -1))


def restarts_next(cfg=None, now=None):
    """The next restart time as an epoch, or None."""
    cfg = cfg if cfg is not None else load_restarts()
    now = now if now is not None else time.time()
    if not cfg["enabled"] or not cfg["times"]:
        return None
    best = None
    for t in cfg["times"]:
        for day in (0, 1):
            ts = _restart_at(t, now + day * 86400)
            if ts > now and (best is None or ts < best):
                best = ts
    return int(best) if best else None


def _warn_text(seconds):
    if seconds >= 60:
        minutes = seconds // 60
        return "Server restarting in %d minute%s" % (minutes,
                                                     "" if minutes == 1 else "s")
    return "Server restarting in %d seconds" % seconds


def restarts_tick(now=None):
    """One pass: announce upcoming restarts and fire when the time comes."""
    now = now if now is not None else time.time()
    cfg = load_restarts()
    if not cfg["enabled"] or not cfg["times"]:
        return "off"
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    for t in cfg["times"]:
        if cfg["fired"].get(t) == today:
            continue
        ts = _restart_at(t, now)
        delta = ts - now                      # seconds until it is due
        if -120 <= delta <= 0:
            # due: the stock restart warns players for 30 s and stops cleanly
            reply = console_ask("restart", timeout=10)
            with _restarts_lock:
                c = load_restarts()
                c["fired"][t] = today
                c["last_result"] = "%s daily restart sent%s" % (
                    t, "" if reply is not None else " (no console reply)")
                _restarts_write(c)
            return "fired %s" % t
        if not cfg["warn"] or delta <= 0:
            continue
        for mark in sorted(RESTART_WARNS):
            if delta <= mark and (today, t, mark) not in _restart_warned:
                _restart_warned.add((today, t, mark))
                console_ask("announce " + _warn_text(mark), timeout=10)
                break
    return "not due"


def restarts_status():
    cfg = load_restarts()
    nxt = restarts_next(cfg)
    out = dict(cfg)
    out["next"] = nxt
    out["now"] = int(time.time())
    return out


def autoupdate_loop():
    """The scheduler thread. One pass every 20 s is plenty."""
    time.sleep(20)                 # let the poller read the console first
    while True:
        try:
            what = auto_update_tick()
            if what not in ("not due", "postponed", "pinned"):
                print("auto-update: %s" % what, flush=True)
            did = restarts_tick()
            if did not in ("off", "not due"):
                print("daily restart: %s" % did, flush=True)
            bk = backups_tick()
            if bk not in ("off", "not due", "done today"):
                print("daily backup: %s" % bk, flush=True)
            wd = watchdog_tick()
            if wd not in ("off", "ok", "starting", "stopped", "gave up"):
                print("watchdog: %s" % wd, flush=True)
            dv = dev_check_tick()
            if dv not in ("off", "not due", "ok"):
                print("dev feed: %s" % dv, flush=True)
            nc = name_credit_tick()
            if nc:
                print("name credit: %s" % nc, flush=True)
        except Exception as exc:            # never let this thread die
            print("scheduler: %s" % exc, flush=True)
        time.sleep(20)


# ------------------------------------------------------------- developers ---
#
# A resource-development feed. Point the panel at a git repository and pick a
# branch; "Pull" copies the resource folders out of that checkout into the
# server's resources folder, so pushing to the repository is the whole
# workflow - nothing to upload by hand.
#
# Off unless the .env says SIXM_DEV=yes: without it the Developers tab and
# these endpoints do not exist.

DEV_STATE_FILE = os.path.join(DATA_DIR, "dev.json")
DEV_CLONE_DIR = os.path.join(DATA_DIR, "dev-src")
DEV_CHECK_TTL = 600                    # seconds between automatic checks
DEV_DEFAULT = {
    "repo": "",             # https://github.com/you/fastermp-resources.git
    "branch": "",           # "" - use the repository's own default branch
    "subdir": "",           # where the resource folders are in the repo ("" = root)
    "token": "",            # optional, for a private repo. never sent back out
    "installed": [],        # the resource folders this feed has put in resources/
    "last_sha": "",         # the commit last copied out
    "last_pull_at": 0,
    "last_check": 0,
    "last_result": "",
    "remote_sha": "",
    "behind": None,         # commits on the remote that have not been copied
    "error": "",
}
DEV = dict(DEV_DEFAULT)
_dev_lock = threading.Lock()


def dev_mode():
    """True when this instance offers the Developers tab: SIXM_DEV in the .env."""
    load_credentials()          # re-reads the .env when its mtime changed
    value = str(cfg("SIXM_DEV", "")).strip().lower()
    return value in ("1", "yes", "true", "on")


# SIXM_HOSTING=yes: this instance is one a host runs for somebody else. The
# host pins the panel version and takes the snapshots, so the Dashboard
# updates card and the Backups card are not shown and their endpoints answer
# 404. The daily snapshot itself keeps running: backups_tick() reads
# data/backups.json, and that file is the host's schedule (the instance panel
# writes it) - hiding the card does not stop a snapshot being taken.
def hosting_mode():
    """True when a host runs this dashboard: SIXM_HOSTING (or HOSTING) in .env."""
    load_credentials()          # re-reads the .env when its mtime changed
    value = str(cfg("SIXM_HOSTING", "") or cfg("HOSTING", "")).strip().lower()
    return value in ("1", "yes", "true", "on")


# With SIXM_DEV=yes the public page has to say who this runs on: the server
# name a visitor reads always ends with this, whatever server.toml holds. With
# the flag off nothing is added and the name is the operator's own.
DEV_CREDIT = " - Powered by VC1Hosting.com"


def public_server_name(name=None):
    """The server name with the VC1Hosting credit on it, when SIXM_DEV=yes.

    The game advertises the name in server.toml and reads it at boot, so the
    credit has to sit in the file (`[list] name`) for players to see it - the
    public page alone is not enough. name_credit_tick() keeps that in step.
    The operator's own name is the same string with DEV_CREDIT taken off
    (bare_server_name), which is what the panel shows and saves."""
    if name is None:
        name = read_toml_name()[0]
    name = (name or "").strip() or "FasterMP server"
    if dev_mode() and not name.endswith(DEV_CREDIT):
        return name + DEV_CREDIT
    return name


def bare_server_name(name=None):
    """The operator's own name: the file's name with the credit taken off.

    The panel shows and saves this, so the credit never has to be typed and can
    never end up on the end twice."""
    if name is None:
        name = read_toml_name()[0]
    name = (name or "").strip()
    if name.endswith(DEV_CREDIT):
        name = name[:-len(DEV_CREDIT)].rstrip()
    return name


def dev_load():
    """Read data/dev.json into DEV, defaults filled in. Never raises."""
    out = dict(DEV_DEFAULT)
    out["installed"] = []
    try:
        with open(DEV_STATE_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except (OSError, ValueError):
        stored = {}
    if isinstance(stored, dict):
        for key in ("repo", "branch", "subdir", "token", "last_sha",
                    "last_result", "remote_sha", "error"):
            if isinstance(stored.get(key), str):
                out[key] = stored[key]
        for key in ("last_pull_at", "last_check"):
            if isinstance(stored.get(key), (int, float)):
                out[key] = stored[key]
        if isinstance(stored.get("behind"), int):
            out["behind"] = stored["behind"]
        if isinstance(stored.get("installed"), list):
            out["installed"] = [str(x) for x in stored["installed"]
                                if isinstance(x, str)]
    with _dev_lock:
        DEV.clear()
        DEV.update(out)
    return dict(DEV)


def _dev_write():
    """Store DEV back to disk (0600). Caller holds no lock. -> error or ""."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = DEV_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(DEV, fh, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, DEV_STATE_FILE)
    except OSError as exc:
        return "could not write %s: %s" % (DEV_STATE_FILE, exc)
    return ""


def dev_remote_url(repo=None, token=None):
    """The URL handed to git, with an optional token put into it.

    A token is inserted as the user part (https://<token>@host/path), which is
    what GitHub takes; a host that wants a name as well can be given
    "name:secret". Nothing else is understood or parsed.
    """
    repo = DEV["repo"] if repo is None else repo
    token = DEV["token"] if token is None else token
    if not repo or not token:
        return repo
    m = re.match(r"^(https?://)(.+)$", repo)
    return "%s%s@%s" % (m.group(1), token, m.group(2)) if m else repo


def _dev_run(argv, timeout=90):
    """Run git (or git's own helper) outside a checkout. (out, rc)."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        out = p.stdout.strip() or p.stderr.strip()
        return out, p.returncode
    except Exception as exc:
        return str(exc), 1


def _dev_git(*args, timeout=90):
    """git inside the feed's own clone. (output, returncode)."""
    return _dev_run(["git", "-C", DEV_CLONE_DIR, *args], timeout=timeout)


def dev_list_branches():
    """Heads of the repository. ([names], error)."""
    url = dev_remote_url()
    if not url:
        return [], "set a repository first"
    out, rc = _dev_run(["git", "ls-remote", "--heads", url], timeout=45)
    if rc != 0:
        lines = [l for l in out.splitlines() if l.strip()]
        return [], (lines[-1] if lines else "git ls-remote failed")
    names = sorted(line.split("\trefs/heads/", 1)[1].strip()
                   for line in out.splitlines() if "\trefs/heads/" in line)
    return names, ""


def dev_default_branch():
    """The repository's HEAD branch name, or "" if it cannot be asked."""
    out, rc = _dev_run(["git", "ls-remote", "--symref", dev_remote_url(),
                        "HEAD"], timeout=45)
    if rc == 0:
        for line in out.splitlines():
            if line.startswith("ref:") and line.rstrip().endswith("HEAD"):
                return line.split()[1].replace("refs/heads/", "", 1)
    return ""


def _dev_branch():
    """The branch in use: the stored one, else the repository's default."""
    if DEV["branch"]:
        return DEV["branch"]
    return dev_default_branch()


def dev_remote_sha(branch):
    """The commit the remote's branch points at, or "" if it cannot be asked."""
    if not branch:
        return ""
    out, rc = _dev_run(["git", "ls-remote", "--heads", dev_remote_url(),
                        "refs/heads/" + branch], timeout=45)
    if rc != 0:
        return ""
    for line in out.splitlines():
        if "\trefs/heads/" in line:
            return line.split("\t", 1)[0].strip()
    return ""


def dev_head_sha():
    """The commit the clone is on, or "" when there is no clone yet."""
    if not os.path.isdir(os.path.join(DEV_CLONE_DIR, ".git")):
        return ""
    out, rc = _dev_git("rev-parse", "HEAD")
    return out if rc == 0 else ""


def dev_check(force=False):
    """Ask the remote whether the branch has moved. Fills DEV. Never raises.

    Returns "ok", "not due" or a short reason.
    """
    if not dev_mode():
        return "off"
    if not DEV["repo"]:
        return "no repo"
    if not force and DEV["last_check"] and \
            time.time() - DEV["last_check"] < DEV_CHECK_TTL:
        return "not due"
    error = ""
    behind = None
    remote = ""
    try:
        branch = _dev_branch()
        if not branch:
            error = "could not read the repository's branches"
        else:
            remote = dev_remote_sha(branch)
            if not remote:
                error = "could not reach the repository"
            elif os.path.isdir(os.path.join(DEV_CLONE_DIR, ".git")):
                fout, frc = _dev_git("fetch", "--quiet", "--prune", "origin")
                if frc != 0:
                    error = (fout.splitlines() or ["git fetch failed"])[-1]
                else:
                    ref = "origin/" + branch
                    cout, crc = _dev_git("rev-list", "--count", "HEAD.." + ref)
                    if crc == 0 and cout.isdigit():
                        behind = int(cout)
    except Exception as exc:
        error = "check failed: %s" % exc
    with _dev_lock:
        DEV["remote_sha"] = remote
        DEV["behind"] = behind
        DEV["error"] = error
        DEV["last_check"] = time.time()
    _dev_write()
    return "ok" if not error else "error"


def _dev_ignore(folder, names):
    """copytree filter: no .git, no symlinks."""
    return [n for n in names
            if n == ".git" or os.path.islink(os.path.join(folder, n))]


def dev_repo_dir():
    """The folder in the clone the resource folders are looked for in."""
    sub = DEV["subdir"].strip().strip("/")
    return os.path.join(DEV_CLONE_DIR, sub) if sub else DEV_CLONE_DIR


def dev_repo_resources():
    """The resource folder names the checkout contains, sorted."""
    base = dev_repo_dir()
    out = []
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out
    for name in names:
        if not RES_NAME_RE.match(name):
            continue
        path = os.path.join(base, name)
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        if any(os.path.isfile(os.path.join(path, f)) for f in
               ("resource.toml", "fxmanifest.lua", "__resource.lua")):
            out.append(name)
    return out


def _dev_chown_tree(root, uid, gid):
    """Give a copied tree the owner of the resources folder, as root."""
    if os.geteuid() != 0:
        return
    for here, _dirs, files in os.walk(root):
        try:
            os.chown(here, uid, gid)
        except OSError:
            pass
        for name in files:
            try:
                os.chown(os.path.join(here, name), uid, gid)
            except OSError:
                pass


def dev_copy_resources():
    """Copy the checkout's resource folders into resources/.
    Returns (rows, removed, error): rows is [{name, action}]; action is
    added, updated or same."""
    names = dev_repo_resources()
    if not names:
        return [], [], ("no resource folders in %s (looked for a folder with "
                        "resource.toml inside it)" % (DEV["subdir"] or "the repo root"))
    try:
        os.makedirs(RESOURCES_DIR, exist_ok=True)
        st = os.stat(RESOURCES_DIR)
        uid, gid = st.st_uid, st.st_gid
    except OSError as exc:
        return [], [], "could not read the resources folder: %s" % exc
    rows = []
    src_base = dev_repo_dir()
    for name in names:
        src = os.path.join(src_base, name)
        dst = os.path.join(RESOURCES_DIR, name)
        tmp = os.path.join(RESOURCES_DIR, ".devnew-" + name)
        before = {n: (os.path.getsize(os.path.join(dp, n)),
                      int(os.path.getmtime(os.path.join(dp, n))))
                  for dp, _dn, fn in os.walk(dst) for n in fn} if os.path.isdir(dst) else {}
        try:
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(src, tmp, ignore=_dev_ignore)
            _dev_chown_tree(tmp, uid, gid)
            shutil.rmtree(dst, ignore_errors=True)
            os.rename(tmp, dst)
        except OSError as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            return rows, [], "could not copy %s: %s" % (name, exc)
        after = {n: (os.path.getsize(os.path.join(dp, n)),
                     int(os.path.getmtime(os.path.join(dp, n))))
                 for dp, _dn, fn in os.walk(dst) for n in fn}
        if not before:
            action = "added"
        elif before != after:
            action = "updated"
        else:
            action = "same"
        rows.append({"name": name, "action": action})
    # a resource the feed installed that the repo no longer has is removed again
    removed = []
    for name in list(DEV["installed"]):
        if name in names or not RES_NAME_RE.match(name):
            continue
        gone = os.path.join(RESOURCES_DIR, name)
        if os.path.isdir(gone):
            shutil.rmtree(gone, ignore_errors=True)
            removed.append(name)
    return rows, removed, ""


def dev_pull():
    """Clone or fetch the branch and copy its resources out. (ok, message, error)."""
    if not dev_mode():
        return False, "", "the Developers tab is off on this instance"
    if not DEV["repo"]:
        return False, "", "set a repository first"
    if not shutil.which("git"):
        return False, "", "git is not installed on this host"
    url = dev_remote_url()
    branch = ""
    try:
        branch = _dev_branch()
        if not branch:
            return False, "", "could not read the repository's branches"
        if not os.path.isdir(os.path.join(DEV_CLONE_DIR, ".git")):
            os.makedirs(os.path.dirname(DEV_CLONE_DIR), exist_ok=True)
            out, rc = _dev_run(["git", "clone", "--quiet", "--no-checkout",
                                url, DEV_CLONE_DIR], timeout=180)
            if rc != 0:
                return False, "", (out.splitlines() or ["git clone failed"])[-1]
        else:
            _dev_git("remote", "set-url", "origin", url)
        out, rc = _dev_git("fetch", "--quiet", "--prune", "origin", timeout=180)
        if rc != 0:
            return False, "", (out.splitlines() or ["git fetch failed"])[-1]
        out, rc = _dev_git("checkout", "-f", "-q", "-B", branch,
                           "origin/" + branch)
        if rc != 0:
            return False, "", (out.splitlines() or ["git checkout failed"])[-1]
        sha, rc = _dev_git("rev-parse", "HEAD")
        if rc != 0:
            return False, "", "could not read the checkout's commit"
    except Exception as exc:
        return False, "", "git failed: %s" % exc
    rows, removed, err = dev_copy_resources()
    if err:
        with _dev_lock:
            DEV["error"] = err
        _dev_write()
        return False, "", err
    with _dev_lock:
        DEV["last_sha"] = sha
        DEV["remote_sha"] = sha
        DEV["behind"] = 0
        DEV["last_pull_at"] = time.time()
        DEV["last_check"] = time.time()
        DEV["error"] = ""
        DEV["installed"] = sorted(r["name"] for r in rows)
        DEV["last_result"] = "%s: %d resource%s from %s" % (
            time.strftime("%H:%M"), len(rows), "" if len(rows) == 1 else "s",
            branch)
    _dev_write()
    changed = [r["name"] for r in rows if r["action"] != "same"]
    say = "%s @ %s - %d resource%s (%s)" % (
        branch, sha[:7], len(rows), "" if len(rows) == 1 else "s",
        ", ".join("%s %s" % (r["action"], r["name"]) for r in rows[:8])
        or "no change")
    if removed:
        say += "; removed " + ", ".join(removed)
    # let the server see the folder again, and restart what was replaced
    failed = []
    skipped = []
    if container_info()["running"]:
        # what was loaded before the copy: a resource with autostart = false is
        # left alone unless it was already running (the server keeps it), so a
        # template or a switched-off resource is not started by a pull
        live = STATE.get("resources") or {}
        was_running = {r.get("name") for r in live.get("list", [])
                       if r.get("running")}
        inv = resource_inventory()
        resource_refresh()
        for name in changed:
            if not inv.get(name, {}).get("autostart", True) \
                    and name not in was_running:
                skipped.append(name)
                continue
            try:
                ok, _msg, err = resource_lifecycle(name, "restart")
            except Exception as exc:
                ok, err = False, str(exc)
            if not ok:
                failed.append("%s: %s" % (name, (err or "did not start").strip()))
    if skipped:
        say += "; left off - " + ", ".join(skipped) + " (autostart = false)"
    if failed:
        say += "; did not start - " + "; ".join(failed)[:300]
    return True, say, ""


def dev_save(fields):
    """Save the feed's settings from a POST body. (ok, error)."""
    fields = fields if isinstance(fields, dict) else {}
    repo = str(fields.get("repo") or "").strip()
    branch = str(fields.get("branch") or "").strip()
    subdir = str(fields.get("subdir") or "").strip().strip("/")
    token = str(fields.get("token") or "").strip()
    if repo and not re.match(r"^(https?://|git@)[^\s]+$", repo):
        return False, "the repository must be an https:// URL (or git@...)"
    if branch and not re.match(r"^[A-Za-z0-9._/-]{1,120}$", branch):
        return False, "that is not a branch name"
    if subdir and (".." in subdir.split("/") or subdir.startswith("/")):
        return False, "the folder must be a path inside the repository"
    marked = bool(fields.get("clear_token"))
    with _dev_lock:
        if (repo != DEV["repo"] or branch != DEV["branch"]
                or subdir != DEV["subdir"] or marked or token):
            # a different repo or branch: the old copy is meaningless
            if repo != DEV["repo"] or branch != DEV["branch"]:
                DEV["last_sha"] = ""
                DEV["remote_sha"] = ""
                DEV["behind"] = None
                DEV["installed"] = []
                # the last pull belonged to the repo/branch just replaced
                DEV["last_result"] = ""
                DEV["last_pull_at"] = 0
                DEV["error"] = ""
                shutil.rmtree(DEV_CLONE_DIR, ignore_errors=True)
            DEV["repo"] = repo
            DEV["branch"] = branch
            DEV["subdir"] = subdir
            if marked:
                DEV["token"] = ""
            elif token:
                DEV["token"] = token
            DEV["error"] = ""
            DEV["last_check"] = 0        # so the next read checks straight away
    return True, _dev_write()


def dev_payload():
    """Everything the Developers tab draws. Never raises."""
    with _dev_lock:
        snap = {k: v for k, v in DEV.items()}
    clone = os.path.isdir(os.path.join(DEV_CLONE_DIR, ".git"))
    local = dev_head_sha() if clone else ""
    behind = snap["behind"]
    available = bool(behind and behind > 0) or bool(
        snap["remote_sha"] and local and snap["remote_sha"] != local)
    return {
        "enabled": dev_mode(),
        "repo": snap["repo"],
        "branch": snap["branch"],
        "subdir": snap["subdir"],
        "has_token": bool(snap["token"]),
        "clone": clone,
        "local_sha": local[:7],
        "last_sha": (snap["last_sha"] or "")[:7],
        "remote_sha": (snap["remote_sha"] or "")[:7],
        "behind": behind,
        "available": available,
        "error": snap["error"],
        "last_result": snap["last_result"],
        "last_pull_at": snap["last_pull_at"],
        "last_check": snap["last_check"],
        "installed": snap["installed"],
        "repo_resources": dev_repo_resources() if clone else [],
        "resources_dir": RESOURCES_DIR,
        "check_ttl": DEV_CHECK_TTL,
    }


def dev_check_tick():
    """The scheduler's pass: compare with the remote when the TTL is up."""
    if not dev_mode() or not DEV["repo"]:
        return "off"
    return dev_check()


# ------------------------------------------------------------------- HTTP ---

class Handler(BaseHTTPRequestHandler):
    server_version = "sixm-dash"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        payload = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def _bearer_caller(self):
        """(user, role) for `Authorization: Bearer <token>`, or None."""
        header = self.headers.get("Authorization") or ""
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer":
            return None
        found = check_bearer(token)
        if found:
            self.auth_kind = "bearer"
        return found

    def _caller(self):
        """(user, role) of this request, or None. Sets self.role too."""
        found = session_from_cookie(self.headers.get("Cookie"))
        if found:
            return found
        if is_admin_api(self.path.split("?")[0]):
            # scripts: HTTP basic auth, against accounts or the .env login
            header = self.headers.get("Authorization")
            if header:
                scheme, _, token = header.partition(" ")
                if scheme.lower() == "basic":
                    try:
                        raw = base64.b64decode(token.strip(), validate=True)
                        got_user, _, got_pass = raw.decode("utf-8").partition(":")
                    except Exception:
                        got_user = got_pass = ""
                    role = check_account(got_user, got_pass)
                    if role:
                        return got_user, role
                    if check_basic_auth(header):
                        return load_credentials()[0], "admin"
        return None

    def _admin_gate(self, path, need="viewer"):
        """True to carry on. Otherwise the response has already been sent.

        The panel signs in with a form and a session cookie. Nothing here ever
        sends WWW-Authenticate: that header is what makes a browser pop up a
        username/password dialog, and a dialog is precisely what signing out
        must not do (with basic auth a browser has no way to forget a login, so
        "sign out" could only ever re-prompt).

        /api/admin/* also accepts HTTP basic auth, so curl and scripts keep
        working: `curl -u user:pass https://host/api/admin/host`.

        With no accounts and no .env login the panel offers to create the first
        account (which is an admin) instead of answering 503.
        """
        wants_page = is_admin_page(path)
        wants_api = is_admin_api(path)
        if not (wants_page or wants_api):
            return True
        if not has_accounts():
            env_user, env_pass = load_credentials()
            if not (env_user and env_pass):
                # first run: only the setup page (and sign-in) is reachable
                if path == "/admin/login":
                    return True
                if wants_page:
                    self._redirect("/admin/login")
                else:
                    self._send(503, json.dumps({
                        "error": "no accounts yet - create the first one at "
                                 "/admin/login"}))
                return False
        caller = self._bearer_caller() or self._caller()
        if not caller:
            if wants_page:
                self._redirect("/admin/login")
            else:
                self._send(401, json.dumps({"error": "authentication required",
                                            "login": "/admin/login"}))
            return False
        self.user, self.role = caller
        if (self.command not in ("GET", "HEAD")
                and getattr(self, "auth_kind", "") != "bearer"
                and not session_from_cookie(self.headers.get("Cookie"))):
            # basic auth is read-only now: a password replayed on every
            # write is what a bearer token replaces
            self._send(403, json.dumps({
                "error": "HTTP basic auth is read-only - create an API "
                         "token on the Users tab and send it as: "
                         "Authorization: Bearer <token>"}))
            return False
        if role_rank(self.role) < role_rank(need):
            self._send(403, json.dumps({
                "error": "your role (%s) cannot do that" % self.role}))
            return False
        return True

    def _redirect(self, location, status=303, cookie=None):
        headers = {"Location": location}
        if cookie:
            headers["Set-Cookie"] = cookie
        self._send(status, "", "text/plain; charset=utf-8", headers=headers)

    def _secure_cookie(self, value, max_age):
        cookie = ("%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d"
                  % (SESSION_COOKIE, value, max_age))
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        if proto == "https":
            cookie += "; Secure"
        return cookie

    def _remember_host(self):
        """ThreadingHTTPServer is one thread per request, so a thread-local
        holds this request's Host for status_payload()."""
        host = (self.headers.get("Host") or "").strip()
        if host:
            # bare host[:port] only - it goes into a page and an API reply
            host = re.sub(r"[^A-Za-z0-9.:\-]", "", host)[:255]
            _request_host_ctx.host = host

    def _need_for(self, path, action=None):
        """The least role a write needs."""
        if path == "/api/admin/action":
            return "viewer"        # the action's own role is checked after the body
        if path in ("/api/admin/console", "/api/admin/users",
                    "/api/admin/resources", "/api/admin/restarts",
                    "/api/admin/autoupdate", "/api/admin/update",
                    "/api/admin/branding", "/api/admin/dev"):
            return "admin"
        if path == "/api/admin/history":
            return "moderator"            # notes on a player
        return "admin"

    def do_GET(self):
        self._remember_host()
        path = self.path.split("?")[0]
        if not self._admin_gate(path):
            return
        if path == "/":
            self._send(200, render_page(PUBLIC_HTML, public=True),
                       "text/html; charset=utf-8")
        elif path == "/admin":
            self._send(200, render_page(ADMIN_HTML, getattr(self, "user", ""),
                                        getattr(self, "role", "")),
                       "text/html; charset=utf-8")
        elif path == "/admin/login":
            if session_from_cookie(self.headers.get("Cookie")):
                self._redirect("/admin")
                return
            env_user, env_pass = load_credentials()
            if not has_accounts() and not (env_user and env_pass):
                self._send(200, render_login(setup=True),
                           "text/html; charset=utf-8")
                return
            self._send(200, render_login(), "text/html; charset=utf-8")
        elif path == "/admin/logout":
            # forget the session, then back to the public page - no dialog
            self._redirect("/", cookie=self._secure_cookie("", 0))
        elif path == "/api/status":
            # Public data, and other pages (the vc1hosting.com site) read it
            # from their own origin. Everything here is already on the public
            # page, so letting a browser read it cross-origin leaks nothing.
            self._send(200, json.dumps(status_payload()),
                       headers={"Access-Control-Allow-Origin": "*"})
        elif path == "/logo":
            logo, ctype = logo_path()
            if not logo:
                self._send(404, json.dumps({"error": "no logo set"}))
                return
            try:
                with open(logo, "rb") as fh:
                    blob = fh.read()
            except OSError:
                self._send(404, json.dumps({"error": "no logo set"}))
                return
            self._send(200, blob, ctype, headers={
                "Cache-Control": "public, max-age=60",
                "X-Content-Type-Options": "nosniff"})
        elif path == "/api/admin/branding":
            self._send(200, json.dumps(branding_payload()))
        elif path == "/api/admin/host":
            self._send(200, json.dumps(host_payload()))
        elif path == "/api/admin/config":
            self._send(200, json.dumps(config_save_status()))
        elif path == "/api/admin/autoupdate":
            self._send(200, json.dumps(autoupdate_status()))
        elif path == "/api/admin/versions":
            force = "refresh=1" in self.path.partition("?")[2]
            self._send(200, json.dumps(versions_payload(force=force)))
        elif path == "/api/admin/resources":
            self._send(200, json.dumps(resources_payload()))
        elif path == "/api/admin/files":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False,
                    "error": "only an admin can browse the server's files"}))
                return
            query = parse_qs(self.path.partition("?")[2])
            self._send(200, json.dumps(files_list((query.get("path") or [""])[0])))
        elif path == "/api/admin/ftp":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False,
                    "error": ("only an admin can see the file transfer "
                              "account")}))
                return
            self._send(200, json.dumps(ftp_payload()))
        elif path == "/api/admin/files/export":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False,
                    "error": "only an admin can export the server's files"}))
                return
            query = parse_qs(self.path.partition("?")[2])
            with_keys = (query.get("keys") or [""])[0] in ("1", "yes", "true")
            blob, name, meta, err = files_export(include_keys=with_keys)
            if err:
                self._send(500, json.dumps({"ok": False, "error": err}))
                return
            record_activity("files export",
                            ["%d files, %s" % (meta["files"],
                                              _human_bytes(meta["bytes"]))],
                            True, name)
            self._send(200, blob, "application/zip", {
                "Content-Disposition": 'attachment; filename="%s"' % name,
                "X-Export-Files": str(meta["files"]),
                "X-Export-Keys-Left-Out": str(meta["keys_left_out"])})
        elif path == "/api/admin/files/read":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False,
                    "error": "only an admin can read the server's files"}))
                return
            query = parse_qs(self.path.partition("?")[2])
            self._send(200, json.dumps(files_read((query.get("path") or [""])[0])))
        elif path == "/api/admin/appearance":
            self._send(200, json.dumps(appearance_payload()))
        elif path == "/api/admin/watchdog":
            self._send(200, json.dumps(watchdog_status()))
        elif path == "/api/admin/backups":
            if hosting_mode():
                self._send(404, json.dumps({"error": "not found"}))
                return
            self._send(200, json.dumps(backups_status()))
        elif path == "/api/admin/databases":
            if hosting_mode():
                self._send(404, json.dumps({"error": "not found"}))
                return
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False,
                    "error": "only an admin can see the server's databases"}))
                return
            self._send(200, json.dumps(databases_payload()))
        elif path == "/api/admin/users":
            self._send(200, json.dumps({
                "users": [{"name": n, "role": (row or {}).get("role", "viewer")}
                          for n, row in _load_users().items()],
                "roles": list(ROLES), "you": getattr(self, "user", "")}))
        elif path == "/api/admin/tokens":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps(
                    {"error": "only an admin can see API tokens"}))
            else:
                self._send(200, json.dumps({
                    "tokens": tokens_public(),
                    "accounts": user_names(),
                    "env_admin": env_admin_configured()}))
        elif path == "/api/admin/history":
            query = parse_qs(self.path.partition("?")[2])
            self._send(200, json.dumps(history_payload(
                (query.get("q") or [""])[0],
                (query.get("limit") or [50])[0])))
        elif path == "/api/admin/history/visits":
            query = parse_qs(self.path.partition("?")[2])
            self._send(200, json.dumps(history_visits(
                (query.get("key") or [""])[0],
                (query.get("limit") or [40])[0])))
        elif path == "/api/admin/restarts":
            self._send(200, json.dumps(restarts_status()))
        elif path == "/api/admin/moderation":
            force = "refresh=1" in self.path.partition("?")[2]
            self._send(200, json.dumps(moderation_payload(force=force)))
        elif path == "/api/admin/console":
            query = self.path.partition("?")[2]
            m = re.search(r"since=(\d+)", query)
            t = re.search(r"tail=(\d+)", query)
            self._send(200, json.dumps(console_payload(
                int(m.group(1)) if m else 0,
                int(t.group(1)) if t else CONSOLE_TAIL_DEFAULT)))
        elif path == "/api/admin/console/search":
            query = parse_qs(self.path.partition("?")[2])
            self._send(200, json.dumps(console_search(
                (query.get("q") or [""])[0],
                (query.get("limit") or [200])[0])))
        elif path == "/api/admin/activity":
            query = self.path.partition("?")[2]
            m = re.search(r"limit=(\d+)", query)
            self._send(200, json.dumps(
                activity_payload(int(m.group(1)) if m else 20)))
        elif path == "/api/admin/chat":
            query = self.path.partition("?")[2]
            m = re.search(r"since=(\d+)", query)
            try:
                since = int(m.group(1)) if m else 0
            except ValueError:
                since = 0
            if since == 0:
                chat_read_new()              # answer from the file, not the cache
            self._send(200, json.dumps(chat_payload(since)))
        elif path == "/api/admin/update":
            query = self.path.partition("?")[2]
            if "refresh=1" in query:
                start_check()
            self._send(200, json.dumps(update_status()))
        elif path == "/api/admin/update/log":
            query = self.path.partition("?")[2]
            m = re.search(r"since=(\d+)", query)
            self._send(200, json.dumps(update_log(int(m.group(1)) if m else 0)))
        elif path == "/api/admin/dashboard":
            if hosting_mode():
                self._send(404, json.dumps({"error": "not found"}))
                return
            if "refresh=1" in self.path.partition("?")[2]:
                start_dash_check(force=True)
            else:
                # rate-limited inside by DASH_CHECK_TTL, so a panel left open
                # notices a new dashboard commit without a manual check - the
                # way the hourly check does for the game server
                start_dash_check()
            self._send(200, json.dumps(dash_update_status()))
        elif path == "/api/admin/dev":
            if not dev_mode():
                self._send(404, json.dumps({"error": "not found"}))
                return
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False,
                    "error": "only an admin can see the resource repository"}))
                return
            self._send(200, json.dumps(dev_payload()))
        elif path == "/api/admin/dashboard/log":
            if hosting_mode():
                self._send(404, json.dumps({"error": "not found"}))
                return
            query = self.path.partition("?")[2]
            m = re.search(r"since=(\d+)", query)
            self._send(200, json.dumps(dash_update_log(int(m.group(1)) if m else 0)))
        elif path == "/health":
            self._send(200, json.dumps({"ok": True}))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        self._remember_host()
        path = self.path.split("?")[0]
        # signing in (and the first-run setup) are reachable without a session
        if path in ("/admin/login", "/admin/setup"):
            self._admin_gate(path)
        elif not self._admin_gate(path, self._need_for(path)):
            return
        if path == "/admin/login":
            length = int(self.headers.get("Content-Length") or 0)
            raw = (self.rfile.read(length) if length else b"").decode(
                "utf-8", "replace")
            form = parse_qs(raw, keep_blank_values=True)
            given_user = (form.get("user") or [""])[0].strip()
            given_password = (form.get("password") or [""])[0]
            role = check_account(given_user, given_password)
            if not role:
                user, password = load_credentials()
                if user and password and hmac.compare_digest(
                        given_user.encode("utf-8"), user.encode("utf-8")) and \
                        hmac.compare_digest(given_password.encode("utf-8"),
                                            password.encode("utf-8")):
                    role = "admin"
            if not role:
                time.sleep(0.7)          # slow a guess down
                self._send(200, render_login("that username and password did "
                                             "not match"),
                           "text/html; charset=utf-8")
                return
            record_activity("signed in", [given_user], True, "role %s" % role)
            self._redirect("/admin", cookie=self._secure_cookie(
                make_session(given_user, role), SESSION_TTL))
            return
        if path == "/admin/setup":
            # the very first account, and it is an admin
            length = int(self.headers.get("Content-Length") or 0)
            raw = (self.rfile.read(length) if length else b"").decode(
                "utf-8", "replace")
            form = parse_qs(raw, keep_blank_values=True)
            if has_accounts():
                self._send(200, render_login("there are accounts already"),
                           "text/html; charset=utf-8")
                return
            name = (form.get("user") or [""])[0].strip()
            pw = (form.get("password") or [""])[0]
            pw2 = (form.get("password2") or [""])[0]
            if pw != pw2:
                self._send(200, render_login("the two passwords did not match",
                                             setup=True),
                           "text/html; charset=utf-8")
                return
            ok, err = save_account(name, pw, "admin")
            if not ok:
                self._send(200, render_login(err, setup=True),
                           "text/html; charset=utf-8")
                return
            print("account created: %r (admin)" % name, flush=True)
            self._redirect("/admin", cookie=self._secure_cookie(
                make_session(name, "admin"), SESSION_TTL))
            return
        if path == "/api/admin/update":
            length = int(self.headers.get("Content-Length") or 0)
            raw = (self.rfile.read(length) if length else b"")
            try:
                body = json.loads(raw or b"{}")
            except Exception:
                body = {}
            route = upgrade_route()
            if route.get("needs_review"):
                if str(body.get("ack") or "") != route["id"]:
                    self._send(200, json.dumps({
                        "ok": False, "review_required": True, "route": route,
                        "error": ("build %s changes things - read the upgrade "
                                  "route and confirm it first"
                                  % route.get("to_build"))}))
                    return
                if route.get("scripts") and not route.get("prepared"):
                    self._send(200, json.dumps({
                        "ok": False, "review_required": True, "route": route,
                        "error": ("run the migration first: the panel's "
                                  "Prepare upgrade button stops the server, "
                                  "runs %s and moves the legacy resources"
                                  % ", ".join(p.rsplit("/", 1)[-1]
                                              for p in route["scripts"]))}))
                    return
                route_ack(route["id"])
            ok, error = start_update()
            self._send(200, json.dumps({"ok": ok, "error": error}))
            return
        if path == "/api/admin/upgrade":
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            op = str(body.get("op") or "").strip()
            if op == "prepare":
                ok, msg, log = route_prepare()
                self._send(200, json.dumps({"ok": ok, "message": msg,
                                            "log": log,
                                            "route": upgrade_route()}))
                return
            if op == "handled":
                st = _upgrade_state()
                after = st.get("after") or {}
                done = list(after.get("handled") or [])
                what = str(body.get("what") or "")
                if what and what not in done:
                    done.append(what)
                after["handled"] = done
                st["after"] = after
                _upgrade_save(st)
                self._send(200, json.dumps({"ok": True, "after": after}))
                return
            self._send(200, json.dumps({"ok": False,
                                        "error": "unknown upgrade op %r" % op}))
            return
        if path == "/api/admin/dashboard":
            if hosting_mode():
                self._send(404, json.dumps({"ok": False, "error": "not found"}))
                return
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False, "error": "only an admin can update the dashboard"}))
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            op = str(body.get("op") or "update").strip()
            if op == "check":
                ok, error = True, ""
                start_dash_check(force=True)
            elif op == "update":
                ok, error = start_dash_update()
            else:
                ok, error = False, "unknown op: %s" % op
            if op != "check":
                record_activity("dashboard update", [], ok,
                                error or ("now at %s" % DASH_UPDATE["installed_commit"]))
            with _dash_log_lock:
                lines = list(DASH_UPDATE["log"])
            status = dash_update_status()
            self._send(200, json.dumps({
                "ok": ok, "error": error, "op": op, "log": lines,
                "restarting": bool(status.get("running")), "update": status}))
            return
        if path == "/api/admin/versions":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False, "error": "only an admin can change the version"}))
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            tag = str(body.get("tag") or "").strip()
            # moving to another build is the same upgrade: a choice that lands
            # on a release which drops resources or needs a migration waits for
            # the same review as the Update button
            channel = version_channel(tag)
            pin_target = None
            if channel == "release":
                released, rerr = _releases()
                if not released:
                    self._send(200, json.dumps({
                        "ok": False, "error": rerr or "could not list releases",
                        "versions": versions_payload()}))
                    return
                pin_target = _tag_commit(released[0]["tag"])
            elif channel == "fixes":
                short, _b = _fixes_target()
                pin_target = _tag_commit(short) if short else None
            elif channel == "tag":
                pin_target = _tag_commit(tag)
            if True:
                route = upgrade_route(None, pin_target)
                if route.get("needs_review"):
                    if str(body.get("ack") or "") != route["id"]:
                        self._send(200, json.dumps({
                            "ok": False, "review_required": True,
                            "route": route,
                            "error": ("build %s changes things - read the "
                                      "upgrade route and confirm it first"
                                      % route.get("to_build")),
                            "versions": versions_payload()}))
                        return
                    if route.get("scripts") and not route.get("prepared"):
                        self._send(200, json.dumps({
                            "ok": False, "review_required": True,
                            "route": route,
                            "error": ("run the migration first: the panel's "
                                      "Prepare upgrade button stops the "
                                      "server, runs %s and moves the legacy "
                                      "resources" % ", ".join(
                                          p.rsplit("/", 1)[-1]
                                          for p in route["scripts"])),
                            "versions": versions_payload()}))
                        return
                    route_ack(route["id"])
            ok, error = set_version(tag)
            if not ok:
                self._send(200, json.dumps({"ok": False, "error": error,
                                            "versions": versions_payload()}))
                return
            record_activity("server version", [tag or "latest"], True,
                            "pinned to %s" % (tag or "latest"))
            started, start_error = start_update()
            self._send(200, json.dumps({
                "ok": True, "error": "" if started else start_error,
                "started": started, "pin": tag,
                "versions": versions_payload()}))
            return
        length = int(self.headers.get("Content-Length") or 0)
        if path == "/api/admin/appearance":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({"ok": False,
                                            "error": "only an admin can change the appearance"}))
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            ok, err = save_appearance(accent=body.get("accent"),
                                      size=body.get("size"),
                                      font=body.get("font"))
            record_activity("appearance", [str(body.get("accent") or "")], ok, err or "")
            self._send(200, json.dumps({"ok": ok, "error": err,
                                        "appearance": appearance_payload()}))
            return
        if path == "/api/admin/watchdog":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({"ok": False,
                                            "error": "only an admin can change the watchdog"}))
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            ok, err = save_watchdog(enabled=body.get("enabled"),
                                    threshold=body.get("threshold"),
                                    max_restarts=body.get("max_restarts"))
            self._send(200, json.dumps({"ok": ok, "error": err,
                                        "watchdog": watchdog_status()}))
            return
        if path == "/api/admin/backups":
            if hosting_mode():
                self._send(404, json.dumps({"ok": False, "error": "not found"}))
                return
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({"ok": False,
                                            "error": "only an admin can manage backups"}))
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            op = str(body.get("op") or "").strip()
            if op == "create":
                ok, msg, err = create_snapshot("manual")
                if ok and backup_remote_target():
                    rok, rmsg, rerr = backup_remote_push(_newest_snapshot())
                    msg = "%s; off-site: %s" % (
                        msg, rmsg if rok else "FAILED - " + rerr)
            elif op == "offsite":
                ok, msg, err = backup_remote_push(body.get("id")
                                                  or _newest_snapshot())
            elif op == "verify":
                ok, msg, err = verify_snapshot(body.get("id"))
            elif op == "restore":
                ok, msg, err = restore_snapshot(body.get("id"))
            elif op == "delete":
                ok, msg, err = delete_snapshot(body.get("id"))
            elif op == "schedule":
                ok, err = save_backups_cfg(enabled=body.get("enabled"),
                                           time_utc=body.get("time"),
                                           keep=body.get("keep"))
                msg = "" if ok else ""
            else:
                ok, msg, err = False, "", "unknown backup op: %s" % op
            if op in ("create", "verify", "restore", "delete", "schedule",
                      "offsite"):
                record_activity("backup %s" % (op or "?"),
                                [str(body.get("id") or "")], ok,
                                msg if ok else err)
            self._send(200, json.dumps({"ok": ok, "message": msg, "error": err,
                                        "backups": backups_status()}))
            return
        if path == "/api/admin/users":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({"ok": False,
                                            "error": "only an admin can manage accounts"}))
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            if body.get("remove"):
                ok, err = delete_account(body.get("remove"))
                record_activity("account removed", [body.get("remove")], ok, err or "")
            else:
                ok, err = save_account(body.get("name"), body.get("password") or None,
                                       body.get("role") or None)
                record_activity("account saved", [body.get("name") or ""], ok, err or "")
            self._send(200, json.dumps({"ok": ok, "error": err}))
            return
        if path == "/api/admin/tokens":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({"ok": False,
                                            "error": "only an admin can manage tokens"}))
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            if body.get("revoke"):
                ok, err = revoke_token(body.get("revoke"))
                record_activity("token revoked", [str(body.get("revoke"))],
                                ok, err or "")
                self._send(200, json.dumps({"ok": ok, "error": err,
                                            "tokens": tokens_public()}))
                return
            token, entry, err = create_token(body.get("label"),
                                             body.get("user") or "")
            record_activity("token created",
                            [entry["label"] if entry else ""], not err, err or "")
            self._send(200, json.dumps({"ok": not err, "error": err,
                                        "token": token, "record": entry,
                                        "tokens": tokens_public()}))
            return
        if path == "/api/admin/history":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            ok, error = history_set_note(body.get("key"), body.get("notes"))
            self._send(200, json.dumps({"ok": ok, "error": error}))
            return
        if path == "/api/admin/restarts":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            ok, error = save_restarts(enabled=body.get("enabled"),
                                      times=body.get("times"),
                                      warn=body.get("warn"))
            if ok:
                record_activity("daily restarts",
                                [",".join(body.get("times") or []) or "kept"],
                                True, "enabled" if body.get("enabled") else "saved")
            self._send(200, json.dumps({"ok": ok, "error": error,
                                        "restarts": restarts_status()}))
            return
        if path == "/api/admin/console":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            ok, reply, error = run_console_command(body.get("command"))
            self._send(200, json.dumps({"ok": ok, "reply": reply,
                                        "error": error}))
            return
        if path == "/api/admin/dev":
            if not dev_mode():
                self._send(404, json.dumps({"ok": False, "error": "not found"}))
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            op = str(body.get("op") or "").strip()
            if op == "branches":
                names, err = dev_list_branches()
                self._send(200, json.dumps({"ok": not err, "branches": names,
                                            "error": err,
                                            "dev": dev_payload()}))
                return
            if op == "check":
                dev_check(force=True)
                self._send(200, json.dumps({"ok": not DEV["error"],
                                            "error": DEV["error"],
                                            "dev": dev_payload()}))
                return
            if op == "pull":
                ok, message, err = dev_pull()
                record_activity("dev pull", [DEV["branch"] or "default"], ok,
                                message if ok else err)
                self._send(200, json.dumps({"ok": ok, "message": message,
                                            "error": err,
                                            "dev": dev_payload()}))
                return
            # otherwise: save the feed's settings
            ok, err = dev_save(body)
            self._send(200, json.dumps({"ok": ok, "error": err,
                                        "dev": dev_payload()}))
            return
        if path == "/api/admin/resources":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            op = str(body.get("op") or "").strip()
            if op in ("start", "stop", "restart"):
                ok, message, error = resource_lifecycle(body.get("name"), op)
                label = "%s %s" % (op, body.get("name"))
            elif op == "refresh":
                ok, message, error = resource_refresh()
                label = "refresh"
            else:
                ok, message, error = set_resource_enabled(
                    body.get("name"), bool(body.get("enabled")))
                label = "%s=%s" % (body.get("name"),
                                   "on" if body.get("enabled") else "off")
            record_activity("resource", [label], ok, message if ok else error)
            self._send(200, json.dumps({"ok": ok, "message": message,
                                        "error": error,
                                        "resources": resources_payload()}))
            return
        if path == "/api/admin/files/upload":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False,
                    "error": "only an admin can upload to the server's files"}))
                return
            if length > FILE_MAX_WRITE:
                self._send(413, json.dumps({
                    "ok": False,
                    "error": "that file is %d kB; the limit is %d kB"
                             % ((length + 1023) // 1024, FILE_MAX_WRITE // 1024)}))
                return
            raw = self.rfile.read(length) if length else b""
            query = parse_qs(self.path.partition("?")[2])
            ok, message, error = files_upload((query.get("path") or [""])[0],
                                              (query.get("name") or [""])[0],
                                              raw)
            record_activity("file upload", [query.get("name") or ["?"]][0], ok,
                            (message.split("\n")[0] if ok else error))
            self._send(200, json.dumps({"ok": ok, "message": message,
                                        "error": error}))
            return
        if path == "/api/admin/files":
            if role_rank(getattr(self, "role", "")) < ROLE_RANK["admin"]:
                self._send(403, json.dumps({
                    "ok": False,
                    "error": "only an admin can change the server's files"}))
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            op = str(body.get("op") or "").strip()
            if op == "write":
                ok, message, error = files_write(body.get("path"),
                                                 body.get("text"))
                label = str(body.get("path") or "")
            elif op == "create":
                ok, message, error = files_create(body.get("dir"),
                                                  body.get("name"),
                                                  body.get("kind") or "file")
                label = str(body.get("name") or "")
            elif op == "delete":
                ok, message, error = files_delete(body.get("path"))
                label = str(body.get("path") or "")
            else:
                ok, message, error = False, "", "unknown file op: %s" % op
                label = op
            record_activity("file %s" % (op or "?"), [label], ok,
                            (message.split("\n")[0] if ok else error))
            self._send(200, json.dumps({"ok": ok, "message": message,
                                        "error": error}))
            return
        if path == "/api/admin/autoupdate":
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            ok, error = save_autoupdate(enabled=body.get("enabled"),
                                        time_of_day=body.get("time"),
                                        days=body.get("days"),
                                        only_when_empty=body.get("only_when_empty"),
                                        mode=body.get("mode"),
                                        interval_hours=body.get("interval_hours"))
            self._send(200, json.dumps({"ok": ok, "error": error,
                                        "autoupdate": autoupdate_status()}))
            return
        if path == "/api/admin/branding":
            # the logo arrives as a data URL, so allow a little more than the
            # 512 kB image limit plus base64 overhead
            if length > 2 * 1024 * 1024:
                self._send(413, json.dumps({"ok": False,
                                            "error": "upload too large"}))
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                self._send(400, json.dumps({"ok": False, "error": "bad json"}))
                return
            error = ""
            demo = demo_mode()
            if ("brand" in body or "tagline" in body or "links" in body
                    or (demo and ("demo_user" in body or "demo_pass" in body))):
                ok, error = save_settings(
                    brand=body.get("brand"),
                    tagline=body.get("tagline"),
                    links=body.get("links"),
                    demo_user=body.get("demo_user") if demo else None,
                    demo_pass=body.get("demo_pass") if demo else None)
                if not ok:
                    self._send(200, json.dumps({"ok": False, "error": error,
                                                "branding": branding_payload()}))
                    return
            if "logo" in body:
                ok, error = store_logo(body.get("logo") or "")
                if not ok:
                    self._send(200, json.dumps({"ok": False, "error": error,
                                                "branding": branding_payload()}))
                    return
            self._send(200, json.dumps({"ok": True, "error": "",
                                        "branding": branding_payload()}))
            return
        if path != "/api/admin/action":
            self._send(404, json.dumps({"error": "not found"}))
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._send(400, json.dumps({"error": "bad json"}))
            return
        action = (body.get("action") or "").strip()
        if role_rank(getattr(self, "role", "")) < role_rank(
                "moderator" if action in MODERATOR_ACTIONS else "admin"):
            self._send(403, json.dumps({
                "ok": False, "reply": "",
                "error": "your role (%s) cannot do that" % getattr(self, "role", "?")}))
            return
        ok, reply, error = run_action(body)
        if action in ("unban", "whitelist", "ban"):
            with _moderation_lock:
                MODERATION["at"] = 0          # a change: re-read next time
        # a config save reports when it finishes, not when it is queued (see
        # _run_config_save) - recording it here as well would double the entry
        if not (action == "save_details"
                or action in ("set_" + f for f in CONFIG_FIELDS)):
            record_activity(action or "?", body.get("args"), ok,
                            reply if ok else (error or reply))
        # config_seq: which background save this POST belongs to, so the panel
        # knows which finished result to wait for
        self._send(200, json.dumps({"ok": ok, "reply": reply, "error": error,
                                    "config_seq": config_save_status()["seq"]}))


def main():
    load_credentials(force=True)
    dev_load()
    threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=host_loop, daemon=True).start()
    threading.Thread(target=autoupdate_loop, daemon=True).start()
    threading.Thread(target=chat_tail_loop, daemon=True).start()
    threading.Thread(target=console_tail_loop, daemon=True).start()
    httpd = ThreadingHTTPServer(LISTEN, Handler)
    print("sixm-dash on http://%s:%d" % LISTEN, flush=True)
    print("  server.toml : %s" % SERVER_TOML, flush=True)
    print("  console fifo: %s" % CONSOLE_IN, flush=True)
    print("  data dir    : %s" % DATA_DIR, flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
