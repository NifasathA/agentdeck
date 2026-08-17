# AgentDeck — Claude Code Handoff

You (Claude Code) are picking up a greenfield hardware+software project. This doc is your
source of truth for what to build, what's already decided, and what not to do. Read it
fully before writing code. When something here conflicts with your instinct, this doc wins
unless you flag the conflict and get a human decision.

---

## 1. Mission

Build **AgentDeck**: an ESP32-S3 macropad + ambient RGB status display that shows the live
state of every running AI coding-agent session (Claude Code, Codex, anything with hooks)
and lets the user act on them with physical keys. It is **agent-agnostic** by design — a
small local daemon listens to any tool's lifecycle hooks; the device is a dumb, fast I/O
surface driven over USB serial.

The full design rationale lives in `docs/agent-deck-spec.md` (the human will drop it in).
This handoff embeds everything you need to start without it.

---

## 2. Ground-truth constraints (do not "fix" these — they're load-bearing)

These come from checking the current state of both tools. They shape the architecture; if
you design around symmetry you will build something broken.

- **Claude Code has a mature hook system** (~30 lifecycle events; handlers can be
  `command`, `http`, `prompt`, `agent`; hooks can *block* and return a decision). This is
  the tool we target first and fully.
- **Codex is asymmetric.** Two integration paths:
  - Stable `notify` key: fires on **exactly one** event (`agent-turn-complete`), hands the
    program JSON as **`argv[1]` (NOT stdin)**, is **user-level only** (ignored in
    project-local config), and **cannot block**.
  - Experimental `codex_hooks = true`: exposes PreToolUse / PostToolUse / Stop /
    **PermissionRequest** (allow/deny/defer). It is **experimental and disabled on
    Windows**.
- **Consequence:** the daemon and firmware must let Codex-via-`notify` degrade gracefully
  to "done" pings only. "working / waiting / inline-approve" are per-session *capabilities*
  the daemon reports, not global assumptions.
- **Hook APIs on both tools move fast.** Event names and handler schemas have changed
  repeatedly. Do not hardcode faith in them: verify against live docs when you wire them,
  keep the wrapper scripts thin (a rename should be a one-line fix), and pin the versions
  you built against in `hooks/VERSIONS.md`.

If you cannot verify a hook detail against current docs, say so and use the `command`
handler (bulletproof, JSON on stdin, documented env vars) rather than guessing at `http`
schema.

---

## 3. Architecture (decided — don't redesign without asking)

```
Agents ──hooks (curl)──► agentdeckd (127.0.0.1) ──USB CDC (JSON lines)──► ESP32-S3 firmware
                              ▲  session table, state machine, approval broker  │
                              └──────────────── key/encoder events ─────────────┘
```

- **agentdeckd** (host daemon): owns the session table, session→slot mapping, state
  machine, serial I/O, and the blocking approval broker.
- **firmware** (ESP32-S3): reads keys/encoder, drives RGB + optional OLED, speaks
  newline-delimited JSON over USB CDC. Knows nothing about "sessions" — only slot indices.

**Why host-side logic:** the agents, hook payloads, terminal-focus actions, and approval
decisions all live on the host. Keep the ESP32 dumb.

---

## 4. Tech stack (decided)

- **Daemon:** Python 3.11+, FastAPI (loopback HTTP for hooks), `pyserial` (device link),
  `pytest`. Package with `uv` / `pyproject.toml`.
- **Firmware:** ESP32-S3 (native USB-OTG). **PlatformIO + Arduino framework** for speed
  (libs: Adafruit NeoPixel, an EC11 encoder lib, U8g2 for OLED). ESP-IDF is acceptable
  only if you have a concrete reason and flag it first.
- **Transport (Phase 0–2):** USB CDC only. No WiFi, no TinyUSB composite HID yet.

---

## 5. Repo layout to create

```
agentdeck/
  CLAUDE.md                 # this file (or symlink/copy)
  README.md
  docs/
    agent-deck-spec.md      # full spec (human provides)
  protocol/
    PROTOCOL.md             # the wire contract below, expanded
  daemon/
    pyproject.toml
    agentdeckd/
      __init__.py
      app.py                # FastAPI: /claude /codex /generic /decision
      state.py              # pure event→state machine (heavily unit-tested)
      sessions.py           # session table + slot assignment/overflow
      serial_link.py        # pyserial read/write threads, JSON framing
      actions.py            # focus terminal, send prompt, resolve approval
    tests/
      test_state.py
      test_sessions.py
      test_serial_fake.py   # loopback fake, no hardware
  firmware/
    platformio.ini
    src/main.cpp
  hooks/
    VERSIONS.md             # pinned tool versions you validated against
    claude/deck.sh
    codex/deck_notify.py
    codex/deck_hook.sh      # experimental codex_hooks path (Phase 2)
```

---

## 6. Wire protocol contract (daemon ⇄ device)

Newline-delimited JSON. Implement exactly this in Phase 0; expand in `protocol/PROTOCOL.md`.

**Daemon → device:**
```json
{"t":"slot","i":0,"agent":"claude","state":"working","reason":null,"label":"api-refactor"}
{"t":"cfg","brightness":30}
{"t":"ping"}
```

**Device → daemon:**
```json
{"t":"hello","fw":"0.1.0"}
{"t":"key","i":0,"press":"short"}     // or "long"
{"t":"enc","d":-1}                     // rotation tick
{"t":"enc","press":"short"}            // encoder button
```

**States:** `idle | working | waiting | approval | done | error`

**LED semantics (firmware):**
| state    | LED                  |
|----------|----------------------|
| idle     | off / dim white      |
| working  | slow-pulse cyan      |
| waiting  | solid amber          |
| approval | blinking amber       |
| done     | solid green          |
| error    | solid red            |

Slot index `i` is a physical key (0–8). The daemon owns session→slot mapping; firmware
never sees a session id.

---

## 7. Phase 0 — the ONLY thing to build first

Prove the end-to-end loop with **one key + one NeoPixel**. Do not build all nine keys, the
OLED, the encoder, or inline-approve until Phase 0 passes. Ergonomics get validated on one
key before we replicate.

**Deliverables:**
1. `firmware/` sketch: init USB CDC; drive 1 NeoPixel; read 1 key (internal pull-up → GND);
   on boot emit `{"t":"hello",...}`; parse `slot`/`cfg`/`ping`; on key press emit `key`.
   Cap global brightness at 30%.
2. `daemon/`: FastAPI on `127.0.0.1:8787` with `POST /claude`; `state.py` mapping
   Claude Code events → states; `serial_link.py` pushing `slot` messages to the device.
3. `hooks/claude/deck.sh`: reads hook JSON on stdin, backgrounds a `curl` to the daemon,
   never blocks the agent, fails silently.
4. Wire `SessionStart`, `PreToolUse`, `Notification` (matcher `permission_prompt|idle_prompt`),
   `Stop` in a sample `.claude/settings.json` under `hooks/claude/`.

**Event → state map for Phase 0:**
- `SessionStart` / `PreToolUse` / `UserPromptSubmit` → `working`
- `Notification` (permission_prompt | idle_prompt) → `waiting`
- `Stop` → `done`

**Definition of done (must all hold):**
- [ ] `pytest` green: `state.py` covered as a pure function; `serial_link` tested against a
      fake loopback (no hardware needed in CI).
- [ ] With the device plugged in and the daemon running, starting a Claude Code session
      turns the LED cyan; triggering a permission prompt turns it **amber**; finishing a
      turn turns it **green**.
- [ ] Pressing the key logs a `key` event in the daemon.
- [ ] Killing the daemon does not break the Claude Code session (hooks fail silent).
- [ ] `README.md` documents flash + run + hook-install in <10 steps.

Provide a `MANUAL-TEST.md` checklist for the hardware smoke test (the human runs it; you
can't press a physical button).

---

## 8. Later phases (context only — do NOT start these yet)

- **Phase 1:** 9 keys, 9 LEDs, EC11 encoder, SSD1306 OLED labels, full Claude Code hook
  set, Codex `notify` (done-only), focus-on-press, session→slot overflow via encoder.
- **Phase 2:** blocking approval broker (`/decision/{id}` long-poll); Codex `codex_hooks`
  PermissionRequest inline approve/deny.
- **Phase 3:** TinyUSB HID passthrough macros; WiFi/WebSocket transport; mobile push mirror.

---

## 9. Guardrails (hard rules)

- **Git:** never add Claude/AI as a commit author, co-author, or contributor. No
  `Co-Authored-By: Claude` trailers, no AI attribution in commits, PRs, `AUTHORS`, or
  `CONTRIBUTORS`. Commit as the human only.
- **Security:** bind the daemon to `127.0.0.1` only. The approval-decision endpoint is
  loopback-only — a physical key must never be the sole path to approve a destructive
  action, and nothing on the LAN should ever reach the decision broker.
- **Hooks must never block or crash the agent:** background the network call, hard-cap any
  timeout, swallow all errors. A dead daemon = silent no-op, never a stalled agent.
- **No scope creep in Phase 0:** no WiFi, no TinyUSB composite HID, no OLED, no encoder,
  no inline-approve. If you think you need one, stop and ask.
- **Don't invent hook APIs:** verify event names/schemas against current docs; prefer the
  `command` handler; record what you validated in `hooks/VERSIONS.md`.
- **Ask before:** adding a heavyweight dependency, changing the wire protocol, switching
  firmware framework (Arduino→ESP-IDF), or altering the architecture in §3.
- **LED brightness capped at ~30%.** It's a status light on USB power, not a lamp.

---

## 10. Working style expected

- Small, reviewable commits with clear messages. One logical change per commit.
- Tests before/with the code for `state.py` and `sessions.py` (pure logic — no excuse to
  ship untested).
- When you hit a decision the human owns (pin choices, part substitutions, a hook API that
  changed), leave a concise `DECISIONS.md` entry and flag it — don't silently guess.
- Prefer boring, legible code over cleverness. This device's whole value is reliability;
  the firmware and hook scripts especially should be dumb and obviously correct.

---

## 11. First session — do exactly this, in order

1. Scaffold the repo per §5. Init git (human as author). Add `README.md` stub + `.gitignore`.
2. Write `protocol/PROTOCOL.md` from §6.
3. Build `daemon/`: `state.py` first (pure, fully unit-tested), then `serial_link.py`
   (with fake-loopback test), then `app.py` (`POST /claude`).
4. Write `hooks/claude/deck.sh` + sample `.claude/settings.json`.
5. Write the Phase 0 `firmware/src/main.cpp` + `platformio.ini`.
6. Write `MANUAL-TEST.md` and the flash/run/install steps in `README.md`.
7. Stop at the Phase 0 Definition of Done (§7) and hand back for the hardware smoke test.
   Do not start Phase 1.
