#!/bin/sh
# AgentDeck hook shim for Claude Code.
#
# Reads the hook JSON on stdin and forwards it to the local daemon. It must
# never block, never fail, and never print anything: a dead daemon is a silent
# no-op, not a stalled agent.
#
# Hook payloads say nothing about which window a session lives in, so we add
# what this process can see about itself -- the agent's controlling TTY and the
# terminal it is running under -- as query parameters. Passing them in the URL
# keeps this script free of any JSON surgery.
#
# Install: see hooks/claude/settings.sample.json
set -u

URL="${AGENTDECK_URL:-http://127.0.0.1:8787/claude}"

payload=$(cat 2>/dev/null) || exit 0
[ -n "$payload" ] || exit 0

# $PPID is the agent process; its controlling TTY is the terminal to focus.
tty=$(ps -o tty= -p "$PPID" 2>/dev/null | tr -d ' ')
case "$tty" in
  ""|"??") tty="" ;;
  /dev/*) ;;
  *) tty="/dev/$tty" ;;
esac
# Strip anything that would need escaping; these are short identifiers like
# "ttys004" and "Apple_Terminal", and a weird value is not worth a dependency.
term=$(printf '%s' "${TERM_PROGRAM:-}" | tr -cd 'A-Za-z0-9._-')
tty=$(printf '%s' "$tty" | tr -cd 'A-Za-z0-9._/-')

# Background the request, cap it hard, and detach every fd so the agent is not
# waiting on our child to close stdout.
(
  printf '%s' "$payload" | curl -s -o /dev/null \
    --max-time 1 --connect-timeout 1 \
    -X POST -H 'Content-Type: application/json' \
    --data-binary @- "$URL?tty=$tty&term=$term"
) >/dev/null 2>&1 </dev/null &

exit 0
