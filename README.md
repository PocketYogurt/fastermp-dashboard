<h1 align="center">FasterMP Dashboard</h1>

<p align="center">
  <b>A public status page and a browser admin panel for a
  <a href="https://github.com/traidy2222/FasterMP">FasterMP</a> server.</b>
</p>

<p align="center">
  <a href="https://demo.vc1hosting.com"><img
     src="https://img.shields.io/badge/%E2%96%B6%20live%20demo-demo.vc1hosting.com-5b8cff?style=for-the-badge"
     alt="Live demo: demo.vc1hosting.com"></a>
  <a href="https://www.python.org/"><img
     src="https://img.shields.io/badge/python-3.8%2B-3776ab?style=for-the-badge&amp;logo=python&amp;logoColor=white"
     alt="Python 3.8+"></a>
  <a href="#requirements"><img
     src="https://img.shields.io/badge/dependencies-none-31d17f?style=for-the-badge"
     alt="No dependencies"></a>
</p>

<p align="center">
  <a href="https://demo.vc1hosting.com">
    <img src="docs/screenshots/public.png" width="840"
         alt="The public status page - click through to the live demo">
  </a>
</p>

FasterMP (previously SixM) is GTA VI multiplayer, by [traidy2222](https://github.com/traidy2222/FasterMP).
This project is a **wrapper around it, not a replacement** — it bundles none of
FasterMP's code. One Python file sits beside your existing server and gives it a
web front end: a page your players can look at, and a panel where you configure
the server from a browser instead of a terminal.

**Live demo:** <https://demo.vc1hosting.com> — the public page, and the panel
behind it, with a read-only login printed on the page (see
[Demo login](#demo-login)).

```
   Browser ──► sixm-dashboard ──► FasterMP server
              (this project)      (traidy2222/FasterMP, unmodified)
```

## Screenshots

<details>
<summary>Show all screenshots</summary>

The tabs, in the order they appear in the panel:

| Overview | Players |
|---|---|
| ![Overview](docs/screenshots/admin-overview.png) | ![Players](docs/screenshots/admin-players.png) |

| Chat | Console |
|---|---|
| ![Chat](docs/screenshots/admin-chat.png) | ![Console](docs/screenshots/admin-console.png) |

| Server settings | World |
|---|---|
| ![Server settings](docs/screenshots/admin-settings.png) | ![World](docs/screenshots/admin-world.png) |

| Resources | Files |
|---|---|
| ![Resources](docs/screenshots/admin-resources.png) | ![Files](docs/screenshots/admin-files.png) |

| Developers | Branding |
|---|---|
| ![Developers](docs/screenshots/admin-developers.png) | ![Branding](docs/screenshots/admin-branding.png) |

| Admins | Users |
|---|---|
| ![Admins](docs/screenshots/admin-admins.png) | ![Users](docs/screenshots/admin-users.png) |

| Sign in |
|---|
| ![Sign in](docs/screenshots/login.png) |

</details>

## What it does

**The public page** — what you send people who want to join:

* server name, description, online/offline, uptime, build number
* who is connected right now, how long they have been on, and how many slots
  are taken
* the join address, the invite code and the certificate fingerprint, each with a
  copy button
* your logo, community name, tagline and links (Discord, website, …)

**The admin panel** (behind a login) — what you change:

* **Overview** — how many players are on (of the slot limit), CPU, memory,
  storage and load of the machine, the game container's own CPU and memory,
  **Restart** (one button: with players on it warns them and gives 30 s, with
  nobody on it restarts straight away), **Start server** / **Stop server**, a
  delayed restart (`Restart in`), a **watchdog** that restarts a silent server,
  and a log of the last actions taken from the panel
* **Players** — who is on and for how long, kick, ban, announce, **Message**
  and **Warn** a player privately, a **history** of every visit with playtime
  and a note per player, the **ban list** with unban, and who the whitelist
  turned away lately
* **Chat** — the game's chat as it happens, read from the server console
* **Console** — the live server output (pause, filter, hide stats, clear), a box
  to type any console command, and a search over the whole log file
* **Server settings** — everything about the server itself:
  * name, description, tags, max players, welcome message (one Save, restarts)
  * **who can join** — `home`, `friends` or `everyone`, applied live
  * **upstream updates** — check, update, and a schedule for automatic updates
  * **daily restarts** — up to 12 times a day, announced in game
  * **admin tags** — the tag admins show in chat and on nameplates
  * **client builds** — build 193's `same_build`: only games on the server's
    own build get in (off: `min_build` / `old_builds` decide)
  * **free roam and network** — build 193's `wanted`, `idle_heartbeat` and
    `compact_voice` switches
  * **free roam, build 195** — `cops`, the wanted cap `max_wanted`, and the
    parts of an empty world
  * **backups** — snapshots of the server's data, verify and restore
* **World** — traffic and pedestrian density, time, weather, ambient on/off,
  free roam (stars, police, empty world), and nameplates
* **Resources** — every resource in the server's folder, its live status, an
  on/off switch that persists, a restart button, a refresh button and a search box
* **Files** — a file manager for the server's data folder: view, edit, create,
  upload, delete (key files listed, never touched)
* **Developers** — only on an instance with `SIXM_DEV=yes` (admin only): pull
  resource folders from a git repository, with a branch selector and an update
  check
* **Branding** — the panel's appearance (accent colour, text size, typeface),
  upload a logo, set the community name and tagline, add links, and — only on
  an instance with `SIXM_DEMO=yes` — the **Demo login** printed on the public
  page
* **Admins** — the game server's own admin list
* **Users** — accounts for this panel and their roles

Everything is live: the panel polls the server and the public page polls the
panel, so both stay in step without a reload.

Each of those tabs has a section of its own further down, named after the tab
and in the same order, starting at [Overview](#overview).

## Requirements

* Python 3.8+ (standard library only — no pip install, no venv)
* A FasterMP server running in Docker, named `sixm-server` by default
* Linux (it reads `/proc` for the utilisation figures and uses a FIFO)
* `docker` and `openssl` on `PATH`, and the dashboard run as a user that may use
  `docker`

## How it works

FasterMP's server has **no HTTP interface**. Its only live interface is its console:
it reads commands from stdin. So the dashboard needs a way to type into that
console and read what comes back.

The catch is that the console reader stops for good if its stdin reaches EOF —
attaching, typing and detaching leaves the server unable to take any command
until it is restarted. So:

1. **`deploy/console-supervisor.sh`** holds **one** `docker attach` open for the
   whole lifetime of the container, with stdin on a FIFO (`console.in`) and the
   output appended to `console.out`.
2. **`sixm_dash.py`** writes a command into the FIFO and reads the reply from
   the log — one command at a time, under a lock. It never attaches.

```bash
printf 'players\n' > /home/sixm/console.in   # what the dashboard does
tail -2 /home/sixm/console.out
```

For settings the server only reads at boot (name, description, tags, max
players, welcome) the dashboard edits `server.toml` — a section-aware line edit
that leaves the comments and every other key alone — then sends `restart` to the
console and waits for the server to come back. If it does not, the previous file
is put back, so a bad value cannot leave the server down. Everything else
(`who`, time, weather, ambient, traffic, kick, announce) is a console command
that takes effect immediately.

Your FasterMP checkout is never modified, and neither is the upstream project: this
project only reads and edits `server.toml`, reads the build number and the
certificate, and runs your `update.sh` if you have one.

### What the player list means across a restart

The dashboard has no push channel from the server - it asks the console for
`players` every few seconds (and `who`, `world`, `invite` every 30 s). Two
things follow, and both are deliberate:

* **A restart empties the list, it does not carry it over.** The names in a
  reply belong to the container run that answered. As soon as the container
  `StartedAt` changes, `players_now()` stops reporting that list, so a restart
  shows 0 players while the server is down. The next poll - a second or two
  after the console comes back - fills it in again.
* **FasterMP's clients reconnect on their own.** So a restart usually looks like
  2 players -> 0 for a couple of seconds -> the same 2 players back. That is the
  game reconnecting, not a stale list: the server logs `#1 <name> in` again and
  the client reports `ev=back how=link away_s=2`. A player who does not reconnect
  simply never comes back in the list.

Each console ask names the answer it wants (`want="players:"` etc.). The server
streams `[stats] STATS` lines continuously while anyone is connected, and the
console reader returns at the first timestamped line after a command - without
`want` a poll could read a stats line as its answer and briefly report 0 players.

## Install

**1. Have a FasterMP server running.** Follow
[traidy2222/FasterMP](https://github.com/traidy2222/FasterMP) — the usual layout is a
clone at `/home/sixm/src` with the container `sixm-server` running from
`apps/sixm-server/docker/`:

```bash
git clone https://github.com/traidy2222/FasterMP /home/sixm/src
cd /home/sixm/src/apps/sixm-server/docker
docker compose up -d --build
```

**2. Put this dashboard beside it.**

```bash
git clone https://github.com/USER/fastermp-dashboard /home/sixm/dash
cd /home/sixm/dash
cp .env.example .env
chmod 600 .env
$EDITOR .env            # set SIXM_ADMIN_USER and SIXM_ADMIN_PASSWORD
```

**3. Start the two processes.**

```bash
./deploy/dash-start.sh
```

It is idempotent — run it from cron `@reboot` if you like, or use the systemd
units in `deploy/`.

Its "already running" guards are this checkout's **own script paths**
(`/…/dash/sixm_dash.py`), not bare file names. That matters on a host with two
FasterMP servers: a guard of `pgrep -f sixm_dash\.py` matches the *other*
instance's process, so this instance's panel is silently never started — and the
same guard is what a dashboard update re-runs, so the update would leave the
panel down.

**4. Look at it.** `http://localhost:8095` is the public page;
`http://localhost:8095/admin` asks you to sign in with the username and
password from `.env`.

### Behind a TLS reverse proxy

The dashboard speaks plain HTTP and is meant to sit behind a web server. Caddy:

```caddy
sixm.example.com {
    reverse_proxy 127.0.0.1:8095
}
```

nginx:

```nginx
server {
    listen 443 ssl;
    server_name sixm.example.com;
    # ssl_certificate ... / ssl_certificate_key ...

    location / {
        proxy_pass http://127.0.0.1:8095;
        proxy_set_header Host $host;
    }
}
```

Then set `SIXM_LISTEN_HOST=127.0.0.1` in `.env` so the dashboard is only
reachable through the proxy, and leave `SIXM_PUBLIC_HOST` blank so the join
address on the public page is taken from the hostname players use.

> The admin login is a form plus a session cookie, and it is only as private as
> the connection it travels on — terminate TLS in front of it.

## Hosted instances

`SIXM_HOSTING=yes` in the `.env` is for an instance somebody else runs for you -
a hosting panel that pins the dashboard version and takes the snapshots.

| | |
|---|---|
| **Server settings → Dashboard updates** | not shown; `/api/admin/dashboard` and `/api/admin/dashboard/log` answer 404 |
| **Server settings → Backups** | not shown; `GET`/`POST /api/admin/backups` answer 404 |
| **Server settings → Databases** | not shown; `GET /api/admin/databases` answers 404 |
| Everything else | unchanged: the game server's own updates, restarts, players, console, files, tokens |
| The daily snapshot | **still runs.** `backups_tick()` reads `data/backups.json`, which is the host's schedule, and copies off-site as before - hiding the card does not stop a backup being taken |

The flag is read on every request, so editing the `.env` needs no restart.
`HOSTING` (without the prefix) is accepted too.

## Configuration

Everything is optional except the login. Set it in `.env` (see `.env.example`)
or as environment variables, which win over the file.

| Variable | Default | What it is |
|---|---|---|
| `SIXM_ADMIN_USER` | — | **required** — admin panel username |
| `SIXM_ADMIN_PASSWORD` | — | **required** — admin panel password |
| `SIXM_APP_DIR` | `/home/sixm` | where `console.in` / `console.out` live |
| `SIXM_CONTAINER` | `sixm-server` | the server's docker container |
| `SIXM_SRC_DIR` | `$SIXM_APP_DIR/src` | the FasterMP checkout |
| `SIXM_SERVER_TOML` | `$SIXM_SRC_DIR/apps/sixm-server/docker/data/server.toml` | the file the panel edits |
| `SIXM_CERT_FILE` | `sixm-server.cert` beside `server.toml` | certificate to fingerprint |
| `SIXM_BUILD_FILE` | `$SIXM_SRC_DIR/crates/larp-net/src/lib.rs` | where the build number lives |
| `SIXM_UPDATE_SCRIPT` | `$SIXM_APP_DIR/update.sh` | what the Updates button runs |
| `SIXM_VERSION_FILE` | `$SIXM_APP_DIR/version` | what `update.sh` follows: `release`, `fixes`, `development`, a tag, or empty for latest |
| `SIXM_DASH_START` | first of `$SIXM_APP_DIR/dash-start.sh`, `deploy/dash-start.sh` | the start script a dashboard update re-runs |
| `SIXM_RESOURCES_DIR` | `resources` beside `server.toml` | the folder the Resources tab lists |
| `SIXM_DATA_DIR` | `data` beside the script | the panel's own data: branding, activity, schedules, `players.db` |
| `SIXM_LISTEN_HOST` | `0.0.0.0` | address to listen on |
| `SIXM_LISTEN_PORT` | `8095` | port to listen on |
| `SIXM_PUBLIC_HOST` | *(request host)* | address shown to players |
| `SIXM_GAME_PORT` | `30120` | game port, shown to players |
| `SIXM_SERVER_DATA` | the data folder beside the checkout | the server's data folder (`server.toml`, `resources/`, …) |
| `SIXM_DEMO` | *(unset = off)* | `yes` puts the **Demo login** card on Branding and prints that login on the public page |
| `SIXM_DEV` | *(unset = off)* | `yes` adds the **Developers** tab (pull resources from a git repository); admin only, and forces the server's published name to end with ` - Powered by VC1Hosting.com` (in game and on the public page) |
| `SIXM_HOSTING` | *(unset = off)* | `yes` = a host runs this instance: no **Dashboard updates** or **Backups** card, their endpoints answer 404, the daily snapshot still runs ([Hosted instances](#hosted-instances)) |

If `SIXM_ADMIN_USER` / `SIXM_ADMIN_PASSWORD` are unset the panel answers `503`
rather than falling open. Change the password in `.env` and it takes effect on
the next sign-in — existing sessions end with it.

## Sign-in and accounts

`/admin` needs a login. There are two ways in, and they work together:

**Accounts (multi-user).** Accounts live in `data/users.json` and each has a
role:

| Role | Can do |
|---|---|
| `admin` | everything, including the Users tab, the console, updates and the server's start/stop |
| `moderator` | look at everything and moderate: kick, ban, unban, announce, whitelist, player notes |
| `viewer` | look only — every change is refused |

Two reads are admin-only as well: the **Files** tab (the server's data folder)
and the **Developers** tab — a viewer gets a 403 there instead.

* **The first account is an admin.** With no accounts yet, `/admin/login` asks
  you to create it (username, password twice, 10 characters or more).
* Add more people under **Users** in the panel: a username, a password and a
  role. Leaving the password empty on an existing username keeps it.
* There is always at least one admin — the last one cannot be demoted or
  removed. Removing the *only* account is allowed and returns the panel to the
  `.env` login.
* Passwords are stored as pbkdf2-hmac-sha256 hashes with a per-account salt, in
  a `0600` file. A role change applies at the next request; deleting an account
  ends its sessions at once.

**The `.env` login** (`SIXM_ADMIN_USER` / `SIXM_ADMIN_PASSWORD`) keeps working
as a break-glass admin for as long as those two are set — including after
accounts exist, so creating the first account does not sign you out.

Then, for everyone:

* `GET /admin` without a session sends you to `/admin/login`, a normal sign-in
  form. No browser password dialog.
* A successful sign-in sets an `HttpOnly`, `SameSite=Lax` session cookie (7 days,
  `Secure` when the request came over HTTPS). `/admin/logout` clears it and puts
  you back on the public page. Each account has its own session.
* `/api/admin/*` accepts that cookie, or an API token: `Authorization: Bearer
  <token>`, made and revoked on the [Users](#users) tab. Only a hash of the
  token is stored, so the value is shown once. HTTP basic auth still works
  for **reads** - `curl -u user:pass https://sixm.example.com/api/admin/host`,
  any account or the `.env` login - and is refused for anything that changes
  state: mint a token for those.
* The sidebar shows which account is signed in; sign out is the link under it.
* `GET /`, `/api/status`, `/logo` and `/health` need no login.
* A wrong password is answered after a short deliberate delay, but there is no
  real rate limiting — if the panel is on the public internet, put a proxy in
  front of it that has some.

## Overview

Everything at a glance: five metric cards (players on of the slot limit, the
host's CPU, memory and storage, and the game container's own CPU and memory),
then the controls for the server itself, and a log of what the panel has done.

### Start and stop the server

The Overview has **Start server** and **Stop server** beside the **Restart**
button.

**Restart** is one button, and it picks the right restart for the moment: with
players connected it sends `restart`, which warns them in game and gives them 30
seconds (their game reconnects by itself); with nobody on it sends `restart now`,
which skips a warning there is nobody to see. The reply in the *Last action*
card says which one ran.

**Start server** and **Stop server** drive the container (`docker start` /
`docker stop -t 15`): stop is a clean SIGTERM with the 15 second grace, and the
console supervisor waits and re-attaches by itself when it comes back. Nothing
is lost - `server.toml` and the rest live in the volume.

### Watchdog

The console is the server's only interface, so a server that stops answering it
is wedged as far as this panel can tell. The watchdog watches the age of the last
console reply and, with it switched on, restarts the container when that has
been silent for longer than the threshold (90 s by default).

* At most **three restarts an hour**, then it stops trying and says so - a
  genuinely broken server is not restarted in a loop. An hour later it may try
  again.
* While the panel itself is starting up the console has not answered yet, so it
  waits one full threshold before counting that as silence.
* A stopped container is not the watchdog's business: it only restarts one that
  is running.
* Every restart is written to the last-actions log.

### Last actions

Every action the panel runs - restart, who-can-join, kick, announce, a settings
save, an update - is recorded on the server with the time, the arguments,
whether it worked and what the console answered. The Overview card shows the
newest 15; click one open for the full reply.

It lives in `data/activity.json` (last 40 entries), so it is still there after
reloading the page or restarting the dashboard. Before, the card was only ever
filled by the browser tab's own JavaScript, so any reload emptied it.

A settings save is recorded when it *finishes* (it runs in the background), so
the entry carries the final result rather than "writing…". A scheduled update is
recorded as `automatic update`.

## Players

Everything about the people who join is on one tab: who is connected now (with
how long they have been on), announce, kick and ban, the ban list, who the
whitelist turned away, and the history below.

What the list does across a restart - it empties until the next poll, and FasterMP's
clients reconnect by themselves - is in
[How it works](#what-the-player-list-means-across-a-restart).

**Bans and refusals** come from the moderation resource's own commands. The
values come from `bans`, `whitelist` and `whitelist refused` on the console
(cached a few seconds; refreshed at once after a change):

* **Bans** — number, name, date, who banned them and the reason, with **Unban**
  on each. A ban is for the player's key; the reason is shown to them.
* **Turned away lately** — recent whitelist refusals with an **Invite** button
  (`whitelist add r<number>`).

Bans and invitations are FasterMP's own files; this tab reads and changes them
through FasterMP's commands, never by editing the files. Who needs an invitation is
decided by **who can join** on Server settings — FasterMP's own three modes
(`home`, `friends`, `everyone`).

### How long each player has been on

The player list shows a session time per player ("connected 1h 23m"), on the
admin Players tab and on the public page. It comes from the server's own join
line in the console log:

```
23:52:24 192.0.2.10:54062: #16 Mythic (d5b05b66) in; 4 players build=191
```

The newest such line for a player's key is the start of their current session, so
a reconnect starts a fresh one (a dropped link that comes back prints the line
again). The entry is looked up in the log the first time a player is seen and
dropped once they are gone from the player list — nothing is written to disk.

The log line carries a time of day and no date, so the date is inferred: today
at that time, or yesterday when that would be in the future. The container start
bounds it — a session cannot predate the container, so a player who has somehow
been on for more than a day reads as connected since the last start.

`GET /api/status` carries `since` (epoch) and `connected_s` (seconds) on each
player entry, or `null` when the log has no join line for them.

### Player history

Below the live list: every player the panel has seen.

* **Visits** — one row per session (start, how long, `still on` while open).
* **Playtime** — the total across visits, counted to the last time the player
  was seen on the poll (every 5 s).
* **Last seen** and a search box over name or key.
* **A note** per player, saved on the button.

Kept in `data/players.db` (sqlite, standard library) - the dashboard's own file,
separate from anything FasterMP writes. The poller records it: a player who appears
opens a visit, one who goes closes theirs. Deleting the file resets the history.

### Staff tools: private messages and warnings

With the `stafftools` resource running (this repo ships it; install it into the
server's `resources/` folder and `start stafftools`), each connected player gets
a **Message** and a **Warn** button on the Players tab:

* **Message** sends a private notice only that player sees (`Staff: ...`).
* **Warn** sends a private warning (`Warning: ...`) and logs it.

Both send the player's number **and** their short key to the console command, so
a reconnect that reuses a number cannot deliver the message to somebody else -
the resource answers `that player has changed` and the panel shows it. The
commands are console-only (`staffnotice`, `staffwarn`, `staffstatus`); a player's
own client can never choose who is told off.

The same resource adds a **Staff** page to the in-game F3 menu with an *Ask staff
for help* row; pressing it prints `[staff] #7 Name asked for help` on the console,
which the Console tab shows.

## Chat

The Chat tab shows what players are saying. There is no chat API to ask, so the
dashboard reads it the same way it does everything else - from the console log:
the chat resource prints every line it carries, and a tail picks those lines out.

```
22:30:20 [chat] alinolein: gleich da                say (everyone)
22:30:20 [chat] * alice waves                       /me
22:30:20 [chat] alice (near, 2 heard): psst         /l, within 40 m
22:30:20 [chat] server: restarting in 30 seconds    /say
```

* **Whispers (`/w`) never appear.** The game does not print them - upstream's
  own comment: *"Whispers are not logged: they are between the two."* Nothing
  the dashboard can do makes them visible, and that is the right default.
* On start the tail scrolls back through the log until it has the last 500
  messages, so the tab opens with the recent conversation; after that it reads
  what is appended while it runs (one read a second).
* Messages are kept **in memory only** - nothing is written to disk, and a
  restart of the dashboard rebuilds the list from the log again.
* The log line only carries a time of day, so the date shown is inferred: today
  at that time, or yesterday if that would be in the future.
* The list is read-only. Use *Announce* on the Players tab, or `/say` from the
  server console, to speak.

## Console

The Console tab is the server's own output, live. It reads the same log the
chat tail does (`console.out`), keeps the newest 3000 lines in memory, and
polls once a second while the tab is open - the same `docker attach` the
dashboard always holds, never a second one.

* **Pause / Resume** stops the view refreshing; **Clear** empties what is shown
  (the buffer keeps filling).
* **Filter** shows only lines containing the text; **hide stats** drops the
  `[stats] STATS` lines the stats resource streams while anyone is connected -
  they are most of the volume.
* **The command box** types a line into the console: anything FasterMP takes in its
  own window (`help` lists them). Up and Down recall what you sent (kept in the
  browser). Every command is written to the activity log on the Overview.
* **Search the log** greps the whole console file, not just the window on
  screen: newest first, up to 200 matches, reading backwards so it stays fast
  on a log that grows tens of MB a day.

### Console commands it uses

From `help` on the FasterMP console, plus the ones it does not list:

```
who [home|private|everyone]   restart [now|cancel]   players   invite   world
time HH:MM   weather …   ambient on|off   traffic 0..1   people 0..1
admin add|remove <player>    announce <text>    kick|ban #id [reason]
```

`traffic` and `people` are free-roam density caps (0 stops new spawns, 1 is
normal); the panel sets them live *and* writes them to `server.toml` so they
survive a restart. `ambient off` overrides both.

### Machine-readable status (build 192+)

FasterMP 192 answers two commands with one line of JSON instead of text:

```
players --json     {"sixm_status":1,"players":[{"id":7,"name":"Ann","key":"ab12cd34"}]}
resources --json   {"sixm_status":1,"resources":[{"name":"chat","running":true,"version":"1.3","kib":958}]}
```

The panel asks for those first for the player list, the resource list and the
players count, and falls back to the plain-text reply when a server does not
know the flag (the plain form is asked with the same round trip, so an older
build costs nothing extra). The JSON is thinner than the text in two ways it
does not matter for: `description` and whether a resource sends client files
are read from each `resource.toml` on disk instead, and `generation` is shown
only when the text reply supplied it. Names are treated as display text and
short keys as hints, as the docs say.

## Server settings

The longest tab: one card per setting, from the server's name and description at
the top to the backups at the bottom. Some cards rewrite a line in
`server.toml` and restart the server so it picks the change up; the rest are
console commands or schedules the panel keeps. The cards worth explaining have a
section of their own below.

### Admin tags

Build 192 can show a tag in front of an admin's name in chat and on their
nameplate, as `[Admin] Ann: hi`. **Admins → Admin tag** sets where that
starts for every admin (`[admin_tag]` in `server.toml`):

| Setting | `server.toml` | What it does |
|---|---|---|
| Tag | `enabled` (true) | show a tag on admins at all |
| Word | `text` ("Admin") | the word, 1-16 characters |
| Colour | `color` ("red") | `red`, `orange`, `yellow`, `green`, `blue`, `purple`, `pink`, `white`, `grey`, or `#rrggbb` |
| Brackets | `brackets` (true) | `[Admin]` rather than `Admin` |
| Bold | `bold` (false) | bold tag |

It needs the chat resource. Each admin can still change their own tag in the
game with `/tag`, and `/tag reset` goes back to these settings - the panel sets
the starting point, not their choice. A colour the server cannot read or a word
that is empty or too long stops startup, so the panel checks both before it
writes anything.

With the tag on, the line the server prints to its console carries it too:
`[chat] [Admin] Ann: hello`. The Chat tab pulls the tag out and shows it as a
badge in front of the name, so the name stays the name.

### Server settings added by build 193

Build 193 (p11.198) changed who may join and added three switches. None of them
breaks the panel — the console formats and `resources --json` are unchanged —
but four `server.toml` booleans are new and are read at boot. Each is on the
tab it belongs to, with one Save that writes the file and restarts the server
the way the *Server details* card does:

| Setting | server.toml | Default | What it does |
|---|---|---|---|
| **Only this build** | `same_build` | `true` | only games on the server's own build get in; another build is refused, updates itself to this one and joins again. Off lets other builds in, and `min_build` / `old_builds` decide who is warned or refused (setting `min_build` turns `same_build` off by itself) |
| **Wanted levels** | `wanted` | `true` | free roam wanted levels and the stars they bring; off, no stars. Since build 195 the game's own street police are the separate `cops` setting |
| **Idle heartbeat** | `idle_heartbeat` | `true` | a player standing still is passed on 4–5 times a second instead of about 20 |
| **Compact voice** | `compact_voice` | `true` | games that decode Opus get only the Opus part of each voice frame |

**Where they are:** **Only this build** is on *Server settings → Client builds*,
**Idle heartbeat** and **Compact voice** are on *Server settings → Network*, and
**Wanted levels** is on *World → Free roam*.

* The **Client builds** card also shows the installed build, so the rule and the
  number it applies to are in one place.
* With `same_build` on, a player on the old build sees the server's refusal in
  the console (`refused: This server runs FasterMP build 193, yours is build 192…`);
  the game then changes build and rejoins by itself.
* `min_build` and `old_builds` are not editable from the panel — they only
  matter with **Only this build** off, and the card says so; edit them in the
  file (or the Files tab) when you need them.

### Server settings added by build 195

Build 195 (p11.200) adds two free-roam settings (`cops`, `max_wanted`), a
nameplates switch of its own, the server's own anticheat, and splits what an
empty world hides into ten parts. They are read at boot like the rest, so **Save** restarts the server,
and each is hidden on a build that does not have it - the card with it.

| Setting | server.toml | Default | What it does |
|---|---|---|---|
| **Cops** | `cops` | `true` | the game's own police cars and officers on the streets in free roam. Off, every game that knows the setting stops making them and takes away the game's police near it; players are never touched. Wanted levels are separate |
| **Most wanted** | `max_wanted` | `6` | 0–6: the highest wanted level allowed while **Wanted levels** is on. An older game ignores it and keeps up to 6 stars |
| **Empty world parts** | `[empty_world_parts]` | every part on | with **Empty world**: `hide_cash`, `hide_map_icons`, `hide_map_tabs`, `hide_story_feeds`, `block_weapon_wheel`, `block_phone`, `block_shops`, `unlimited_stamina`, `disable_focus`, `unlock_doors`. A part left out of the file stays on, so `empty_world = true` alone is still every part |
| **Show nameplates** | `nameplates` | `true` | names, health and armour over other players' heads, in every game that knows the setting. Off, admins' names go too; a player's own setting can still hide them |
| **Anticheat** | `anticheat` | `off` | the server's own check: `off`, `log` (one `ev=anticheat` line per trigger, player numbers only) or `kick` (also removes the non-admin players it catches). Admins are never kicked; a hit the server cancels (passive mode, safe zones) does not count |

**Where they are:** **Cops**, **Most wanted**, **Empty world** and its parts are
on *World → Free roam*; **Show nameplates** is the *World → Nameplates* card;
**Anticheat** is its own card on *Server settings*.

* `cops` and `wanted` are two settings, not one: a server whose police are
  players turns `cops` off and keeps `wanted` for the stars, which build 194
  could not express.
* `convars`, `convars_players`, `discord.app` and `list.icon` are also new in
  195 and are **not** in the panel: the convars can hold credentials (the docs'
  own example is a MySQL connection string), and the rest are one-time host
  setup. Edit them in `server.toml` or the Files tab.
* `anticheat` takes a string in the file (`"log"`); FasterMP also reads
  `true`/`on` for kick and `false` for off, and the panel writes the string.
* The live console commands `cops on|off`, `wanted max <0-6>`, `nameplates
  on|off` and `anticheat off|log|kick` change the same things until the next
  restart; type them in the **Console** tab.

### Settings that follow the build

The panel keeps no list of a build's settings: what it shows, what it lets you
save, and what it refuses all come from the **installed checkout** — the
`Config` struct in `apps/sixm-server/src/config.rs`, read with `git show` the
way the upgrade route reads the target commit, at the build the **running image**
reports (`sixm-server --version` inside it: the checkout and the image differ
after a pull whose rebuild failed, and then the checkout's settings are not the
ones the server would accept). The optional resources come from the checkout's
`apps/sixm-server/optional/` folder. So a build that adds a setting or an
optional resource needs no change to the panel, and a build that has none of
them simply does not show that row or card.

| Setting | Where | server.toml | Default | What it does |
|---|---|---|---|---|
| **Optional resources** | *Resources → Optional resources* | `optional = ["online"]` | off | one checkbox per folder in `apps/sixm-server/optional/` — what the build offers to install. FasterMP Online is the one that exists today: wallet, levels, jobs, a car dealer and garage, daily tasks |
| **Empty world** | *World → Free roam* | `empty_world` | `false` | free roam with the built-in map icons hidden. Also turns the story entry of the server listing off, and stops the default resources being updated while it is set. Which parts it hides is `[empty_world_parts]` since build 195 (above) |
| **Stream per player** | *Server settings → Network* | `stream_player_kib` | `512` | KiB of the files a server sends (textures) that one player may hold |
| **Stream, server** | *Server settings → Network* | `stream_server_kib` | `4096` | KiB in total across every player |
| **F9 console** (cars / people / moves / code / tests) | *Admins → F9 console* | `[console]` | `all` | who may use each family of the F9 console's tools: every player, admins only (`admins.txt`), or nobody. `cars` is car, share, directcars, drop; `people` is spawn, clone, walker, find, walk, stop, obey, health, del; `moves` is the server's own `tp` and `spawnpoint`; `code` is eval, execute, nui press; `tests` is loopback, fakelook, marker, notice |

A row whose setting the running build does not have is **hidden and left out of
the save**, and the save itself is refused too: FasterMP parses `server.toml`
strictly (`deny_unknown_fields`), so a key the running build has never heard of
stops it starting. The panel says `this server (build N) does not have the
setting <key> - update the server first`.

* Every one of them is read at boot, so **Save** restarts the server.
* An optional resource that is turned on is copied in and started at the next
  boot and the **Resources** tab then lists it like any other. One that is on
  disk but not switched on here answers `online is optional: enable it in
  server.toml and use its exact lowercase name`.
* `optional` is the one key the panel writes as a list; the card shows one
  checkbox per optional resource the build has, and a build with none shows no
  card at all.
* A new build's default resources (`crews`, `events`, `passive`, `sprint` from
  194, for example) are picked up from disk by the **Resources** tab; nothing in
  the panel has to change for them either.

### Upgrade routes (a build change)

A release that changes the **build number** can bring what a rebuild alone does
not: default resources the new build no longer ships, an optional resource to
opt into, a migration script that has to run on the *stopped* server, new
`server.toml` keys. The **FasterMP server updates** card reads all of that from
the target commit (`git show`, so it is known before the checkout moves) and
shows it as an **Upgrade route**:

| what the route reports | read from |
|---|---|
| resources no longer shipped | the diff of `apps/sixm-server/resources/`, the two `DEFAULT_RESOURCES` lists, the instance's own `resources/.bundled.json`, and the release notes' *For hosts* paragraph |
| migration scripts | `tools/stage_*.py` added or changed between the two commits |
| optional resources | new folders under `apps/sixm-server/optional/` |
| new settings | fields of the `Config` struct the panel does not already know |
| upstream's own words | the `## For hosts` section of `.github/release-notes.md` |

**193 → 194** reads: drops `garage`, `jobs`, `progress`; needs
`tools/stage_online.py`; optional `online`; new defaults `crews`, `events`,
`passive`, `sprint`.

What it changes in the panel:

* The **Update** button says **Review upgrade** and stays disabled until
  *I have read this and want to upgrade* is ticked; then it says **Start
  upgrade**. The POST carries the route's id as `ack`, and the panel refuses an
  update whose route was not acknowledged (`review_required`).
* When the route names a migration script, acking is not enough: **Prepare
  upgrade** has to run first. It stops the server, runs the script **from the
  target commit** (the 193 checkout has no such file) with the resources folder
  and a new backup folder beside the data, moves the legacy folders out of
  `resources/` into that backup, and starts the server again. A failure starts
  the server back up and says why.
* **Automatic server updates hold** on a route that needs review - they record
  `held for review (build 194): drops garage, jobs, progress; needs
  stage_online.py` instead of rebuilding. A pin that lands on such a release
  waits for the same review.
* After the rebuild an **Upgrade finished** card lists what is still to do:
  disable resources the new build no longer ships, or a migration that was
  skipped (once `online` has started it will not import the old XP - its import
  slot is already armed as `empty`).

A hop that does not change the build is not a route: the same facts are still
reported as follow-ups, but nothing blocks the update, which is what keeps
automatic updates moving once the build is current.

### Server version

The server is built from the git checkout (`SIXM_SRC_DIR`), so *which version*
is which commit the checkout sits on. On **Server settings**, the *Server
version* card picks it, from one dropdown: **Installed** (build, tag, commit),
**Tracking** (what it follows), and **Run** — three channels, then one line per
published release to hold it there.

| the choice | follows | moves when |
|---|---|---|
| **Release** | the newest published release tag (`p11.199`) | upstream publishes a release |
| **Release + fixes** | the newest commit on `main` that still carries that release's `BUILD` | a fix lands inside the same build |
| **Development** | `origin/main` head | every commit |
| **Hold build N — p11.NNN** | that one tag | never |

* **Why a channel.** FasterMP ships 1–2 releases a day and `main` moves a
  hundred times between them, mostly inside one build. *Release* is quiet
  between releases; *release + fixes* takes the fixes since the tag without
  stepping the build, so players are never asked for a new game mod;
  *development* is everything.
* **Apply** writes the choice and starts `update.sh`, the same script the
  *Update* button runs. Nothing else is a second code path: the image is
  rebuilt and the container recreated (2–3 minutes, players are dropped), and
  the log of that run appears in the card.
* The choice is the one line in `update.sh`'s `version` file beside it
  (`SIXM_VERSION_FILE`, default `<SIXM_APP_DIR>/version`): `release`, `fixes`,
  `development`, or a tag such as `p11.196`. Empty, and the old word `latest`,
  mean *development*. `update.sh` reads it, so the choice holds for every way
  in — the *Update* button, the daily `--check`, the automatic updates.
  `update.sh --version fixes` / `--version release` / `--version development`
  does the same from a shell.
* **How the channels resolve.** *Release* takes the newest tag from the GitHub
  releases API (the newest `p*` tag the checkout knows if the API cannot be
  reached). *Release + fixes* reads the newest release's build, then walks back
  from `origin/main` to the first commit that still carries it — on a release
  day `main` is already the next build, and the walk stops at the last commit
  of the one before it. *Development* is `origin/main`.
* **Held, nothing moves on its own.** With a tag chosen the automatic updates
  return `pinned` and record that in *Last server update attempt*; the
  *FasterMP server updates* card reads `held on build 191 (p11.196)` and the
  sidebar notice stays hidden, instead of offering an update that would undo
  it. The two channels do update like the *Update* button.
* Switching to a tag checks it out detached, so the choice also survives a
  dashboard restart. Going back to a channel checks out `main` again.
* **A build change means the client protocol changed** — players need the
  matching game mod on their side. The card says so before the confirm.
* The list comes from the repository's releases (cached 10 minutes; *Reload
  list* forces it). A tag has to exist — an unknown one is refused with
  `no such release p11.99999`, and the build shown for it is read from that
  tag's own `crates/larp-net/src/lib.rs`, not from the tree that happens to be
  checked out.

### Automatic server updates

This updates the **FasterMP game server**, not the dashboard - the two are separate
on purpose and the cards say so:

| Card on Server settings | What it updates | Restarts |
|---|---|---|
| **FasterMP server updates** | the game server (`update.sh`) | the container, 2-3 min |
| **Dashboard updates** | this panel only (its own git checkout) | the panel, ~2 s |
| **Automatic server updates** | the game server, on a schedule | the container, 2-3 min |

When upstream has something new, a notice appears in the sidebar. There is
**one** notice and it names whichever of the two is waiting:

| what is waiting | the notice reads | the click lands on |
|---|---|---|
| a game server build | *A FasterMP server update is available* | the **FasterMP server updates** card |
| a dashboard commit | *A FasterMP Dashboard update is available* | the **Dashboard updates** card |
| both | *FasterMP server and dashboard updates are available*, with both pairs of versions in the line under it | the **FasterMP server updates** card (the two cards are side by side, so the other is in view too) |

Nothing is waiting → the notice is hidden, and so it is while a server pin is
set or while the dashboard checkout has uncommitted changes (in both cases
there is an update it must not take). Clicking opens **Server settings**, scrolls
straight to that card and gives it a brief outline - on a phone it also closes
the menu drawer on the way. The dashboard check re-runs on a five-minute timer
while the panel is open, so a new dashboard commit is noticed on its own.

On **Server settings**, under *Automatic server updates*: **Run** picks between two
schedules — *at a time of day* (a clock time plus which days) and *every so
many hours* (1–168, counted from the last attempt). They are mutually
exclusive, by construction:

* Only one is in use: the mode that is not selected has its rows dimmed and its
  inputs **disabled**, and `saveAuto` sends only the selected group, so one
  cannot be set while the other is. The values of the inactive group stay in
  the file and come back when you switch back.
* `mode` in `data/autoupdate.json` (`"schedule"` or `"interval"`) is what the
  scheduler reads; the other group's fields are stored but never looked at.
* **Only when empty** (on by default) applies to whichever mode is in use.

Both modes run the same check as *Check for updates* and, **only if upstream
really has something new**, start the same `update.sh` the *Update* button
starts. There is no second code path.

* The scheduler thread wakes every 20 s and looks at the clock in the server's
  **local time**.
* **One attempt per slot.** In clock mode the day is marked once it has run (or
  found nothing to do), so a dashboard restart does not make it fire again;
  enabling after today's slot has passed waits for the next one instead of
  updating the moment you tick the box. In interval mode the attempt is
  timestamped instead, and the next one is that plus the interval — enabling
  or switching mode starts the count from now, not with a run at once.
* **Only when empty** postpones the run while players are connected and retries
  every 20 s, so it happens when the last player leaves — in clock mode until
  midnight, when that day's slot is gone; in interval mode until the server
  empties, since the interval is still running.
* A failed check backs off for 30 minutes, a refused start for 10, rather than
  hammering upstream. Switching mode clears that backoff.
* The schedule lives in `data/autoupdate.json`; the last attempt and its result
  are shown under the controls ("22:57 checked: already up to date",
  "postponed: 2 players connected"). *Next automatic update* reads "due now"
  when a run is being postponed or retried.
* A scheduled run is logged in the same output box as a manual one.

The server's own restart message tells players the game reconnects by itself, so
a scheduled update at 04:00 is a normal FasterMP restart — players who are on are
dropped briefly and rejoin.

### Dashboard updates

The panel is a git checkout of this repository, so it can update itself the
same way the FasterMP server does — on **Server settings**, the *Dashboard updates*
card. A new commit here raises the sidebar notice too (see
[Automatic server updates](#automatic-server-updates) for how the one notice
says which of the two updates is waiting).

| | |
|---|---|
| **Installed** | the commit this panel runs (`git rev-parse --short HEAD`) |
| **Upstream** | the newest commit on `origin/main` of this repository |
| **Status** | `Up to date`, `Update available (N commits)`, `checking...`, or the error |
| **Last update** | from → to and when, read from `data/dashboard-update.json` |
| **Update dashboard** | pulls `origin/main` and restarts the panel |

* **Updating restarts the panel only** — about two seconds. The game server is
  not restarted and no player is dropped: the container keeps running, only
  this process goes away and comes back on the new code.
* It is one `git fetch` + `git merge --ff-only` of this checkout, then a
  detached helper kills this process by PID and runs the instance's
  **`dash-start.sh`** — the same script that started it (`SIXM_DASH_START`, else
  `dash-start.sh` in the app directory, else `deploy/dash-start.sh`). The
  helper's command line does not contain the dashboard's path, so the
  instance-scoped `pgrep -f` guards still work (a start script that greps a
  global pattern finds another instance's process instead).
* **A dirty checkout is refused**, not overwritten: uncommitted changes to
  tracked files stop the update with a message. Local commits (`ahead` of
  `origin/main`) are fine — `--ff-only` only ever moves forward.
* **Each instance updates itself from its own panel.** Every instance has its
  own clone, so there is no shared state and no central trigger: an update
  pushed to this repository shows up on each panel's next check.
* The check runs on demand (**Check for updates**) and at most every 5 minutes
  otherwise (a page left open keeps it current).
* If the panel does not come back after an update, look in `dash.log` — the
  restart helper appends one line there — and run `dash-start.sh` by hand.
* API: `GET /api/admin/dashboard` (status), `GET /api/admin/dashboard/log`,
  `POST /api/admin/dashboard` with `{"op": "check"}` or `{"op": "update"}`
  (admin).

### Daily restarts

On the Server settings tab: up to 12 times a day (server local clock, comma separated),
with an optional in-game announcement 30, 15, 10, 5, 2 and 1 minute before.
At the time the stock `restart` goes to the console - the one that warns
players for 30 seconds and stops cleanly, so their game reconnects by itself.

* One restart per configured time per day; the day is remembered so a panel
  restart does not repeat it.
* **Cancel a countdown** sends `restart cancel`.
* A delayed restart is also on the Overview (`Restart in`: `90` seconds or `5m`
  minutes, an hour at most).
* This is separate from the automatic **update** schedule: that one looks for a
  new build, this one only restarts.

### Backups

Not shown when the instance is **hosted** (`SIXM_HOSTING`, see [Hosted instances](#hosted-instances)): the host's panel takes the snapshots and the dashboard only carries them out.

Snapshots of the server's data directory, under `data/backups/<id>/`: the files
plus a manifest with a SHA-256 for each of them. Covered: `server.toml`,
`admins.txt`, `names.txt`, `bans.json`, `whitelist.json`,
`whitelist-enabled.json`, `sixm-server.character-names.json`, `sixm-server.key`,
`sixm-server.cert`, `sixm-server.cert.key`, `resources/` and `data/` when present.

* **Create snapshot now** takes a manual one. **Verify** re-hashes every file and
  says which one differs. **Delete** removes it.
* **Restore** puts a snapshot back over the data directory, replacing each
  covered path (so files added inside `resources/` later are removed too). It
  refuses while the server is running, refuses a snapshot that does not verify,
  and takes a **pre-restore** snapshot of the current state first so the restore
  can be undone.
* **Daily backup** — a time (UTC) and how many automatic snapshots to keep
  (all, 7, 14 or 30). Manual and pre-restore snapshots are never rotated away.
  At the time the server is announced, stopped, snapshotted and started again.

A snapshot contains the server key, so `data/backups/` is mode `0700`. Keep a
copy off the machine as well - see the next section.

### Off-site copy

With `SIXM_BACKUP_SMB` set, every snapshot is also packed to one `.tar.gz`
(the folder and its manifest) and copied over SMB/CIFS with `smbclient`, into a
per-instance subfolder of that share:

```
SIXM_BACKUP_SMB=//192.168.1.203/lanstorage_01/Media/VC1Hosting/Instance Backups
SIXM_BACKUP_SMB_NAME=myserver        # default: the folder above this checkout
# SIXM_BACKUP_SMB_USER=user         # only if the share needs a login
# SIXM_BACKUP_SMB_PASSWORD=secret
```

* The archive name is `<name>-<snapshot id>.tar.gz`, so it sorts by time.
* After the `put` the archive is **read back off the share and re-hashed**: a
  copy that did not arrive whole is reported as a failure, not assumed good.
* The result goes into `backups.json` and is shown in the Backups card
  (**Off-site copy** / **Last off-site**) and in `/api/status` under `backup`,
  so the instance panel can show it per server.
* The daily run pushes right after a successful snapshot; **Create snapshot
  now** does too. `POST /api/admin/backups {"op": "offsite"}` re-pushes the
  newest snapshot by hand (add `"id"` to pick one).
* Old archives on the share are not deleted by the panel - prune them there.

### Databases

FasterMP gives each resource a SQLite file of its own at
`data/db/<resource>.db` (the `save` resource keeps one, and so does FasterMP
Online), and takes a daily copy of each into `data/backups/<resource>/`. The
**Databases** card lists both, read from disk, with three buttons that ask the
server to do the work:

| Button | Sent to the console | What it does |
|---|---|---|
| **Back up now** | `db backup <resource>` | a fresh snapshot beside the file |
| **Export .sql** | `db export <resource>` | a `.sql` dump of that database |
| **Restore** (per snapshot) | `db restore <resource> <snapshot.db>` | puts a snapshot back; FasterMP refuses while a resource is holding that file |

The panel never opens a database. FasterMP owns those files, keeps a lease on
one while a resource is using it, and runs every job on its own worker, so the
card only sends the console command and shows the reply. The job's own answer
is printed in the **Console** tab: `database job queued; see server log` first,
then `db save.db 12288 bytes; last backup: …` and the table names. A restore of
a database nothing is using is all that usually needs; anything else, edit the
resource or stop the server first.

* **PostgreSQL:** with `[database] url` in `server.toml` there is nothing in
  `data/db` — each resource gets a schema of its own — and FasterMP's console
  answers `not with PostgreSQL: use its own tools (psql, pg_dump, pg_restore)`.
  The card says so, shows no buttons and the panel cannot see that data at all;
  back it up with `pg_dump`.
* The daily snapshot is FasterMP's own ([database] `daily_backup`, on by
  default). **Back up now** is for when you want one straight away.
* The panel's **Backups** card already carries these files: its snapshot roots
  include `data`, so `data/db` and `data/backups` travel with every snapshot
  and with its off-site copy.
* The card is admin-only, and like **Backups** and **Dashboard updates** it is
  neither served nor answered in hosting mode (`SIXM_HOSTING=yes`).

## World

Two cards. **Traffic and pedestrians** sets how dense the free-roam traffic and
pedestrians are - applied to the running server and written to `server.toml` so
it survives a restart. **Time and weather** sets the in-game clock, the weather
and whether ambient traffic runs at all.

## Resources

The Resources tab lists everything in the server's `resources` folder and
gives each one a switch.

| | |
|---|---|
| **Status** | `running` / `stopped`, from the console's `resources` command (asked every 30 s and straight after a change) |
| **Switch** | writes `autostart` in that resource's `resource.toml` **and** sends `start <name>` / `stop <name>` to the console, so the change is immediate and survives a restart |
| **Row** | name, version, description, memory and generation while running |
| **Search** | narrows the list as you type — each term must match the name, the description or the version (space-separated terms all have to match) |

`autostart = true` (the default when the line is absent) is what makes FasterMP load
a resource at boot; `autostart = false` keeps it off. The dashboard edits only
that one line — the rest of `resource.toml`, comments included, is left alone.

* Turn a resource **off** and it is stopped now *and* left out of the next boot.
* Turn it **on** and it starts now *and* loads at boot from then on.
* With the server down the tab still lists what is on disk and says so — live
  status and the immediate start/stop are unavailable, but the switch still
  edits `autostart`.
* A FiveM-style resource (`fxmanifest.lua`, no `resource.toml`) is listed but has
  no switch — FasterMP's `autostart` does not exist for it.

Stopping a resource that other things depend on is up to you: stopping `chat`
takes the chat box away, stopping `voice` the proximity voice.

**Refresh** (beside the search box) sends the console's `refresh` — the server
re-reads its resources folder — then asks for the list again, so a resource
that was put there outside the panel (or deleted) shows up with its live
status. It is `POST /api/admin/resources` with `{"op": "refresh"}`. With the
server down it only re-reads the inventory on disk.

## Files

The **Files** tab is a file manager over the server's data folder — what the
container sees as `/data` (`SIXM_SERVER_TOML`'s directory): `server.toml`,
`admins.txt`, the `resources` folders and the `store.json` files they keep, the
certificate.

| | |
|---|---|
| **Open / Up / Reload** | walk the folder; the path is shown at the top |
| **View** | a text file's contents under the list, in a `pre` box |
| **Edit** | the same box becomes a textarea with **Save** / **Cancel** (files up to 256 kB, the read limit) |
| **New file / New folder** | named in the box beside the buttons, created in the folder that is open |
| **Upload** | one or more local files, put into the folder that is open; a name that is already there is replaced |
| **Delete** | a file, or a folder and everything in it, after a confirm |
| **FTP** | opens a card with this instance's SFTP account details - see below |
| **Export** | zips the whole data folder (every depth) and downloads it as `<name>-files-YYYYMMDD-HHMM.zip`; `.key` files are left out, as they are from every other action here - `GET /api/admin/files/export?keys=1` includes them for a migration |

Admin only, for writing as well as reading: a viewer gets 403 from every
`/api/admin/files*` route.

### FTP (SFTP)

Each instance has its own SFTP account, for managing the same folder with a
real file-transfer client (FileZilla, WinSCP, Cyberduck, `sftp`). **FTP** on the
Files tab opens a card with the details: protocol, host, port, username,
password and the path it lands in. **Copy details** puts the whole block on the
clipboard (on a plain-http page, where there is no clipboard, the block is
shown beside the button to copy by hand).

| | |
|---|---|
| Protocol | SFTP (SSH), password only |
| Host | the instance's own hostname (`SIXM_PUBLIC_HOST`), port 2222 |
| Username | the instance name - unchanged for the life of the instance |
| Path | the server's data folder, starting at `/data` |
| What it sees | that one folder; it is chrooted, so a `..` goes nowhere else |

* The account is made on the host by `deploy/sixm-sftp-account.sh` (installed as
  `/usr/local/sbin/sixm-sftp-account.sh`), which the instance panel runs when it
  creates an instance. It adds a host user named after the instance, writes
  the details to `data/ftp.json` (0600) and gives the account a chroot
  (`/home/sftp/<name>`) holding a bind mount of the data folder - the instance
  root is not a chroot sshd would accept, and it holds the panel's `.env`.
* One `sshd` on port 2222 (`sshd-sftp.service`) serves every account: no shell,
  no forwarding, `internal-sftp` forced, one group for all of them.
* `GET /api/admin/ftp` is **admin only** (it carries the password) and reads
  `data/ftp.json`. No account for the instance yet: the card says so instead
  of showing empty fields.
* The password is generated once and kept; `sixm-sftp-account.sh add <name>
  <data> <dash data> --rotate` makes a new one (the card reads it back from
  `ftp.json`).
* **On the host** the pieces are: the `sshd-sftp.service` unit (in `deploy/`),
  `/etc/ssh/sshd_config_sftp` (written by the script: the globals, then one
  `Match User <name>` with the chroot and `internal-sftp`), `ssh_port_t` on
  2222 (`semanage port -a -t ssh_port_t -p tcp 2222`), a firewalld rich rule
  for 2222/tcp from the reverse proxy (10.10.0.1), the `sixm-sftp-binds`
  helper as the unit's `ExecStartPre`, and one edge01 DNAT line
  (`--dport 2222 -j DNAT --to-destination 10.10.0.4:2222` plus the matching
  FORWARD accept, live and in `rules.v4`).

* **A `.key` file is listed, never read, written or deleted** — the row shows a
  `key` tag and no buttons at all, and the API answers `a key file is listed but
  never shown` / `a key file is never written from the panel` / `a key file is
  the server's identity`. The private key stays private.
* **Nothing outside the folder can be named.** Every path is resolved and
  checked against the data folder, so a `..` or a symlink pointing elsewhere is
  refused (`not a path inside the server's data folder`) and a symlink out of
  the tree is not listed at all.
* **Writes keep their owner.** A saved or replaced file keeps the ownership and
  mode it had; a new file takes the ownership of the folder it is in (so
  everything under `resources/` stays owned by the container's account, which is
  what a resource needs to write its own `store.json`). Writes go through a
  temporary file in the same folder and one rename — a save cannot leave half a
  file.
* Under `resources/`, every change is followed by the console's `refresh`, so
  the server picks the folder up at once. Deleting a resource folder stops that
  resource first.
* Limits: 256 kB shown, 1 MB per save or upload, a text file must not contain a
  NUL byte (so a binary file cannot be saved by accident), 400 entries listed
  per folder ("and N more not shown"). The data folder itself and the top-level
  `resources` folder cannot be deleted — delete what is inside them instead.
* `GET /api/admin/files?path=` lists a folder, `GET /api/admin/files/read?path=`
  returns one file's text; `POST /api/admin/files` takes
  `{"op": "write", "path", "text"}`, `{"op": "create", "dir", "name", "kind"}`
  or `{"op": "delete", "path"}`; `POST /api/admin/files/upload?path=&name=` takes
  the file itself as the request body.

## Developers

For resource development: point the panel at a git repository, pick a branch,
and a **Pull** copies the resource folders out of it into the server's
`resources` folder. Push to the repository, press Pull — nothing to upload by
hand. Off unless the instance asks for it:

```bash
SIXM_DEV=yes        # in the .env. Absent / no: the Developers tab does not exist
```

The tab is **admin only** (it reads and writes a git checkout), and without the
flag the endpoints answer 404 and the tab is not in the served page at all.

The same flag puts a credit on the server title: with `SIXM_DEV=yes` the
server is published as `<name> - Powered by VC1Hosting.com` — in the game's
server browser and on the public page. The game advertises the name from
`[list] name` in `server.toml` and reads it at boot, so the credit has to
sit in that file: the panel writes it in and restarts the server once when
the flag and the file disagree, and takes it back out again when the flag
goes off (both are announced in game and logged as `name credit: …`).

The **Name** field on Server settings is still the operator's own name —
the panel shows and saves the bare name and adds the credit on the way
into the file, so it never has to be typed and never appears twice; the
card says so while the flag is on. `GET /api/status` reports both: `name`
is the operator's own name and `public_name` is the published title.
Unset / `no` and the name is exactly what the operator set.

| field | what it is |
|---|---|
| **Repository** | `https://…` (or `git@…`). A clone of it lives in `<data dir>/dev-src` |
| **Branch** | the branch to follow; blank means the repository's own default. **List branches** asks the remote |
| **Folder** | where the resource folders are inside the repo; blank means the repository root |
| **Token** | optional, for a private repository. Stored in `dev.json` (0600) and never sent back to the page — the box says one is saved. **Forget token** removes it |

A folder counts as a resource when it has a `resource.toml` (or a
`fxmanifest.lua` / `__resource.lua`) inside it — the same rule the Resources
tab uses.

**Pull** does the whole cycle: fetch, check out the branch (a hard reset to the
remote — the repository is the source of truth), copy every resource folder
over the one in `resources/`, then tell the server to re-read the folder and
restart the resources it actually changed. A resource whose `resource.toml`
says `autostart = false` is **left off** unless it was already running — a
template folder is not loaded just because it was pulled
(`…; left off - xel_template (autostart = false)`). A resource the repository no longer
has is removed from the server too. What changed is in the toast and in *Last
pull*: `main @ 1cb6fcf - 2 resources (updated devtest, same devtest2)`. If a
resource will not start, the message says so with the server's own reason
(`did not start - devbad: resource.toml: TOML parse error …`).

`GET /api/admin/dev` is the state, `POST /api/admin/dev` takes
`{"op": "pull"}`, `{"op": "check"}`, `{"op": "branches"}`, or the settings
(`repo`, `branch`, `subdir`, `token`, `clear_token`).

* **Check for updates**, and a check every 10 minutes in the scheduler: asks
  the remote for the branch head and counts what is missing
  (`Update available (2 commits)`). A commit on the branch therefore also shows
  up without pressing anything.
* Changing the repository or the branch forgets the old copy, the old
  `installed` list and the last-pull line (they belonged to what was replaced).
* A pull replaces the folder, so a local edit to a pulled resource is lost —
  that is deliberate: make the change in the repository.
* `resource.toml` accepts only its own keys (`description`, `version`,
  `server_scripts`, `client_scripts`, `files`, `ui_page`, `autostart`,
  `voice`): an unknown one is a parse error and the resource will not start.
* A resource can write **outside its own folder** — into the server's data
  folder (`data/…`) — and a removal only takes `resources/<name>`. Check what
  a resource created before you assume it is gone (a pulled framework may keep a
  database under `data/`).
* A real example that works as-is: `https://github.com/xel-framework/xel` with
  **Folder** `resources` — ten `xel_*` resources, all of them start, and the
  whole pull (clone, copy, ten restarts) takes about six seconds. Two of its
  resources talk to the platform: `xel_chat` says the built-in `chat` also runs
  (two chat boxes) until `chat` is stopped and set `autostart = false`.

## Branding

What the pages look like: the panel's own appearance (accent colour, text size,
typeface), the logo, the community name and tagline, and the links on the public
page - plus, on an instance with `SIXM_DEMO=yes`, the demo login printed there.

### Appearance

**Branding → Appearance** sets the panel's accent colour, text size (13-18 px)
and typeface (Outfit, system sans, serif, monospace or rounded); **Defaults**
puts back the dusk theme - teal `#2fe6d2`, 15 px, Outfit. It is stored in
`settings.json` and applied as a CSS override on every page, so it is one look
for everyone who signs in - like the logo.

### Demo login

Everything in this section is **off unless the instance asks for it**:

```bash
SIXM_DEMO=yes        # in the .env. Absent, no, 0 or empty: the Demo login
                     # card is not served at all and the keys are not accepted
```

With `SIXM_DEMO=yes`, **Branding → Demo login** takes a username and a password.
With both filled, the *public* page prints them next to a link to the panel:

> **Live demo** - sign in to the admin panel as `demo` / `…` - view only -
> **Open the panel →**

Either box empty and the line is not shown either. Without `SIXM_DEMO=yes` the
card is not in the page markup, `demo_user` / `demo_pass` are not in
`/api/status` and the branding POST ignores them — an ordinary deployment
carries none of this. The flag is read from the `.env` like everything else, so
flipping it takes effect without a restart.

It is only the line of text. The account itself is made on **Users** and should
be given the **viewer** role, which can read everything and change nothing:

| what a viewer can do | what it cannot |
|---|---|
| every page and every read endpoint - status, players, chat, console output, resources, files, history, backups list, the update cards | **every write**: actions (restart, announce, kick, ban, who, world, console commands), server settings, branding, appearance, backups, users, files, resource switches, restarts, the update buttons |

The panel enforces that per request, not in the page: a `viewer` session gets a
`403 "your role (viewer) cannot do that"` on every one of those endpoints, so
hiding the buttons would change nothing even if it could be bypassed.

## Admins

`admins.txt` - who may run admin commands **in the game**: a player name or
`#id`, with **Add admin** and **Remove**. This is the game server's own list and
has nothing to do with signing in to this panel (that is the Users tab).

## Users

Who may sign in to this panel: the account list and the form to add or change
one. The roles and how the first account and the `.env` login work are in
[Sign-in and accounts](#sign-in-and-accounts).

**API tokens** are made here too: a label, the account the token acts as (or
the `.env` login), then *Create token*. The value is shown once - only its
sha256 is kept, in `data/tokens.json` - and is sent as
`Authorization: Bearer <token>` on `/api/admin/*`. A token follows its
account's role, so changing a role or deleting the account changes what the
token can do at once; *Revoke* stops it immediately.

## Endpoints

| | | |
|---|---|---|
| `GET /` | public | the status page |
| `GET /api/status` | public | the same data as JSON; `name` is the operator's own name and `public_name` the published one (credited when `SIXM_DEV=yes`) |
| `GET /logo` | public | the uploaded logo |
| `GET /health` | public | `{"ok": true}` |
| `GET`/`POST /admin/login` | public | sign-in form |
| `GET /admin/logout` | public | clears the session, back to `/` |
| `GET /admin` | login | the admin panel |
| `POST /api/admin/action` | login | `{"action": "...", "args": [...]}` |
| `GET /api/admin/config` | login | progress of a background settings save |
| `GET`/`POST /api/admin/branding` | login / admin | logo, community name, links, demo login |
| `GET /api/admin/host` | login | CPU, memory, storage, container usage |
| `GET`/`POST /api/admin/update` | login / admin | upstream version check, run the update |
| `POST /api/admin/upgrade` | admin | the upgrade route: `{"op": "prepare"}` runs the migration on the stopped server, `{"op": "handled", "what": ...}` clears a follow-up |
| `GET`/`POST /api/admin/autoupdate` | login / admin | the update schedule (`mode` = `schedule` or `interval`, `interval_hours`) |
| `GET`/`POST /api/admin/dashboard` | login / admin | this panel's own update: status, `{"op": "check"|"update"}` |
| `GET /api/admin/dashboard/log` | login | log of the dashboard update |
| `GET`/`POST /api/admin/versions` | login / admin | installed build, the channel (`release` / `fixes` / `development` / a tag), the release list; POST `{tag}` sets the channel or holds a tag and rebuilds |
| `GET /api/admin/chat?since=` | login | the game's chat (`since` = last seq seen) |
| `GET /api/admin/console?since=` | login | console output (tail; `since` = line number) |
| `POST /api/admin/console` | admin | `{"command": "..."}` — type into the console |
| `GET /api/admin/console/search?q=` | login | search the whole console log file |
| `GET /api/admin/moderation` | login | bans, whitelist, invitations, refusals |
| `GET`/`POST /api/admin/restarts` | login / admin | the daily restart schedule |
| `GET /api/admin/history?q=` | login | known players, playtime, notes |
| `GET`/`POST /api/admin/users` | admin | accounts and roles |
| `GET`/`POST /api/admin/tokens` | admin | API bearer tokens: list, create (shown once), revoke |
| `GET /api/admin/history/visits?key=` | login | one player's visits |
| `GET`/`POST /api/admin/watchdog` | login / admin | the hang watchdog |
| `GET`/`POST /api/admin/backups` | admin | snapshots: create, verify, restore, delete, schedule, offsite |
| `GET /api/admin/databases` | admin | the resource SQLite files in `data/db` and the server's own snapshots; 404 in hosting mode |
| `GET`/`POST /api/admin/appearance` | login / admin | accent colour, text size, typeface |
| `POST /api/admin/history` | moderator | save a player note |
| `GET /api/admin/activity?limit=` | login | the last actions the panel ran |
| `GET`/`POST /api/admin/resources` | login / admin | list resources, turn one on or off |
| `GET /api/admin/ftp` | admin | the instance's SFTP account (protocol, host, port, user, password, path) |
| `GET /api/admin/files?path=` | admin | list a folder of the server's data folder |
| `GET /api/admin/files/read?path=` | admin | one text file from it (.key never) |
| `GET /api/admin/files/export` | admin | the whole data folder as a zip (add `?keys=1` to include .key files) |
| `GET /api/admin/update/log` | login | log of the running update |
| `GET`/`POST /api/admin/dev` | admin | resource repository: state, `{"op": "pull"|"check"|"branches"}` or the settings — only with `SIXM_DEV=yes` (404 otherwise) |

## On a phone

Under 900 px the sidebar is a **slide-in drawer** rather than a strip across the
top: a menu button in the header opens it, and tapping a tab, tapping outside
it or Escape closes it. The drawer scrolls on its own if the list is long, and
the page behind it does not scroll while it is open. Above 900 px the sidebar is
the usual fixed column.

The public page and the sign-in page are single-column at that width already.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Panel answers 503 | `SIXM_ADMIN_USER` / `SIXM_ADMIN_PASSWORD` not set |
| Sign-in form comes back after a while | the 7-day session expired; sign in again |
| Public page shows the server Offline but it is running | wrong `SIXM_CONTAINER` name |
| "no reply from the server console" | the supervisor is not running, or the console died — restart the container, the supervisor re-attaches |
| Host figures show `-` | the dashboard cannot read `/proc` (not Linux) or `docker stats` failed |
| Saving settings restarts the server | expected: name, description, tags, max players and welcome are read only at boot |
| Address on the page is wrong | set `SIXM_PUBLIC_HOST` |

Check the supervisor is alive and the console still answers:

```bash
pgrep -af console-supervisor
printf 'players\n' > /home/sixm/console.in && tail -2 /home/sixm/console.out
```

## Making changes

**Test first, then push.** The checkout the panel runs from *is* the file you
edited — `dash-start.sh` starts `sixm_dash.py` from this directory — so what
you edit, restart and check is by definition what you commit. There is no CI
here (no `.gitea/`, no `.github/`): nothing runs the code after a push, so the
proof has to come before it.

1. edit `sixm_dash.py`
2. `python3 -m py_compile sixm_dash.py`
3. restart the panel and exercise the real path — the HTTP endpoint, the page
   as served, the console command the change sends
4. fix what that finds; commit only once it passes
5. `git push origin main` in the same session, then check
   `git log --oneline -1 origin/main` is the commit you just made

Why that order:

* **A push is only a copy.** `origin` is the repository this checkout came
  from, on another host. Pushing first would mean testing the same file on
  the same host anyway, just with unproven code already on the remote.
* **The working tree is the deployment.** A commit is exactly the bytes that
  were run and checked, which is what makes the history worth reading — a
  message like "validated against the loader rules" was written after a bad
  zip was actually refused, not before.
* **The one cost** is the window between commit and push: a host that died
  there would leave the work only in this directory's `.git`. Keep the window
  short by committing and pushing together — never leave a ready change
  sitting local.

Two cases that get said out loud rather than assumed:

* A change that cannot be checked without a restart or dropping players (a
  setting that restarts the server, a version pin, an update) — do not push it
  as verified; say so, and let the operator run it first.
* After any `git pull` in this directory, check `HEAD` against `origin/main`
  before believing the running code is the new code. A stale checkout has
  already been built once under the impression a fix was in.
* If this checkout pushes to a **different remote than it fetches from** —
  a private copy that mirrors to a public one — `git push` goes to the push
  target and `origin/main` only catches up when the mirror runs. Check the
  commit reached `origin/main`; do not assume the push was the last step.
  And keep branches you would not publish out of that copy: a mirror
  copies **every** branch, not just the default one.

The same applies before cloning for a second instance: if
`origin/main..main` is not empty, push first.

## Repository layout

```
sixm_dash.py                      the whole dashboard: pages, API, console bridge
AGENTS.md                         the map for a new contributor or agent: the
                                  estate, the invariants, the traps, the testing
                                  paths. Read it before editing sixm_dash.py
tools/agent-checks/               the testing paths it describes: panel_state,
                                  render_page, check_page.js (Chromium),
                                  validate_paths, deploy_panels.sh
deploy/console-supervisor.sh      holds the one long-lived docker attach
deploy/dash-start.sh              starts both processes, idempotent
deploy/sixm-dashboard.service     example systemd units
tools/near-probe.py               asks the game server for its own server-list
                                  entry — the honest check that a saved name or
                                  description really reached the game
docs/screenshots/                 the images in this README
companion/stafftools/             optional in-game resource: F3 "ask for help",
                                  private notices and warnings
deploy/sixm-sftp-account.sh       makes an instance's SFTP account on the host
                                  (user, chroot, sshd config entry, ftp.json)
data/ (not in git)                the panel's own files: settings.json, activity.json,
                                  autoupdate.json, restarts.json, watchdog.json,
                                  backups.json, backups/, dashboard-update.json,
                                  players.db, users.json, tokens.json, session.key,
                                  ftp.json (the instance's SFTP account),
                                  a logo,
                                  and - with SIXM_DEV - dev.json and dev-src/;
                                  dash-restart.sh is the helper a dashboard
                                  update writes
.env.example                      configuration reference
```

## Notes

* The panel and the game server edit the same `server.toml`, so keep manual
  edits simple — the panel rewrites one line per setting and keeps your comments.
* A bad value is rolled back: after a restart the panel waits for the container
  and the console to answer, and puts the previous file back if they do not.
* Uploaded logos are raster only (PNG/JPEG/WEBP/GIF, 512 kB max) — an SVG can
  carry script and would be served from the same origin as the panel.
* The screenshots above are from a demo deployment; the address and invite code
  in them are placeholders.

## Credits

* **FasterMP** — [traidy2222/FasterMP](https://github.com/traidy2222/FasterMP). This project
  is a wrapper around it and bundles none of its code.
* The console and FIFO approach exists because of how FasterMP's console works; see
  `deploy/console-supervisor.sh` for the reasoning in full.
