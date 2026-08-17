# Phase 0 manual smoke test

Everything below needs hardware, so it can't run in CI and I couldn't run it.
Work top to bottom; each section is independent of the ones after it.

Prereqs: firmware flashed, `AGENTDECK_DEVICE` set, hooks installed (README steps 1-7).

## 0. Automated tests first

```sh
cd daemon && .venv/bin/python -m pytest -q
```
- [ ] green (46 tests, no hardware involved)

## 1. Device alone (no daemon)

Close any serial monitor first — only one process can hold the port.

```sh
pio device monitor -p "$AGENTDECK_DEVICE" -b 115200
```
Hardware: Waveshare ESP32-S3-Touch-LCD-1.54. The **whole screen** is the
indicator; the key is the **onboard button on GPIO4** (the third one — GPIO0 is
BOOT and is not used).

- [x] on boot the device prints `{"t":"hello","fw":"0.1.0"}` *(verified 2026-08-16)*
- [x] `{"t":"ping"}` → device prints `{"t":"pong"}` *(verified 2026-08-16)*
- [x] screen is dim white/grey (idle) *(verified 2026-08-17)*
- [x] `{"t":"slot","i":0,"state":"working"}` → screen slow-pulses cyan (~2s cycle) *(verified 2026-08-17)*
- [x] `{"t":"slot","i":0,"state":"waiting"}` → solid amber *(verified 2026-08-17 — also confirms RGB channel order)*
- [x] `{"t":"slot","i":0,"state":"approval"}` → blinking amber (~1.4Hz) *(verified 2026-08-17)*
- [x] `{"t":"slot","i":0,"state":"done"}` → solid green *(verified 2026-08-17)*
- [x] `{"t":"slot","i":0,"state":"error"}` → solid red *(verified 2026-08-17)*
- [x] `{"t":"slot","i":0,"state":"banana"}` → dropped, device stays alive *(2026-08-17)*
- [x] `{"t":"slot","i":3,"state":"error"}` → dropped, device stays alive *(2026-08-17)*
- [x] garbage / malformed / wrong-shape / unknown-type lines → no crash, no reboot *(2026-08-17)*
- [x] oversized lines (400B–3.5KB) and a 50-line burst → next message still lands *(2026-08-17)*
- [x] tap the button → `{"t":"key","i":0,"press":"short"}`, one line per tap *(2026-08-17)*
- [x] hold the button ~1s → exactly one `"press":"long"`, and **no** `short` on release *(2026-08-17)*
- [x] `{"t":"cfg","brightness":100}` and `-5` → accepted and clamped, device alive *(2026-08-17)*
- [ ] `{"t":"cfg","brightness":5}` → visibly dimmer backlight (needs human eyes)

Quit the monitor before the next section.

## 2. Daemon + device

```sh
cd daemon && AGENTDECK_LOG=DEBUG .venv/bin/agentdeckd
```
- [x] log says `device connected` *(verified 2026-08-16)*
- [x] `curl -s localhost:8787/healthz` → `{"ok":true,"device":true}` *(verified 2026-08-16)*
- [ ] screen goes near-black (daemon pushed the idle snapshot on connect)
- [ ] press the onboard button → daemon logs `key 0 short`
- [ ] unplug the device → daemon keeps running, logs the lost link, retries
- [ ] replug → reconnects within ~2s and the screen returns to its last state
- [ ] start the daemon **after** the board is already up → screen still syncs
      (this is the USB-Serial/JTAG resync path; it has no `hello` to rely on)

Fake a hook without touching Claude Code:
```sh
curl -s -X POST localhost:8787/claude -H 'content-type: application/json' \
  -d '{"session_id":"t1","hook_event_name":"SessionStart","cwd":"/tmp/demo"}'
```
- [ ] screen pulses cyan
- [ ] same with `"hook_event_name":"Notification","source":"permission_prompt"` → amber
- [ ] same with `"hook_event_name":"Stop"` → green

## 3. Real Claude Code session

With the daemon running, start a session in any project.
- [ ] screen pulses cyan on session start
- [ ] screen pulses cyan while tools run
- [ ] trigger a permission prompt (e.g. ask it to run a command you haven't
      allowlisted) → screen goes **solid amber**
- [ ] answer the prompt → back to cyan
- [ ] turn finishes → **solid green**

## 4. Failure modes (the important ones)

- [ ] kill the daemon mid-session → Claude Code keeps working normally, no stall,
      no error text in the transcript
- [ ] with the daemon dead, start a fresh session → still no stall
- [ ] restart the daemon → next hook event lights the LED again
- [ ] unplug the device mid-session → agent unaffected
- [ ] `time hooks/claude/deck.sh < /dev/null` and with a real payload → returns
      in well under 100ms either way

## Report back

For anything that fails: the checklist line, what the LED did instead, and the
daemon log around it (`AGENTDECK_LOG=DEBUG`).
