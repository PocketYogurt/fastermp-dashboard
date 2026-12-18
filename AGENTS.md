# AGENTS.md — working on the FasterMP dashboard

For an agent (or a person) picking this repo up cold. `README.md` is the
reference for *what the panel does*; this file is the map, the invariants and
the traps that have already cost time. Read both before editing.

## What this is

`sixm_dash.py` is the whole panel: the public status page, the admin panel, the
JSON API and the console bridge to a FasterMP game server in Docker. One file,
Python 3.9 standard library only, threads, no framework, no build step. ~9,000
lines, of which `ADMIN_HTML` is one enormous string literal.

### Where the truth is

| what you want | read |
|---|---|
| behaviour of every tab and card | `README.md` (sections are the tabs) |
| how to make and push a change | `README.md` → "Making changes" |
| what is in the tree | `README.md` → "Repository layout" |
| the fleet: instances, hosts, runbooks | Gitea `admin/sixm-instances` → `instances.md` |
| upstream FasterMP (settings, hosting) | github.com/traidy2222/FasterMP → `docs/hosting/*` |

## The estate (2026-12-18)

Host **game01** = `10.10.0.4`. Everything below lives there.

| instance | root | panel | container |
|---|---|---|---|
| original | `/home/sixm` | :8095 | `sixm-server` |
| demo | `/home/sixm/instances/demo` | :8098 | `sixm-demo` |
| faiz | `/home/sixm/instances/faiz` | :8100 | `sixm-faiz` |
| faux | `/home/sixm/instances/faux` | :8101 | `sixm-faux` |
| xel | `/home/sixm/instances/xel` | :8102 | `sixm-xel` |
| cam | `/home/sixm/instances/cam` | :8103 | `sixm-cam` |
| rym | `/home/sixm/instances/rym` | :8104 | `sixm-rym` |

Per instance root:

- `dash/` — **this repo**, one checkout per instance. The panel runs
  `sixm_dash.py` straight out of it, so the working tree *is* the deployment.
- `dash/.env` — settings (`SIXM_ADMIN_USER`/`SIXM_ADMIN_PASSWORD`,
  `SIXM_LISTEN_PORT`, `SIXM_CONTAINER`, `SIXM_SERVER_DATA`, `SIXM_RESOURCES_DIR`,
  `SIXM_UPDATE_SCRIPT`, `SIXM_DEV`, …). The admin pair is read per request;
  `users.json` accounts live under `dash/data/`.
- `src/` — the FasterMP checkout the server image is built from.
- `data/` — the server data volume: `server.toml`, `resources/`, `admins.txt`,
  `data/db/`. For the original it is `src/apps/sixm-server/docker/data`.

Start or restart a panel: kill its `sixm_dash.py` pid, then
`bash <root>/dash-start.sh` (instance-scoped and idempotent). Do **not** run
`deploy/dash-start.sh` by hand — its pgrep guards are global, so a second
console supervisor can be spawned. `console-supervisor.sh` is the single
long-lived `docker attach`; never attach a second one.

## Rules that are not negotiable

1. **Test first, push second.** There is no CI: the checkout is what runs, so
   what you edited, restarted and checked is by definition what you commit.
   `python3 -m py_compile sixm_dash.py` is the floor, not the test.
2. **Do not restart a game server or save a setting on a shared instance
   without asking.** A save writes `server.toml` and restarts the container
   (~35 s, players dropped). Back the file up first and restore after.
3. **`git push gitea`** (the real remote), then confirm `origin/main` moved:
   `origin` is the GitHub mirror and only catches up when the mirror runs.
   `git fetch origin` and compare the sha before believing it.
4. **After any `git pull`, check `git log --oneline -1`** against what you
   expected. A stale checkout has already been built once as if a fix was in.
5. **Customer instances are read-only** (faiz, faux, xel, cam, rym). Their
   `.env` has no admin account on purpose — do not create one.

## Invariants — the traps that actually cost time

### 1. `data-field` must be a **panel field name**, not a toml table

`knownField()` (in the page JS) tests the attribute against `KNOWN_FIELDS`,
which the server fills from `known_panel_fields()` — the `CONFIG_FIELDS` keys
whose top-level toml key the build has. `empty_world_parts` is a **table**;
writing `data-field="empty_world_parts"` matches nothing and silently hides
those rows. Rows that belong to one table must list the field names:
`data-field="hide_cash,hide_map_icons,…"` (comma list, any match shows the row).

### 2. A card whose every control is hidden must carry `data-field` itself

`applyKnownFields()` only touches `[data-field]` elements. A card that has no
attribute of its own stays visible with zero controls and a Save that posts
`{}`. Give the card `data-field="<field>"` as well as its row. This has bitten
the Nameplates and Anticheat cards.

### 3. The settings gate reads the RUNNING image, not the checkout

`known_config_keys()` → `running_build()` (`docker run --rm --entrypoint
sixm-server <image> --version`, cached by image id, a failed probe is **not**
cached) → `_running_rev()` maps that build to its release tag (`p11.199` for
194) → `config.rs` is read at that tag. With build == checkout it reads `HEAD`.
A src ahead of its image on the *same* build is still a hole; it is harmless
today because no commit since `p11.200` touches `config.rs`.

### 4. FasterMP refuses unknown `server.toml` keys at boot

`deny_unknown_fields`: writing a key the running binary has never heard of
stops the server starting. `unknown_config_fields()` is the guard — it must be
called before anything is written; the message names the running build.

### 5. `autostart` lives in each resource's `resource.toml`

`set_resource_enabled()` writes the flag there and sends `start`/`stop <name>`
to the console so the switch is immediate. `upgrade_after()` filters the
"dropped resources" list by it, so a resource already off is not named.

### 6. `build_number()` reads the checkout, not the image

`BUILD_FILE` (crates/larp-net/src/lib.rs) is the src checkout. After a pull
without a rebuild the two disagree — that is what `running_build()` exists for.

### 7. Patching this file needs care with escapes

The HTML is a Python string full of `\n` and `\'`. Build replacements with
`chr()` (`NL = chr(92) + 'n'`) and assert `src.count(old) == 1` before
replacing. Uploading a patch script can mangle backslashes; re-upload and check
before running.

## Testing paths — do them in this order

Everything is run from the instance's `dash/` directory on game01. The tools
are in `tools/agent-checks/`; see its `README.md` for arguments.

| lane | what it proves | cost |
|---|---|---|
| 0. static | `python3 -m py_compile sixm_dash.py`; dict keys unique; every `CONFIG_FIELDS` entry has a default or is a pre-existing one | seconds |
| 1. render + measure | the page as a browser gets it: rows/cards visible or hidden, no empty card, no page errors, no sideways scroll at 375 px | ~30 s, no restart |
| 2. API read | build/online/update/resource state through the panel's own API | seconds, no restart |
| 3. validation edge | bad values are refused *before* anything is written (`config_seq` unchanged) | seconds, no restart |
| 4. save round trip | a real write of `server.toml` + restart + read-back, then restore | ~40 s, **drops players — ask first** |
| 5. deploy + verify | pull all clones, restart all panels, confirm every `/api/status` 200 | ~1 min |

```sh
cd /home/sixm/dash

# 0  static
python3 -m py_compile sixm_dash.py

# 2  panel state, any instance (read-only)
python3 tools/agent-checks/panel_state.py --env /home/sixm/dash/.env --port 8095

# 1  the served page, and a simulated older build, written for the browser
python3 tools/agent-checks/render_page.py --env /home/sixm/dash/.env --port 8095 \
        --out /tmp/agent-check/served.html
python3 tools/agent-checks/render_page.py --simulate-strip \
        cops,max_wanted,nameplates,anticheat,hide_cash --out /tmp/agent-check/old.html
cp tools/agent-checks/check_page.js /tmp/agent-check/
docker run --rm -v /tmp/agent-check:/work -w /work node:22-slim \
    sh -c "npm i playwright@1.44 --silent"          # once per directory
docker run --rm -v /tmp/agent-check:/work -w /work \
    -e PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    mcr.microsoft.com/playwright:v1.44.0-jammy sh -c "node /work/check_page.js"

# 3  refusals only, nothing written
python3 tools/agent-checks/validate_paths.py --env /home/sixm/dash/.env --port 8095

# 5  deploy: pull every clone, restart every panel, verify
bash tools/agent-checks/deploy_panels.sh
```

### How the browser lane works

The dashboard is served over HTTP, so the honest check is a real browser on
the real page. The pages are opened from disk, so their API calls fail by
design and `check_page.js` does not count those as page errors. `render_page.py` either fetches the page the panel serves or
renders it locally with a field set removed from `known_panel_fields()` (that
is how "what a 194 build shows" is simulated). `check_page.js` then measures
with Playwright: per pane the visible cards, any card with zero visible
controls, chosen element ids, `document.documentElement.scrollWidth` vs
`clientWidth`, and console/page errors.

`--simulate-strip` removes names from the known-field list. A row whose
`data-field` lists several names stays visible until **all** of them are
stripped - that is the comma-list rule above, and it is what a build without
the whole table looks like (strip all ten part names).

Two things that have gone wrong: a check that never calls `showTab('world')`
only ever sees the overview pane; and if a harness re-renders the page after it
has already reset the state it was simulating, you measure the wrong page.

## Gotchas worth knowing before you touch anything

- **The SSH tool refuses multi-line commands.** Upload a script with
  `sftp-upload` and run it by path.
- **`grep` on `sixm_dash.py` mostly matches the giant `ADMIN_HTML` string.**
  Use line ranges (`sed -n '930,1010p'`) or `grep -n … | grep -v ADMIN_HTML`.
- **`python3` on game01 is 3.9.** Something needing 3.10 (`write_text(newline=)`)
  fails there; `python3.12` exists.
- **Playwright without a download:** the `mcr.microsoft.com/playwright:v1.44.0-jammy`
  image is already on game01; mount the page inside `/work` and run
  `node check_page.js` directly (~10 s). The `node:22-slim` route with
  `npx playwright install-deps` takes minutes.
- **`/` is 80–90 % full** and the Rust rebuild needs room; `docker system df`
  before a build.
- **Rebuilds take ~2.5–3 min**; the panel's update log is the place to watch
  (`GET /api/admin/update/log`), not the chat.
- **The panel's own login** is a form POST to `/admin/login` with fields
  `user` and `password` (not `username`), which sets a session cookie; HTTP
  basic auth is **read-only** — any write needs the cookie or an API token.
- **`server.toml` writes go through `validate()` → `toml_set`/`toml_get`**
  (text-level, section-aware). A value that matches what is already in the
  file is a no-op ("nothing changed"); a value *missing* from the file is a
  real write and a real restart.
- **A restart wipes console history and rebinds the supervisor**; that is
  normal, the panel re-attaches and says so in `dash.log`.
