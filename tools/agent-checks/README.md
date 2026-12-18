# agent-checks — the testing paths

Four small tools that answer "does this panel actually work" without guessing.
The lanes, the order to run them in, and the traps they catch are in
[`AGENTS.md`](../../AGENTS.md); this is only how to call them.

Run them from an instance's `dash/` directory on game01. All of them default
to the panel on `10.10.0.4` and the port in the `.env` you pass.

| tool | what it proves | restart? |
|---|---|---|
| `panel_state.py` | the panel answers and what it thinks: build, online, update, route, resources | no |
| `render_page.py` | gives you the page a browser gets (or a simulated older build) as a file | no |
| `check_page.js` | in Chromium: which controls are visible, is a card empty, page errors, sideways scroll | no |
| `validate_paths.py` | bad values are refused **before** anything is written (`config_seq` unchanged) | no |
| `deploy_panels.sh` | pull every checkout, restart every panel, check `/api/status` | panels only |

```sh
cd /home/sixm/dash

python3 tools/agent-checks/panel_state.py --env .env --port 8095
python3 tools/agent-checks/validate_paths.py --env .env --port 8095
python3 tools/agent-checks/render_page.py --env .env --port 8095 \
        --out /tmp/agent-check/served.html
python3 tools/agent-checks/render_page.py --simulate-strip \
        cops,max_wanted,nameplates,anticheat,hide_cash --out /tmp/agent-check/old.html
cp tools/agent-checks/check_page.js /tmp/agent-check/
docker run --rm -v /tmp/agent-check:/work -w /work node:22-slim \
    sh -c "npm i playwright@1.44 --silent"          # once per directory
docker run --rm -v /tmp/agent-check:/work -w /work \
    -e PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    mcr.microsoft.com/playwright:v1.44.0-jammy sh -c "node /work/check_page.js"
bash tools/agent-checks/deploy_panels.sh
```

`--simulate-strip` takes panel field names. A row whose `data-field` lists
several (the empty-world parts) stays visible until every one of its names is
stripped - strip all ten to see a build without the table.

`check_page.js` reads the element ids to report from `AGENT_IDS` (comma list,
defaults to the build-195 controls plus a couple of old ones), and prints
`SIDEWAYS SCROLL` when the page is wider than a 375 px screen.

What is **not** here, on purpose: the save round trip. Writing `server.toml`
restarts the game server and drops players, so it is a decision for the
operator on a given instance — not something a script should do on its own.
`validate_paths.py` is the safe half of that path; a real save needs a backup
of `server.toml` first and a restore afterwards.
