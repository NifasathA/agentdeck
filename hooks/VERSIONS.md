# Validated against

Hook APIs on both tools move fast. This records exactly what was checked, when,
and where. If a hook stops firing, re-verify against the live docs before
changing anything else.

| what | version | checked |
|------|---------|---------|
| Claude Code CLI | 2.1.229 | 2026-08-12 |
| Codex CLI | 0.144.5 | 2026-08-12 (not yet wired -- Phase 1) |

Source: <https://code.claude.com/docs/en/hooks> (fetched 2026-08-12; the old
`docs.claude.com/en/docs/claude-code/hooks` URL 301s here now).

## Claude Code — what Phase 0 relies on

- Handler type: `command`. JSON arrives on **stdin**. This is the bulletproof
  path; `http` handler schema was not used and is not relied on.
- Events used: `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `Notification`,
  `Stop`. All exist in 2.1.229's documented event list.
- Fields consumed: `session_id`, `hook_event_name`, `cwd`, and `source`
  (Notification only). All confirmed present in the documented payloads.
  Everything else in the payload is ignored.
- `Notification` supports a `matcher`; the documented values include
  `permission_prompt`, `idle_prompt`, `auth_success`, `agent_needs_input`,
  `agent_completed`, and the `elicitation_*` family. We wire the first two, as
  **separate matcher groups** — regex alternation in a Notification matcher was
  not verified, so we do not depend on it.
- `Stop` and `UserPromptSubmit` do **not** support matchers.

Not relied on: `PermissionRequest`, `TeammateIdle`, `SubagentStop`, blocking
decisions, or any handler type other than `command`. Those are Phase 1-2.

## Codex — known asymmetry (not implemented yet)

Recorded so Phase 1 does not rediscover it:

- Stable `notify` key fires on exactly one event (`agent-turn-complete`), passes
  JSON as **`argv[1]`, not stdin**, is **user-level config only**, and cannot block.
- Experimental `codex_hooks = true` adds PreToolUse / PostToolUse / Stop /
  PermissionRequest; experimental, and disabled on Windows.
- Consequence: `working` / `waiting` / inline-approve are per-session
  *capabilities* the daemon reports, never global assumptions.
