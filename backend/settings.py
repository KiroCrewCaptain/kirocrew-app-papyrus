"""App-wide Papyrus settings: which agent the Co-author button opens.

One small JSON file, ``<data dir>/settings.json``, beside ``projects/``. App Kit
has no settings store an app can read (``setup.configSchema`` is read by
nothing), so the app keeps this the way it keeps each paper's ``.papyrus.json``:
its own file in ``ctx.data_dir``, read through the gateway's pinned reader and
written atomically.

``coauthor_agent`` is one of:

* ``"builtin"`` (the default): the Co-author chat runs on the person's default
  agent and loads the ``papyrus-*`` skills this app ships.
* ``"custom"``: the chat runs on the agent named by ``custom_agent``, a kiro
  agent the person installed, which brings its own prompt and skills.

The gateway stores an agent name it cannot resolve as typed and answers with the
default agent, silently. So the app checks itself that the named agent is
installed, and reports the agent the button will really open
(``effective_agent``): ``""``, the built-in one, when the custom agent is missing.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any

from . import store
from ._fs import atomic_write
from ._host import FileTooLargeError, read_bytes_nofollow

logger = logging.getLogger("kirocrew.app.papyrus")

SETTINGS_FILENAME = "settings.json"

#: The file holds two short keys; anything larger is not one this app wrote.
SETTINGS_MAX_BYTES = 16 * 1024

COAUTHOR_AGENT_KEY = "coauthor_agent"
CUSTOM_AGENT_KEY = "custom_agent"
BUILTIN = "builtin"
CUSTOM = "custom"
#: Every value ``coauthor_agent`` may hold. Anything else reads as the default.
COAUTHOR_AGENTS = (BUILTIN, CUSTOM)

#: A kiro agent name: one segment of letters, digits, ``.``, ``_`` and ``-``. It
#: also becomes a file-name pattern below, so nothing that globs or separates a
#: path gets through. ``\Z``, not ``$``, so a trailing newline is refused.
AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

#: An agent config is a few KiB; a bigger file is not read.
AGENT_CONFIG_MAX_BYTES = 1024 * 1024

_WRITE_LOCK = threading.Lock()


def valid_agent_name(name: object) -> bool:
    return isinstance(name, str) and AGENT_NAME_RE.match(name) is not None


def settings_path(root: Path | None = None) -> Path:
    return store.data_dir(root) / SETTINGS_FILENAME


def read_settings(root: Path | None = None) -> dict[str, str]:
    """The saved settings, each key validated; the default for anything else.

    Absent, unreadable, oversized, not JSON, not an object, or a value outside
    the rules: each reads as the default, so a damaged file can never name an
    agent. ``custom`` without a valid name is the built-in agent.
    """
    data = store.data_dir(root)
    try:
        raw = read_bytes_nofollow(
            str(data / SETTINGS_FILENAME),
            str(data.resolve()),
            max_bytes=SETTINGS_MAX_BYTES,
            within_root_is_canonical=True,
        )
    except (OSError, FileTooLargeError):
        raw = None
    loaded: Any = {}
    if raw is not None:
        try:
            loaded = json.loads(raw.decode("utf-8"))
        except ValueError:
            loaded = {}
    if not isinstance(loaded, dict):
        loaded = {}
    name = loaded.get(CUSTOM_AGENT_KEY)
    name = name if valid_agent_name(name) else ""
    mode = loaded.get(COAUTHOR_AGENT_KEY)
    mode = mode if mode in COAUTHOR_AGENTS and (mode == BUILTIN or name) else BUILTIN
    return {COAUTHOR_AGENT_KEY: mode, CUSTOM_AGENT_KEY: name}


def write_settings(mode: str, custom_agent: str | None, root: Path | None = None) -> None:
    """Save *mode*, and *custom_agent* unless it is ``None`` (keep the saved name).

    The caller has validated both; this re-checks so no path can save a value the
    reader would refuse.
    """
    with _WRITE_LOCK:
        current = read_settings(root)
        name = current[CUSTOM_AGENT_KEY] if custom_agent is None else custom_agent
        if mode not in COAUTHOR_AGENTS or (name and not valid_agent_name(name)):
            raise ValueError("invalid co-author agent setting")
        if mode == CUSTOM and not name:
            raise ValueError("a custom co-author agent needs a name")
        payload = {COAUTHOR_AGENT_KEY: mode, CUSTOM_AGENT_KEY: name}
        atomic_write(settings_path(root), json.dumps(payload, indent=2), fsync=True, newline="")


def agents_dir() -> Path:
    """Where kiro-cli keeps the global agent configs."""
    return Path.home() / ".kiro" / "agents"


def agent_installed(name: str, directory: Path | None = None) -> bool:
    """Whether a global agent config declares ``"name": <name>``.

    Only ``<name>.json`` and ``*-<name>.json`` are opened (installers that name
    their files ``<source>-<package>-<agent>.json`` use the second), so the other
    agents' configs are never read. Each one goes through the gateway's pinned
    reader, capped.

    shortcut: looks at the global ``~/.kiro/agents`` only, not a project's own
    ``.kiro/agents``; widen it if an agent installed per project should count.
    """
    if not valid_agent_name(name):
        return False
    folder = directory if directory is not None else agents_dir()
    try:
        candidates = sorted(
            {p for pattern in (f"{name}.json", f"*-{name}.json") for p in folder.glob(pattern)}
        )
        root = str(folder.resolve())
    except OSError:
        return False
    for path in candidates:
        try:
            raw = read_bytes_nofollow(
                str(path), root, max_bytes=AGENT_CONFIG_MAX_BYTES, within_root_is_canonical=True
            )
        except (OSError, FileTooLargeError):
            continue
        if raw is None:
            continue
        try:
            config = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(config, dict) and config.get("name") == name:
            return True
    return False


def settings_payload(root: Path | None = None, directory: Path | None = None) -> dict[str, Any]:
    """What ``GET /settings`` answers: the choice, whether the custom agent is
    installed, and the agent the Co-author button will really open (``""`` for
    the built-in one)."""
    saved = read_settings(root)
    name = saved[CUSTOM_AGENT_KEY]
    installed = bool(name) and agent_installed(name, directory)
    effective = name if saved[COAUTHOR_AGENT_KEY] == CUSTOM and installed else ""
    return {
        COAUTHOR_AGENT_KEY: saved[COAUTHOR_AGENT_KEY],
        CUSTOM_AGENT_KEY: name,
        "custom_agent_installed": installed,
        "effective_agent": effective,
    }
