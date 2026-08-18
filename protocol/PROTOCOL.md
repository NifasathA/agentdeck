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

### `slot` — set the state of one physical key/LED

```json
{"t":"slot","i":0,"agent":"claude","state":"working","reason":null,"label":"api-refactor"}
```

| field   | type          | required | notes |
|---------|---------------|----------|-------|
| `i`     | int 0–8       | yes      | physical slot index. Out-of-range → dropped. |
| `agent` | string        | no       | `claude` \| `codex` \| `generic`. Display only. |
| `state` | string        | yes      | see **States**. Unknown → dropped. |
| `reason`| string\|null  | no       | why we are in this state (e.g. `permission_prompt`). Display only. |
| `label` | string\|null  | no       | short human label, drawn in the tile. A string sets it; null or omitted clears it, so a freed tile never keeps the previous session's name. Truncated to 9 chars by the firmware. |

The device holds the last `slot` it was told per index. There is no "clear all";
the daemon sets a slot to `idle` to blank it.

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

Device replies `{"t":"pong"}`.

---

## Device → daemon

### `hello` — emitted once on boot, and in reply to `ping` losses

```json
{"t":"hello","fw":"0.1.0"}
```

The daemon treats `hello` as "the device just came up and has forgotten
everything" and re-sends every slot it owns.

### `key`

```json
{"t":"key","i":0,"press":"short"}
```

`press` is `short` or `long` (long = held ≥ 600 ms). Emitted on **release** for
`short`, and at the 600 ms threshold for `long` (so a long press emits exactly
one event, and no `short` follows it).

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
grid of tiles on the 240×240 panel — one tile per slot, 2×2 for four slots — each
filled with its state colour and captioned with its `label`. `idle` is a dim
white fill rather than truly off, because on a backlit panel "off" and "broken"
look identical. The colours and the protocol are identical either way; swapping
the panel for nine NeoPixels is a firmware-local change.

Slot index `i` is a physical key. **The firmware never sees a session id.**
Session → slot mapping is owned entirely by the daemon.
