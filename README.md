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
stray touch must never approve anything. A command too long to read on the
panel cannot be approved there at all; deny stays available, because denying
something unread is always safe.

**Nothing here can approve on your behalf.** No daemon, no deck, no answer, a
timeout, a garbled reply -- every one of those falls back to the ordinary
terminal prompt. Silence is never consent.

Three timeouts sit in a chain and must stay in this order, or the deck will
offer buttons for a request nobody is listening to any more:

| what | where | default |
|------|-------|---------|
| daemon holds the request | `AGENTDECK_APPROVE_WAIT` | 120s |
| the hook's `curl` gives up | `AGENTDECK_APPROVE_TIMEOUT` in `approve.sh` | 130s |
| Claude Code kills the hook | `timeout` in `settings.sample.json` | 140s |

The session waits for you rather than expiring on its own. Claude Code's hook
timeout is the hard ceiling -- a killed hook does not block the call -- and
past it the question simply moves to the terminal prompt, which still waits for
you. Nothing in this chain ever approves on your behalf.

## Failure behaviour

Every layer degrades to "nothing happens", never to "the agent is stuck":

- daemon down → `deck.sh`'s `curl` fails in ≤1s in the background; the hook exits 0
- device unplugged → sends are dropped, the link retries every 2s
- device rebooted → it sends `hello`, the daemon replays config and every slot
