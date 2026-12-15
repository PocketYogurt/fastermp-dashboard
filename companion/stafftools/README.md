# stafftools — the companion resource

Optional, and only needed for the **Message** / **Warn** buttons and the F3
"ask staff for help" row. The rest of the dashboard works without it.

```
resources/stafftools/
  resource.toml   manifest (version, both scripts)
  server.luau     staffnotice / staffwarn / staffstatus, console only
  client.luau     the F3 page
```

## Install

Copy this folder into the server's `resources/` directory, then start it:

```
resources/stafftools   →   console: start stafftools
```

`autostart` is on (the default), so it comes back with the server. The
Resources tab lists it like any other; stopping it just removes those buttons'
effect and the F3 row.

## What it adds

| | |
|---|---|
| `staffnotice <id> <key> <text>` | a private notice to one player (`Staff: ...`) |
| `staffwarn <id> <key> <text>` | a private warning (`Warning: ...`), counted |
| `staffstatus` | how many notices and warnings this run |
| F3 → Staff → *Ask staff for help* | prints `[staff] #7 Name asked for help` on the console |

All three commands are `restricted` and only act when typed at the **console**
(source 0): the dashboard writes them over the console FIFO. A player's own
client can never name a target, and the key prefix is checked against the
current player, so a reconnect that reuses a number cannot misdeliver a message.
