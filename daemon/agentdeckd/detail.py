"""Turning a hook payload into something readable on a 240x240 panel.

Pure functions. The screen fits about 38 characters per line at text size 1, so
everything here is about choosing what matters and saying it briefly.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

# What the panel can show without scrolling: 38 columns, ~12 lines of body.
LINE_CHARS = 38
BODY_LINES = 12
BODY_CHARS = LINE_CHARS * BODY_LINES

# The device scrolls, so "readable" now means "we send you all of it" rather
# than "it fits on one screen". Past this the daemon truncates the body, and a
# truncated command must never be approvable: approving what you cannot read is
# exactly the failure this device must not invent. Deny stays available --
# denying something unread is always safe.
MAX_APPROVE_CHARS = BODY_CHARS


def summarize_tool(tool_name: Optional[str], tool_input: Any) -> str:
    """The one thing worth showing about a tool call.

    Bash is the case that matters -- it is the tool whose approval carries real
    consequences -- so its command is shown verbatim rather than summarised.
    """
    if not isinstance(tool_input, dict):
        return "" if tool_input is None else str(tool_input)[:BODY_CHARS]

    if tool_name == "Bash":
        return str(tool_input.get("command", ""))[:BODY_CHARS]
    for key in ("file_path", "path", "pattern", "url", "query", "prompt"):
        if key in tool_input:
            return str(tool_input[key])[:BODY_CHARS]
    try:
        return json.dumps(tool_input, separators=(",", ":"))[:BODY_CHARS]
    except (TypeError, ValueError):
        return str(tool_input)[:BODY_CHARS]


def fits_on_screen(text: str) -> bool:
    return len(text) <= MAX_APPROVE_CHARS


# The opening words of a prompt almost always identify the task, and the panel
# is small: better a readable fragment than a wall of tiny text.
PROMPT_CHARS = 76


def clean_prompt(prompt: Optional[str]) -> str:
    """One line of the user's own words. Newlines and runs of space collapse."""
    if not prompt:
        return ""
    return " ".join(prompt.split())[:PROMPT_CHARS]


def detail_message(
    label: Optional[str],
    state: str,
    tool: Optional[str],
    body: str,
    cwd: Optional[str] = None,
    actions: str = "none",
    pending_id: Optional[str] = None,
    prompt: Optional[str] = None,
) -> Dict[str, Any]:
    """The `detail` wire message.

    `actions` is what the device should offer: "none", "deny" (the command is
    too long to read in full), or "both".
    """
    return {
        "t": "detail",
        "label": (label or "session")[:20],
        "state": state,
        "tool": (tool or "")[:20],
        "cwd": (cwd or "")[:LINE_CHARS],
        "prompt": clean_prompt(prompt),
        "body": body[:BODY_CHARS],
        "actions": actions,
        "id": pending_id or "",
    }
