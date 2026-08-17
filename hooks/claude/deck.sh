#!/bin/sh
# AgentDeck hook shim for Claude Code.
#
# Reads the hook JSON on stdin and forwards it to the local daemon. It must
# never block, never fail, and never print anything: a dead daemon is a silent
# no-op, not a stalled agent.
#
# Install: see hooks/claude/settings.sample.json
set -u

URL="${AGENTDECK_URL:-http://127.0.0.1:8787/claude}"

payload=$(cat 2>/dev/null) || exit 0
[ -n "$payload" ] || exit 0

# Background the request, cap it hard, and detach every fd so the agent is not
# waiting on our child to close stdout.
(
  printf '%s' "$payload" | curl -s -o /dev/null \
    --max-time 1 --connect-timeout 1 \
    -X POST -H 'Content-Type: application/json' \
    --data-binary @- "$URL"
) >/dev/null 2>&1 </dev/null &

exit 0
