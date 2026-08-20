# Decisions & open questions

Entries the human owns, or choices made that are worth knowing about. Newest first.

## Open — need a human call

### 1. Git identity is unset
`gh` is authenticated as `NifasathA`, but git's own `user.name` / `user.email`
are still empty, so commits fail outright and the repo has no commits. The name
is settled (`NifasathA`); **the email is still needed** — the human asked for one
other than the account address, and `gh` cannot read it without the `user` scope.

*(The display and button are now verified on hardware — see `MANUAL-TEST.md`.)*

## Decided

### The panel is split into a tile grid, one per session (human call, 2026-08-18)
Phase 0 shipped with `AGENTDECK_SLOTS=1`, and the symptom found it immediately:
the first session ever seen owned the only slot **forever** — nothing released
it, because `SessionEnd` was never wired — so every other Claude Code session
was invisible. Rather than pick a policy for which session wins one indicator,
the human asked to use the screen: it now renders a 2×2 grid of tiles, each a
slot, each captioned with its session's label. Default capacity is 4.

This is Phase 1 work (`CLAUDE.md` §8) entered deliberately, not by accident.
Still Phase 1 and not done: the encoder, per-tile touch input, and focus-on-press.

### The device is the authority on slot count
`SLOT_COUNT` in firmware and `AGENTDECK_SLOTS` in the daemon had to agree, with
nothing enforcing it — set the daemon to 9 without reflashing and slots 4-8 sit
dark with no symptom. `hello` now carries `slots`, the daemon resizes its table
to match, and `whoami` lets it ask on connect rather than only hearing it at boot.

Sharp edge worth remembering: `whoami` is answered with `hello`, and `hello`
triggers a resync — so asking from inside resync ping-pongs forever. It did,
at roughly 300 messages/sec, until `whoami` moved to connect-only. There is a
test pinning that shut.

### Labels are the project directory name
`sessions.py` derives the label from each hook's `cwd` basename, which is what
actually distinguishes concurrent sessions in practice. The firmware truncates
to 9 chars (what fits a 114px tile at text size 2), auto-picks black or white
text from the tile's luminance so contrast holds as colours change, and falls
back to the slot number so an unlabelled tile is still identifiable.

### `hello` is a boot announcement only
The firmware used to re-announce when it detected the host attaching. On this
board's USB-Serial/JTAG peripheral `(bool)Serial` flickers about every 145s, so
that fired 379 times overnight and made the device look like it was in a reboot
loop. The `up_ms` field added to `hello` proved uptime never reset. Removed —
the daemon resyncs when *it* connects, which is the event that matters.

### Hooks are logged even when they change nothing
A session with no free slot used to vanish silently, which is indistinguishable
from a hook that never fired — and that ambiguity is exactly what made the
one-slot bug hard to see. Every hook now logs; an unslotted one logs
`[NO SLOT: N in use]`.

### The LCD is the Phase 0 status surface (human call, 2026-08-16)
The hardware is a **Waveshare ESP32-S3-Touch-LCD-1.54** (ST7789 240×240, CST816
touch, 3 onboard buttons, 16MB flash / 8MB PSRAM). It has no onboard WS2812, so
Phase 0's "one NeoPixel" was not buildable as specced. Offered the choice of
wiring an external NeoPixel, using the LCD, or moving to a plain devkit; the
human chose the LCD, knowingly pulling the display forward from Phase 1
(`CLAUDE.md` §7 defers it). Recorded rather than silently absorbed.

Consequences: the whole screen is filled with the state colour, so `idle` is a
near-black fill rather than "off", and the brightness cap is enforced on the
**backlight** via LEDC PWM. The wire protocol did not change.

### Pins come from Waveshare's own examples, not from search results
DC 45 / CS 21 / SCK 38 / MOSI 39 / RST 40 / BL 46, buttons on GPIO 0 (BOOT), 5
and 4. Taken from `waveshareteam/ESP32-S3-Touch-LCD-1.54`
(`04_gfx_helloworld` and `02_button_example`). Web search kept returning pins for
the **1.47** board, which is a different layout — worth knowing if these ever
need re-checking. Key 0 uses GPIO4; GPIO0 is left alone because it is BOOT, and
GPIO19/20 are USB.

### Arduino_GFX pinned to ~1.3.7
1.4+ requires Arduino-ESP32 core 3.x (`esp32-hal-periman.h`), while PlatformIO's
`espressif32` platform ships core 2.0.17. Waveshare's own examples target core
3.2 via the pioarduino fork. Pinning the library was the smaller change than
swapping the platform — and the `ledcSetup`/`ledcAttachPin` backlight calls are
core-2 API, so the two go together. If we ever need core 3.x, both must move at
once. Flagging because §9 says ask before heavyweight dependency changes.

### Daemon resyncs on connect, not on `hello`
The board enumerates as USB-Serial/JTAG, where `(bool)Serial` is permanently
true — so the firmware cannot detect a host attaching and only ever emits
`hello` at boot. A daemon started after the board would have shown a stale
screen forever. `SerialLink` now takes an `on_connect` callback and the daemon
resyncs there; `hello` is still handled for the boot case.

### CDC receive buffer raised to 4KB
Hardware testing found that an oversized line overflowed the default 256-byte
CDC FIFO, dropping its `\n` — so the *next*, perfectly valid message was eaten
as a continuation of the discarded one. No parser change can fix byte loss in
the FIFO, so the buffer was raised instead. Residual limit, documented in
`PROTOCOL.md` rather than hidden: a burst larger than 4KB still costs one
message, then recovers. The daemon never emits lines near this size.

### `hello` carries a `display` flag
`{"t":"hello","fw":"0.1.0","display":true}` reports whether `gfx->begin()`
succeeded, so a dead panel shows up in the daemon log instead of looking like a
blank screen. Additive field; the protocol's compatibility rule allows it.

### `idle` is dim white, not near-black
It was originally RGB(12,12,12), which at a 30%-capped backlight was
indistinguishable from an unpowered board — and `idle` is what shows after every
boot and every daemon connect. §6 says "off / dim white", which suits a NeoPixel;
on a backlit panel "off" and "broken" look identical, so dim white it is.

### Flash size corrected to 16MB
The chip reports 16MB; the `devkitc-1` default assumes 8MB, which would have
wasted half of it. Set via `board_upload.flash_size` / `board_build.flash_size`.
The board target stays `esp32-s3-devkitc-1` as a generic S3 — the board-specific
parts are all pins.

### ArduinoJson as a firmware dependency
Hand-rolling a JSON scanner in C for the RX path is the kind of clever-but-fragile
code this device can least afford. ArduinoJson v7 is small, ubiquitous and
boring; parsing happens on ≤256-byte lines with no dynamic growth in the hot
path. Flagging it because CLAUDE.md §9 says ask before adding dependencies — if
you'd rather not carry it, the alternative is a fixed-key string matcher, and
I'd want to write it with the RX fuzz cases spelled out.

### `Notification` matchers wired as two groups, not one regex
`hooks/claude/settings.sample.json` registers `permission_prompt` and
`idle_prompt` as separate matcher groups. The docs list the valid matcher values
but I did not verify that Notification matchers accept regex alternation, and
this doesn't depend on it. See `hooks/VERSIONS.md`.

### `PreToolUse` registered with no matcher
Omitted rather than `"*"` — an absent matcher is the documented "all" behaviour;
`"*"` as a literal was not verified.

### Overflow sessions are tracked but dark
With `AGENTDECK_SLOTS=1`, a second concurrent session gets no slot and drives no
LED, but its state is still tracked, and it inherits slot 0 (with its current
state, not `idle`) when the first session is released. That's the seam Phase 1's
encoder scrolling plugs into. `release()` exists and is tested but is not called
by anything yet — Phase 0 wires no `SessionEnd` hook.

### `state.py` never produces `error`
`error` is reserved for daemon/transport failures, not hook events. An unknown
hook event leaves the state untouched rather than guessing — a renamed upstream
event should make the deck stale, never wrong.
