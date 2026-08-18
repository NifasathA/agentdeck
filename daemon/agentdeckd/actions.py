"""Acting on a session: bring its terminal to the front.

Everything here is best-effort and must never raise at the caller. Failing to
focus a window is a disappointment, not an error worth breaking the deck over.

Hook payloads do not say which window a session lives in, so `deck.sh` captures
what it can from its own process -- the controlling TTY and `TERM_PROGRAM` --
and passes them as query parameters. That is enough to find the window for the
terminals that expose one; VS Code is handled by folder instead, because its
integrated terminal tabs are not scriptable.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from typing import Optional

log = logging.getLogger(__name__)

TIMEOUT_S = 3.0

# TERM_PROGRAM values we know how to bring forward by TTY.
_APPLESCRIPT_BY_TERM = {
    "iTerm.app": """
        tell application "iTerm2"
          repeat with w in windows
            repeat with t in tabs of w
              repeat with s in sessions of t
                if tty of s is "{tty}" then
                  select w
                  select t
                  activate
                  return "ok"
                end if
              end repeat
            end repeat
          end repeat
        end tell
        return "notfound"
    """,
    "Apple_Terminal": """
        tell application "Terminal"
          repeat with w in windows
            repeat with t in tabs of w
              if tty of t is "{tty}" then
                set selected of t to true
                set frontmost of w to true
                activate
                return "ok"
              end if
            end repeat
          end repeat
        end tell
        return "notfound"
    """,
}


# TERM_PROGRAM is not the macOS application name.
_APP_NAME_BY_TERM = {
    "WarpTerminal": "Warp",
    "Hyper": "Hyper",
    "ghostty": "Ghostty",
    "alacritty": "Alacritty",
    "kitty": "kitty",
    "tmux": "Terminal",  # best guess; tmux hides the real host terminal
}


def _run(argv: list[str]) -> Optional[str]:
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=TIMEOUT_S, check=False
        )
    except Exception as exc:
        log.debug("focus command failed: %s", exc)
        return None
    if done.returncode != 0:
        log.debug("focus command exited %d: %s", done.returncode, done.stderr.strip()[:200])
        return None
    return done.stdout.strip()


# Raise an existing VS Code window by title, without opening anything. Deliberately
# NOT `code <folder>`: that spawns a new window whenever the folder is not already
# open, so tapping tiles would litter the screen with windows.
_VSCODE_RAISE = """
    tell application "System Events"
      if not (exists process "Code") then return "noapp"
      tell process "Code"
        repeat with w in windows
          if name of w contains "{needle}" then
            perform action "AXRaise" of w
            set frontmost to true
            return "ok"
          end if
        end repeat
      end tell
    end tell
    return "notfound"
"""


def _focus_vscode(cwd: Optional[str]) -> bool:
    """VS Code's terminal tabs are not scriptable, so raise the project window.

    Sessions sharing one window cannot be told apart -- the best available
    outcome is the right window, not the right tab. Window titles are usually
    "file - folder", so try each path component from the deepest up.
    """
    parts = [p for p in (cwd or "").split("/") if p]
    for needle in reversed(parts):
        if _run(["osascript", "-e", _VSCODE_RAISE.format(needle=needle)]) == "ok":
            log.info("raised the VS Code window matching %r", needle)
            return True
    # No window matched: bring the app forward rather than doing nothing.
    log.info("no VS Code window matched %s; activating the app", cwd)
    return _run(["osascript", "-e", 'tell application "Visual Studio Code" to activate']) is not None


def _focus_by_tty(term: str, tty: Optional[str]) -> bool:
    script = _APPLESCRIPT_BY_TERM.get(term)
    if script is None or not tty:
        return False
    out = _run(["osascript", "-e", script.format(tty=tty)])
    if out == "ok":
        return True
    if out == "notfound":
        log.info("no %s window owns %s", term, tty)
    return False


def focus(term: Optional[str], tty: Optional[str], cwd: Optional[str]) -> bool:
    """Bring a session's terminal forward. Returns whether it worked."""
    if term == "vscode":
        return _focus_vscode(cwd)
    if term in _APPLESCRIPT_BY_TERM:
        return _focus_by_tty(term, tty)
    if term:
        # No per-tab rule for this one: activating the app at least gets you
        # close. TERM_PROGRAM is not the application name, hence the map.
        app = _APP_NAME_BY_TERM.get(term, term.removesuffix(".app"))
        log.info("no per-window rule for TERM_PROGRAM=%s; activating %s", term, app)
        return _run(["osascript", "-e", f'tell application "{app}" to activate']) is not None
    log.info("session has no terminal info; nothing to focus")
    return False


def focus_async(term: Optional[str], tty: Optional[str], cwd: Optional[str]) -> None:
    """Fire and forget, so a slow AppleScript never stalls the serial reader."""

    def run() -> None:
        try:
            focus(term, tty, cwd)
        except Exception:
            log.exception("focus raised")

    threading.Thread(target=run, name="focus", daemon=True).start()
