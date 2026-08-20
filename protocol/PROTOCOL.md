# AgentDeck wire protocol

Version `0.1` (Phase 0).

Link: USB CDC (ESP32-S3 native USB), 115200 baud nominal (CDC ignores baud), 8N1.
Framing: **newline-delimited JSON**. One complete JSON object per line, `\n` terminated.
Encoding: ASCII. Lines longer than 256 bytes are dropped by the device.

The device's CDC receive buffer is 4KB. Garbage up to that size is absorbed
without losing a subsequent message; a single burst larger than it can cost the
one message that follows, after which the device resyncs. Verified on hardware
at 400B / 1KB / 2KB / 3.5KB and a 50-line burst (all clean), and at 9KB (loses
one, recovers on the next). The daemon never emits a line anywhere near this.

Both sides MUST ignore messages with an unknown `"t"` and MUST ignore unknown keys
inside a known message. That is the whole forward-compatibility story: add fields,
never repurpose them.

---

## Daemon → device

### `slot` — set the state of one tile

```json
{"t":"slot","i":0,"agent":"claude","state":"working","reason":null,"label":"api-refactor"}
```

| field   | type          | required | notes |
|---------|---------------|----------|-------|
| `i`     | int 0–3       | yes      | tile index *on the current page*, not a session identity. Out-of-range → dropped. |
| `agent` | string        | no       | `claude` \| `codex` \| `generic`. Display only. |
| `state` | string        | yes      | see **States**. Unknown → dropped. |
| `reason`| string\|null  | no       | why we are in this state (e.g. `permission_prompt`). Display only. |
| `label` | string\|null  | no       | short human label, drawn in the tile. A string sets it; null or omitted clears it, so a freed tile never keeps the previous session's name. Truncated at draw time to whatever the tile is wide, so a full-screen tile shows more of the name than a quarter one. |

The device holds the last `slot` it was told per index. There is no "clear all";
the daemon sets a slot to `idle` to blank it.

### `view` — layout and page position

```json
{"t":"view","tiles":3,"page":1,"pages":4}
```

| field   | meaning |
|---------|---------|
| `tiles` | how many tiles to draw, 1-4. Layout: 1 = full screen, 2 = stacked rows, 3 = two on top + one full-width, 4 = 2x2 |
| `page`  | zero-based index of the page being shown |
| `pages` | total pages; more than 1 draws a dot per page at the bottom, current one filled |

**The daemon owns paging.** It decides which sessions are on screen and sends
their tiles as `slot` messages numbered 0..tiles-1. A tile index is a *screen
position*, not a session identity: the same index means a different session
after a swipe, so the daemon resolves key presses at the moment they arrive.

### `detail` — one session on the whole screen

```json
{"t":"detail","label":"agentdeck","state":"waiting","tool":"Bash",
 "cwd":"/Users/x/github_projects/agentdeck","body":"rm -rf /tmp/build-cache",
 "actions":"both","id":"p1"}
```

| field     | meaning |
|-----------|---------|
| `label`   | session name, drawn in a header tinted with the state colour |
| `state`   | as in **States**; tints the header |
| `tool`    | the tool being run, e.g. `Bash` |
| `cwd`     | project path |
| `body`    | what the tool will actually do -- for Bash, the command verbatim |
| `actions` | `none` (read-only), `deny` (too long to read in full), or `both` |
| `id`      | pending approval id, echoed back in `decision` |

`actions:"deny"` is a safety position, not a limitation. The body scrolls, so a
command taller than the screen is still approvable -- ALLOW unlocks once its
last line has been on screen, which keeps "you approve what you have read"
intact instead of trading it away for reach. What stays deny-only is a command
the daemon had to **truncate** to send: no amount of scrolling can show you the
rest, so it cannot be approved here at all. Denying it remains available,
because denying something unread is always safe.

Any `view` message returns the device to the grid.

### `cfg` — device configuration

```json
{"t":"cfg","brightness":30}
```

`brightness` is 0–100 and is **clamped to 30 by the firmware**. It is a status
light on USB power, not a lamp.

### `ping` — liveness probe

```json
{"t":"ping"}
```

Device replies `{"t":"pong"}`. The daemon sends this every **5 seconds**; the
device treats **30 seconds** of total silence as "the daemon is gone" and says
so on screen, rather than leaving stale state up looking calm.

### `whoami` — ask the device to identify itself

```json
{"t":"whoami"}
```

Device replies with a fresh `hello`. Sent **once per connect, and never from
resync**: `hello` triggers a resync, so asking from inside resync ping-pongs
forever. Needed because `hello` is otherwise only sent at boot, and a daemon
started later (launchd) would never learn the slot count.

---

## Device → daemon

### `hello` — emitted once on boot, and in reply to `whoami`

```json
{"t":"hello","fw":"0.1.0","display":true,"slots":4,"touch":true,"up_ms":156200}
```

| field     | meaning |
|-----------|---------|
| `fw`      | firmware version |
| `display` | did the panel initialise? `false` means a dead screen, which is otherwise invisible |
| `slots`   | how many tiles the device physically has. **The daemon resizes its table to this** — the device is the authority, or slots past the configured end vanish with no symptom |
| `up_ms`   | uptime. A reboot resets it; use it to tell a real restart from a spurious hello |
| `touch`   | did the CST816 answer? `false` means swipes and taps will never arrive |

The daemon treats `hello` as "the device just came up and has forgotten
everything" and re-sends every slot it owns.

`hello` is a **boot announcement only** — the firmware does not try to detect
the host attaching, because on this board's USB-Serial/JTAG peripheral
`(bool)Serial` flickers about every 145s, which produced hundreds of phantom
"reboots". The daemon resyncs when *it* connects, which is the event that
actually matters.

### `key`

```json
{"t":"key","i":0,"press":"short"}
```

`press` is `short` or `long` (long = held ≥ 600 ms). Emitted on **release** for
`short`, and at the 600 ms threshold for `long` (so a long press emits exactly
one event, and no `short` follows it).

### `swipe` — horizontal page gesture

```json
{"t":"swipe","d":1}
```

`d` is `1` for "next page" (swiping left, dragging the next page in from the
right, as on a phone) or `-1` for the previous page. Any other value is ignored.
Paging wraps, so one more swipe always gets you back.

Gestures are derived from raw CST816 coordinates rather than the chip's gesture
register, which needs a motion mask enabled and varies between variants.
Measured on hardware: a finger tap smears 25-30px, so the tap threshold is 35px
and anything not a swipe is treated as a tap.

### `decision` — approve or deny a pending request

```json
{"t":"decision","d":"allow","id":"p1"}
```

Sent from the detail screen. **`deny` is a tap; `allow` requires a 600ms hold** --
the risk is not symmetric, and a stray touch must never be able to approve. The
`id` must match the pending request, so a decision cannot land on a request that
has already timed out and moved on.

### `back` — leave the detail screen

```json
{"t":"back"}
```

A swipe always backs out. A tap on empty space backs out only when nothing is
pending: while a session is blocked, a stray tap must not silently abandon it.

### `enc` — encoder (Phase 1; documented here so the contract is stable)

```json
{"t":"enc","d":-1}
{"t":"enc","press":"short"}
```

`d` is a signed detent delta. Phase 0 firmware never emits `enc`.

### `pong`

```json
{"t":"pong"}
```

---

## States

| state      | meaning                                          | indicator            |
|------------|--------------------------------------------------|----------------------|
| `idle`     | session known, nothing happening                 | off / dim white      |
| `working`  | agent is executing                               | slow-pulse cyan      |
| `waiting`  | agent wants the human (permission / idle prompt) | solid amber          |
| `approval` | blocking approval pending (Phase 2)              | blinking amber       |
| `done`     | turn finished                                    | solid green          |
| `error`    | agent or daemon error                            | solid red            |

On the current hardware (Waveshare ESP32-S3-Touch-LCD-1.54) the indicator is a
grid of 1-4 tiles on the 240×240 panel, laid out to fill the screen, each filled
with its state colour and captioned with its `label`. `idle` is a dim
white fill rather than truly off, because on a backlit panel "off" and "broken"
look identical. The colours and the protocol are identical either way; swapping
the panel for nine NeoPixels is a firmware-local change.

Tile index `i` is a screen position. **The firmware never sees a session id.**
Session → tile mapping, and paging, are owned entirely by the daemon.
