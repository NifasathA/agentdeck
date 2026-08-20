# Hardware smoke test

Everything here needs the board, so none of it runs in CI. Work top to bottom;
sections are independent.

Hardware: **Waveshare ESP32-S3-Touch-LCD-1.54** — ST7789 240×240, CST816 touch,
three onboard buttons (GPIO4 is key 0; GPIO0 is BOOT, unused).

`[x]` means verified on hardware on the date shown. **`[ ]` means genuinely
untested** — not "probably fine". Several things below have only ever been
exercised programmatically, and are marked as such.

Setup: `launchctl load ~/Library/LaunchAgents/com.agentdeck.daemon.plist`,
logs at `~/Library/Logs/agentdeck.log`. Stop the daemon before using a serial
monitor or flashing — only one process can hold the port.

---

## 0. Automated tests

```sh
cd daemon && .venv/bin/python -m pytest -q
```
- [x] green, 135 tests, no hardware involved *(2026-08-20)*

## 1. Device alone (no daemon)

```sh
launchctl unload ~/Library/LaunchAgents/com.agentdeck.daemon.plist
pio device monitor -p /dev/cu.usbmodem1101 -b 115200
```

**Handshake**
- [x] boot prints `hello` with `fw`, `display:true`, `slots:4`, `touch:true`, `up_ms` *(2026-08-18)*
- [x] `{"t":"ping"}` → `{"t":"pong"}` *(2026-08-18)*
- [x] `{"t":"whoami"}` → a fresh `hello` *(2026-08-18)*
- [x] `up_ms` climbs across hellos — it is not rebooting *(2026-08-18)*

**States** — `{"t":"slot","i":0,"state":"<state>"}`
- [x] `idle` dim white · `working` pulsing cyan · `waiting` amber *(2026-08-17)*
- [x] `approval` blinking amber · `done` green · `error` red *(2026-08-17)*
- [x] amber really is amber, confirming RGB channel order *(2026-08-17)*

**Grid, labels, paging** — `{"t":"view","tiles":N,"page":p,"pages":P,"attn":[...]}`
- [x] tiles 1 / 2 / 3 / 4 lay out as full / rows / two-over-one / 2×2 *(2026-08-18)*
- [x] labels render, truncating to the tile width *(2026-08-18)*
- [x] an unlabelled tile shows its index instead *(2026-08-18)*
- [x] captions stay legible on every state colour *(2026-08-18)*
- [x] `pages > 1` draws one dot per page, current one filled with a ring *(2026-08-18)*
- [ ] **`attn:[0,1]` turns the second dot amber** — implemented, never confirmed by eye
- [ ] two pages both holding a blocked session → **both dots amber**
- [ ] more than 12 pages caps the dot row rather than overflowing

**Bad input** — device must stay alive and keep answering `ping`
- [x] unknown state, out-of-range slot, non-JSON, malformed JSON, unknown `t` *(2026-08-17)*
- [x] oversized lines 400B–3.5KB and a 50-line burst *(2026-08-17)*
- [x] >4KB burst costs one message then recovers — documented, not a bug *(2026-08-17)*

**Input**
- [x] tap the onboard button → one `key i:0 press:short` per tap *(2026-08-17)*
- [x] hold it ~1s → exactly one `long`, and no `short` on release *(2026-08-17)*
- [x] swipe left and right → `{"t":"swipe","d":±1}` *(2026-08-18)*
- [x] tap a tile → `key` for that tile, and a selection ring appears *(2026-08-18)*
- [x] the ring is visible on cyan, amber, green and red alike *(2026-08-18)*

**Brightness / link loss**
- [x] `brightness:100` and `-5` accepted and clamped, device alive *(2026-08-17)*
- [ ] `brightness:5` → visibly dimmer backlight
- [ ] **30s with no messages → `NO DAEMON / state is stale`** — implemented, never confirmed by eye
- [ ] messages resume → every tile repaints

## 2. Daemon + device

- [x] logs `device connected`, then `hello ... slots=4 -- resyncing` *(2026-08-18)*
- [x] `curl -s localhost:8787/healthz` → `{"ok":true,"device":true}` *(2026-08-18)*
- [x] finds the board with no `AGENTDECK_DEVICE` set (USB vendor id) *(2026-08-18)*
- [x] `AGENTDECK_SLOTS=1` → device corrects it, logs `page size now 4` *(2026-08-18)*
- [x] `kill -9` the daemon → launchd restarts it within ~10s *(2026-08-18)*
- [ ] unplug the device → daemon survives, logs the loss, retries
- [ ] replug **into a different USB port** → still found, tiles repaint
- [ ] reboot the Mac → daemon returns at login

Fake sessions without touching Claude Code:
```sh
curl -s -X POST "localhost:8787/claude?tty=/dev/ttys004&term=vscode" \
  -H 'content-type: application/json' \
  -d '{"session_id":"t1","hook_event_name":"SessionStart","cwd":"/tmp/demo"}'
```
- [x] tile appears, cyan, captioned `demo` *(2026-08-18)*
- [x] `Notification` + `source:permission_prompt` → amber *(2026-08-18)*
- [x] `Stop` → green; `SessionEnd` → tile frees and the grid reflows *(2026-08-18)*
- [x] a 5th session opens page 2; the log marks it `OFFSCREEN` *(2026-08-18)*
- [x] swipes turn pages and the daemon logs `swipe +1 -> page 2/2` *(2026-08-18)*
- [ ] a session waiting on page 2 turns **page 2's dot amber** while you stay on page 1

## 3. Detail screen

Tap a tile.
- [x] shows the session, its tool, and what the tool is doing *(2026-08-18)*
- [x] leads with the session's last prompt, in large text *(2026-08-19)*
- [x] a detail message over 256 bytes still arrives — the RX buffer is 1024 *(2026-08-19)*
- [ ] a long command drops to small text rather than truncating
- [ ] swipe backs out to the grid
- [ ] tap on empty space backs out **only when nothing is pending**
- [ ] **long-press a tile → that terminal comes to the front** — the VS Code
      raise works when called directly, but has never been driven from the device

**Naming.** A session is named for its project root, not its cwd.
- [x] tiles show the project name for sessions running in subdirectories *(2026-08-20)*
- [ ] `cd` into a subdirectory mid-session → the tile does **not** rename itself
- [ ] restart the daemon while a session is deep in a subdirectory → still the project name
- [ ] two sessions in different projects with the same folder name → `parent/name`
- [ ] two sessions in the **same** directory → `name#abc`, distinct

**Oversized lines.** The device reports what it drops.
- [ ] a line over 1024 bytes → device emits `rxdrop`, daemon logs it as an error
      (this is the guard for the class of bug where a message vanishes silently)

## 4. Approvals

With a session registered, fire a real blocking request:
```sh
printf '{"session_id":"t1","hook_event_name":"PermissionRequest","cwd":"/tmp/demo",
"tool_name":"Bash","tool_input":{"command":"rm -rf /tmp/build"}}' | hooks/claude/approve.sh
```
- [x] the deck shows the command with DENY and ALLOW *(2026-08-18)*
- [x] tap DENY → hook prints `"decision":"deny"` *(2026-08-18)*
- [x] hold ALLOW ~1s → hook prints `"decision":"allow"` *(2026-08-18, 2026-08-20)*
- [x] a **tap** on ALLOW does nothing — approval needs the hold *(2026-08-18)*
- [ ] **DENIED / ALLOWED flashes on screen** before returning to the grid
- [ ] a tap on empty space does **not** abandon a pending request
- [x] nobody answers → escalates, hook prints nothing, terminal asks *(2026-08-18)*
- [ ] **the wait is now 120s** — verified at the old 25s, not since
- [ ] daemon killed mid-request → hook exits, terminal prompt appears
- [ ] device unplugged mid-request → same

**Scrolling, and the read-before-approve rule.** Use a command of ~400 chars.
- [x] a command taller than the screen scrolls on a vertical swipe *(2026-08-20)*
- [x] a command that fits needs no scrolling and ALLOW works at once *(2026-08-20)*
- [ ] before scrolling to the end, ALLOW is greyed and says **"read it first"**
- [ ] holding a locked ALLOW does nothing
- [ ] the corner shows progress, e.g. `9/12 swipe up`
- [ ] reaching the last line turns ALLOW green, and the hold then works
- [ ] swiping back up does **not** re-lock it — you have seen it
- [ ] horizontal swipe still backs out; vertical only scrolls
- [ ] a command long enough for the daemon to truncate (>456 chars) is
      **deny-only**, and says so where ALLOW would be

**The timeout chain enforces itself.**
- [x] hook willing to wait 8s, daemon set to 120s → daemon answers in ~3s,
      logging `holding 3s, not 120s` *(2026-08-19)*
- [ ] `AGENTDECK_APPROVE_WAIT=10` → a request escalates after ~10s
- [ ] the deck never shows buttons for a request whose caller has gone

## 4b. Several sessions at once

Seven sessions across two pages, with more than one blocked:
- [x] seven concurrent sessions render across two pages *(2026-08-20)*
- [ ] a page holding a blocked session shows an **amber dot**, both pages at once
- [ ] resolving one approval leaves the other still pending and reachable
- [ ] tapping a waiting tile opens **that** session's approval, not another's
- [ ] **two approvals open at once** — the newest takes the screen. Known rough
      edge: an important prompt can be pushed aside by a routine one, with
      nothing saying so.

## 5. Real Claude Code sessions

- [x] a live session drives its tile: cyan working, green on turn end *(2026-08-18)*
- [x] the tile is captioned with the project directory name *(2026-08-18)*
- [x] a second concurrent session claims the next tile *(2026-08-18)*
- [ ] **a real permission prompt reaches the deck before the terminal asks**
      — the whole point of the feature, and still only tested synthetically
- [ ] approving on the deck lets the real tool run
- [ ] denying on the deck blocks it, and the session says so
- [ ] exiting a session frees its tile
- [ ] four concurrent sessions fill a page; a fifth opens page 2

## 6. Failure modes

- [x] daemon dead → `deck.sh` still exits 0 in ~10ms, agent unaffected *(2026-08-16)*
- [x] daemon dead → panel says `NO DAEMON` rather than showing stale tiles *(2026-08-18, log-verified)*
- [ ] kill the daemon mid-session → the session continues normally
- [ ] unplug the device mid-session → agent unaffected
- [ ] **fill the disk** → daemon still runs, or fails without taking the agent
      with it. Untested, and it happened for real on 2026-08-18.

## Report back

For a failure: the checklist line, what the screen did instead, and
`tail -50 ~/Library/Logs/agentdeck.log`.
