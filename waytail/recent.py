from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path


# Short enough to leave most of the list in view below it.
RECENT_LIMIT = 3


def _path() -> Path:
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(state) / "waytail" / "recent-exits.json"


def recent_exits() -> tuple[str, ...]:
    try:
        keys = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(keys, list):
        return ()
    return tuple(key for key in keys if isinstance(key, str))[:RECENT_LIMIT]


def remember_exit(key: str) -> None:
    recent = recent_exits()
    updated = (key, *(other for other in recent if other != key))[:RECENT_LIMIT]
    if updated == recent:
        return
    path = _path()
    # The list is a convenience, so a read-only home only costs the memory
    # of it. Only the user may read where they have been connecting.
    with contextlib.suppress(OSError):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
