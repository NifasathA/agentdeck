#!/bin/sh
# AgentDeck approval shim for Claude Code's PermissionRequest hook.
#
# Unlike deck.sh this one BLOCKS: it holds the session while the deck waits for
# a thumb. That is the point. Everything else about it is built so that holding
# is the only thing it can do wrong.
#
# The safety rule: this script may only ever emit an "allow" that a human
# explicitly gave on the device. Every other outcome -- no daemon, no deck, no
# answer, a timeout, a malformed reply, curl missing -- prints nothing at all,
# and printing nothing means Claude Code runs its normal permission flow and
# asks you in the terminal, exactly as it would without AgentDeck installed.
#
# Verified against Claude Code 2.1.229: a hook that times out does not block
# the tool call and does not approve it. See hooks/VERSIONS.md.
set -u

URL="${AGENTDECK_DECISION_URL:-http://127.0.0.1:8787/decision}"
# Slightly longer than the daemon's own wait, so the daemon is what times out
# and we get its considered answer rather than cutting it off.
MAX_WAIT="${AGENTDECK_APPROVE_TIMEOUT:-130}"

payload=$(cat 2>/dev/null) || exit 0
[ -n "$payload" ] || exit 0

tty=$(ps -o tty= -p "$PPID" 2>/dev/null | tr -d ' ')
case "$tty" in
  ""|"??") tty="" ;;
  /dev/*) ;;
  *) tty="/dev/$tty" ;;
esac
term=$(printf '%s' "${TERM_PROGRAM:-}" | tr -cd 'A-Za-z0-9._-')
tty=$(printf '%s' "$tty" | tr -cd 'A-Za-z0-9._/-')

response=$(printf '%s' "$payload" | curl -s \
  --max-time "$MAX_WAIT" --connect-timeout 1 \
  -X POST -H 'Content-Type: application/json' \
  --data-binary @- "$URL?tty=$tty&term=$term" 2>/dev/null) || exit 0

# Only two answers are actionable, and both must be exact. Anything else --
# including an empty response, "escalate", or garbage -- falls through to the
# terminal prompt.
case "$response" in
  *'"decision":"allow"'*)   decision="allow" ;;
  *'"decision":"deny"'*)    decision="deny" ;;
  *) exit 0 ;;
esac

printf '{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":"%s","reason":"AgentDeck: %s on the deck"}}\n' \
  "$decision" "$decision"
exit 0
