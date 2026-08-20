"""Working out which project a session belongs to.

A session's identity is its project, not whichever directory the agent happens
to be standing in. `cwd` moves constantly -- into `daemon/`, into `firmware/` --
and naming tiles after it means the tile you learned to recognise renames
itself mid-session, or picks up a subdirectory name when the daemon restarts
while a session is already running.

Walking up for a project marker is enough, and stays pure filesystem: no
subprocess per session, and the answer is cached because a path's project root
does not change under us.
"""

from __future__ import annotations

import os
from typing import Dict, Optional

# A checkout is the strongest statement of "this is one project". Build files
# are weaker: a subpackage has its own pyproject.toml, so trusting the nearest
# one names a session `daemon` when it belongs to `agentdeck`.
VCS_MARKERS = (".git", ".hg")
BUILD_MARKERS = ("pyproject.toml", "package.json", "Cargo.toml", "go.mod")

_cache: Dict[str, Optional[str]] = {}


def project_root(cwd: Optional[str]) -> Optional[str]:
    """The nearest ancestor holding a project marker, or None."""
    if not cwd:
        return None
    if cwd in _cache:
        return _cache[cwd]

    path = os.path.abspath(cwd)
    found = None
    nearest_build = None
    while True:
        if any(os.path.exists(os.path.join(path, m)) for m in VCS_MARKERS):
            found = path  # a checkout wins outright, however far up it is
            break
        if nearest_build is None and any(
            os.path.exists(os.path.join(path, m)) for m in BUILD_MARKERS
        ):
            nearest_build = path  # remember, but keep looking for a checkout
        parent = os.path.dirname(path)
        if parent == path:  # reached /
            break
        path = parent

    found = found or nearest_build
    _cache[cwd] = found
    return found


def project_label(cwd: Optional[str]) -> Optional[str]:
    """What to call this session: the project's name, else the directory's."""
    root = project_root(cwd)
    if root:
        return os.path.basename(root) or None
    if cwd:
        return os.path.basename(cwd.rstrip("/")) or None
    return None
