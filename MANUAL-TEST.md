# Hardware smoke test

Everything below needs the board, so it can't run in CI. Work top to bottom;
each section is independent of the ones after it.

Hardware: **Waveshare ESP32-S3-Touch-LCD-1.54**. The 240×240 panel is split into
a 2×2 grid of tiles, one per slot, each captioned with its session's project
name. The key is the **onboard button on GPIO4** (GPIO0 is BOOT — don't use it).

`[x]` items were verified on hardware on the date shown. Re-run them after any
firmware change that touches rendering or input.

## 0. Automated tests first

```sh
cd daemon && .venv/bin/python -m pytest -q
```
- [x] green, 63 tests, no hardware involved *(2026-08-18)*

## 1. Device alone (no daemon)

Stop the daemon first — only one process can hold the port:
`launchctl unload ~/Library/LaunchAgents/com.agentdeck.daemon.plist`

```sh
pio device monitor -p /dev/cu.usbmodem1101 -b 115200
```

**Protocol basics**
- [x] on boot prints `{"t":"hello","fw":...,"display":true,"slots":4,"up_ms":...}` *(2026-08-18)*
- [x] `{"t":"ping"}` → `{"t":"pong"}` *(2026-08-18)*
- [x] `{"t":"whoami"}` → a fresh `hello` *(2026-08-18)*
- [x] `display` is `true` — false means `gfx->begin()` failed *(2026-08-18)*
- [x] `up_ms` climbs across successive hellos, i.e. it is not rebooting *(2026-08-18)*

**States** — send `{"t":"slot","i":0,"state":"<state>"}` and watch the top-left tile
- [x] `idle` → dim white/grey *(2026-08-17)*
- [x] `working` → cyan, pulsing on a ~2s cycle *(2026-08-17)*
- [x] `waiting` → solid amber — also proves RGB channel order *(2026-08-17)*
- [x] `approval` → amber, blinking ~1.4Hz, clearly distinct from steady amber *(2026-08-17)*
- [x] `done` → solid green *(2026-08-17)*
- [x] `error` → solid red *(2026-08-17)*

**Tiles and labels**
- [x] four tiles addressable: `i` 0=top-left 1=top-right 2=bottom-left 3=bottom-right *(2026-08-18)*
- [x] `"label":"agentdeck"` draws the caption in the tile *(2026-08-18)*
- [x] a tile with no label shows its slot number instead *(2026-08-18)*
- [x] captions stay legible on every state colour (contrast is computed) *(2026-08-18)*
- [ ] labels longer than 9 chars truncate cleanly rather than overflowing the tile

**Bad input — device must stay alive and keep answering `ping`**
- [x] unknown state (`"banana"`) dropped *(2026-08-17)*
- [x] out-of-range slot (`i:9`) dropped *(2026-08-17)*
- [x] non-JSON, malformed JSON, wrong-shape JSON, unknown `t` *(2026-08-17)*
- [x] oversized lines 400B–3.5KB, and a 50-line burst *(2026-08-17)*
- [x] a >4KB burst costs one message, then recovers — documented, not a bug *(2026-08-17)*

**Input**
- [x] tap the button → one `{"t":"key","i":0,"press":"short"}` per tap *(2026-08-17)*
- [x] hold ~1s → exactly one `"press":"long"`, and **no** `short` on release *(2026-08-17)*

**Brightness**
- [x] `{"t":"cfg","brightness":100}` and `-5` accepted and clamped, device alive *(2026-08-17)*
- [ ] `{"t":"cfg","brightness":5}` → visibly dimmer backlight

**Link loss**
- [x] with no daemon, after 30s the panel shows `NO DAEMON / state is stale` *(2026-08-18)*
- [x] when the daemon returns, every tile repaints from scratch *(2026-08-18)*

## 2. Daemon + device

```sh
launchctl load ~/Library/LaunchAgents/com.agentdeck.daemon.plist
tail -f ~/Library/Logs/agentdeck.log
```
- [x] logs `device connected` then `device hello: ... slots=4 -- resyncing` *(2026-08-18)*
- [x] `curl -s localhost:8787/healthz` → `{"ok":true,"device":true}` *(2026-08-18)*
- [x] finds the board with no `AGENTDECK_DEVICE` set (USB vendor id lookup) *(2026-08-18)*
- [x] starting with `AGENTDECK_SLOTS=1` → device corrects it, logs `capacity now 4` *(2026-08-18)*
- [x] `kill -9` the daemon → launchd restarts it within ~10s *(2026-08-18)*
- [x] press the button → daemon logs `key 0 short` *(2026-08-17)*
- [ ] unplug the device → daemon keeps running, logs the lost link, retries
- [ ] replug → reconnects within ~2s and every tile repaints
- [ ] replug into a *different* USB port → still found (vendor-id lookup, not a path)

Fake hooks without touching Claude Code:
```sh
curl -s -X POST localhost:8787/claude -H 'content-type: application/json' \
  -d '{"session_id":"t1","hook_event_name":"SessionStart","cwd":"/tmp/demo"}'
```
- [x] tile 0 pulses cyan, captioned `demo` *(2026-08-18)*
- [x] `"hook_event_name":"Notification","source":"permission_prompt"` → amber *(2026-08-18)*
- [x] `"hook_event_name":"Stop"` → green *(2026-08-18)*
- [x] `"hook_event_name":"SessionEnd"` → tile frees back to idle *(2026-08-18)*

## 3. Real Claude Code sessions

- [x] a live session drives its tile: cyan while working, green on turn end *(2026-08-18)*
- [x] the tile is captioned with the session's project directory name *(2026-08-18)*
- [x] a second concurrent session claims the next free tile *(2026-08-18)*
- [ ] a permission prompt in a live session turns its tile **amber**
- [ ] answering the prompt returns it to cyan
- [ ] exiting a session frees its tile for the next one
- [ ] four concurrent sessions each hold a tile; a fifth logs `NO SLOT` and is dark

## 4. Failure modes — the ones that matter

- [x] daemon dead → hook script still exits 0 in ~10ms, agent unaffected *(2026-08-16)*
- [x] daemon dead → panel says `NO DAEMON` rather than showing stale tiles *(2026-08-18)*
- [ ] kill the daemon mid-session → the session continues normally, no stall
- [ ] unplug the device mid-session → agent unaffected
- [ ] reboot the Mac → daemon comes back by itself at login

## Report back

For anything that fails: the checklist line, what the screen did instead, and
the log around it (`tail -50 ~/Library/Logs/agentdeck.log`).
