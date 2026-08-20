# AgentDeck

An ESP32-S3 macropad + ambient RGB display for live AI coding-agent sessions. A
small local daemon listens to agent lifecycle hooks; the device is a dumb, fast
I/O surface driven over USB serial.

**Status: Phase 0** — one key, one LED, Claude Code only. See `CLAUDE.md` §7-8.

```
Agents ──hooks (curl)──► agentdeckd (127.0.0.1) ──USB CDC (JSON lines)──► ESP32-S3
```

- `protocol/PROTOCOL.md` — the wire contract
- `daemon/` — the host daemon (Python)
- `firmware/` — the Phase 0 sketch (PlatformIO + Arduino)
- `hooks/` — hook shims, and `VERSIONS.md` recording what was validated
- `MANUAL-TEST.md` — the hardware smoke test
- `DECISIONS.md` — open questions the human owns

## Setup

1. **No wiring needed.** The target board is a **Waveshare ESP32-S3-Touch-LCD-1.54**:
   its ST7789 panel is the status surface — split into a 2x2 grid of tiles, one
   per concurrent session, each captioned with that session's project name — and
   its onboard button (GPIO4) is key 0.
   Different board? Change the `-D` pin flags in `firmware/platformio.ini` —
   don't edit `main.cpp`.
2. **Flash it.** `cd firmware && pio run -t upload`

   If `pio` was installed with `uv tool install`, the first build fails with
   `MissingPackageManifestError` because that venv has no `pip`. Fix once:
   ```sh
   ~/.local/share/uv/tools/platformio/bin/python -m ensurepip --upgrade
   rm -rf ~/.platformio/packages/tool-esptoolpy
   ```
3. **Find the port.** `ls /dev/tty.usbmodem*` (macOS) or `/dev/ttyACM*` (Linux).
4. **Install the daemon.** `cd daemon && uv venv && uv pip install -e ".[dev]"`
5. **Test the daemon.** `.venv/bin/python -m pytest` — must be green, no hardware needed.
6. **Run it.**
   ```sh
   # AGENTDECK_DEVICE is optional -- the deck is found by USB vendor id
   cd daemon && .venv/bin/agentdeckd
   ```
   Check it: `curl -s localhost:8787/healthz` → `{"ok":true,"device":true}`.
7. **Install the hooks.** `chmod +x hooks/claude/deck.sh`, then merge the
   `"hooks"` block from `hooks/claude/settings.sample.json` into
   `~/.claude/settings.json` (or a project `.claude/settings.json`), replacing
   `ABSOLUTE_PATH` with this checkout's path.
8. **Use it.** Start a Claude Code session: its tile pulses cyan. Hit a
   permission prompt: amber. Finish a turn: green. Exit: the tile frees for the
   next session. Up to four sessions are visible at once.

Full hardware checklist: `MANUAL-TEST.md`.

## Configuration

| env var | default | meaning |
|---------|---------|---------|
| `AGENTDECK_DEVICE` | *(required)* | serial port of the deck |
| `AGENTDECK_HTTP_PORT` | `8787` | loopback HTTP port |
| `AGENTDECK_SLOTS` | `4` | initial tile count; the device corrects it via `hello` |
| `AGENTDECK_BRIGHTNESS` | `30` | backlight %, capped at 30 by the firmware |
| `AGENTDECK_LOG` | `INFO` | log level |
| `AGENTDECK_APPROVE_WAIT` | `120` | seconds a blocked session waits for a thumb on the deck |
| `AGENTDECK_URL` | `http://127.0.0.1:8787/claude` | read by `deck.sh` |

The daemon binds `127.0.0.1` only and has no auth, by design: the only caller is
a hook script on this machine.

## Approving from the deck

When a session needs permission, the deck shows the project, the tool, and the
command itself, with DENY and ALLOW. Your answer decides whether it runs.

**Deny is a tap; allow needs a 600ms hold** -- the risk is not symmetric, and a
stray touch must never approve anything.

A command taller than the screen **scrolls**: swipe up through it, and ALLOW
unlocks once its last line has been on screen. Until then the button is greyed
out and says "read it first". A command so long the daemon had to truncate it
is deny-only, since scrolling cannot reveal what was never sent.

**Nothing here can approve on your behalf.** No daemon, no deck, no answer, a
timeout, a garbled reply -- every one of those falls back to the ordinary
terminal prompt. Silence is never consent.

### How long a session waits

By default a blocked session waits **120 seconds** for your thumb before
falling back to the terminal prompt. That is long enough to walk back to the
desk, and short enough that a session you have forgotten about does not sit
frozen forever.

It costs what it sounds like: a permission request nobody answers stalls that
session for two minutes. If you often run sessions you are not watching, turn
it down — or install the approval hook only in the projects where you want it,
and leave the rest on the ordinary prompt.

**To change it**, set `AGENTDECK_APPROVE_WAIT` (seconds) in the launchd plist:

```xml
<key>EnvironmentVariables</key>
<dict>
    <key>AGENTDECK_APPROVE_WAIT</key>
    <string>30</string>
</dict>
```

then `launchctl unload` and `load` the plist. Or run the daemon by hand with
`AGENTDECK_APPROVE_WAIT=30 .venv/bin/agentdeckd`.

Two other timeouts bound it, and **you do not have to keep them in sync** — the
hook tells the daemon how long it is prepared to wait, and the daemon always
answers with a few seconds to spare:

| what | where | default |
|------|-------|---------|
| the daemon holds the request | `AGENTDECK_APPROVE_WAIT` | 120s |
| the hook's `curl` gives up | `AGENTDECK_APPROVE_TIMEOUT` in `approve.sh` | 130s |
| Claude Code kills the hook | `timeout` in your `settings.json` | 140s |

So raising `AGENTDECK_APPROVE_WAIT` past 130 does nothing on its own: the
daemon clamps itself to just under whatever the hook allows, and logs that it
did. To genuinely wait longer, raise `AGENTDECK_APPROVE_TIMEOUT` and the hook
`timeout` too — Claude Code's hook timeout is the hard ceiling, and past it the
question simply moves to the terminal prompt, which also waits for you.

**Nothing in this chain ever approves on your behalf.** Every path that is not
an explicit human "allow" ends up at the terminal prompt you would have seen
anyway.

### Only asking on some projects

The approval hook is wired in `~/.claude/settings.json`, so it applies to every
session. To limit it, remove the `PermissionRequest` block from there and put it
in a project's `.claude/settings.json` instead. Status tiles keep working
everywhere; only the deck approvals become project-scoped.

## Failure behaviour

Every layer degrades to "nothing happens", never to "the agent is stuck":

- daemon down → `deck.sh`'s `curl` fails in ≤1s in the background; the hook exits 0
- device unplugged → sends are dropped, the link retries every 2s
- device rebooted → it sends `hello`, the daemon replays config and every slot
