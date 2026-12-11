"""App-wide Papyrus settings: which agent opens beside a paper.

One small JSON file, ``<data dir>/settings.json``, beside ``projects/``. App Kit
has no settings store an app can read (``setup.configSchema`` is read by
nothing), so the app keeps this the way it keeps each paper's ``.papyrus.json``:
its own file in ``ctx.data_dir``, read through the gateway's pinned reader and
written atomically.

``agent`` is one of:

* ``"builtin"`` (the default): the paper's chat runs on the person's default
  agent and loads the ``papyrus-*`` skills this app ships.
* ``"custom"``: the chat runs on the agent named by ``custom_agent``, a kiro
  agent the person installed, which brings its own prompt and skills.

The person picks that agent from a list of the agents installed on this
computer (:func:`installed_agents`); there is no free-text name, and the route
refuses to save a name that is not in the list. The gateway stores an agent name
it cannot resolve as typed and answers with the default agent, silently, and an
agent can be removed after it was saved. So the app also reports the agent the
button will really open (``effective_agent``): ``""``, the built-in one, when the
saved agent is missing.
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

AGENT_KEY = "agent"
CUSTOM_AGENT_KEY = "custom_agent"
BUILTIN = "builtin"
CUSTOM = "custom"
#: Every value ``agent`` may hold. Anything else reads as the default.
AGENT_MODES = (BUILTIN, CUSTOM)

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
    mode = loaded.get(AGENT_KEY)
    mode = mode if mode in AGENT_MODES and (mode == BUILTIN or name) else BUILTIN
    return {AGENT_KEY: mode, CUSTOM_AGENT_KEY: name}


def write_settings(mode: str, custom_agent: str | None, root: Path | None = None) -> None:
    """Save *mode*, and *custom_agent* unless it is ``None`` (keep the saved name).

    The caller has validated both; this re-checks so no path can save a value the
    reader would refuse.
    """
    with _WRITE_LOCK:
        current = read_settings(root)
        name = current[CUSTOM_AGENT_KEY] if custom_agent is None else custom_agent
        if mode not in AGENT_MODES or (name and not valid_agent_name(name)):
            raise ValueError("invalid Papyrus agent setting")
        if mode == CUSTOM and not name:
            raise ValueError("a custom Papyrus agent needs a name")
        payload = {AGENT_KEY: mode, CUSTOM_AGENT_KEY: name}
        atomic_write(settings_path(root), json.dumps(payload, indent=2), fsync=True, newline="")


def agents_dir() -> Path:
    """Where kiro-cli keeps the global agent configs."""
    return Path.home() / ".kiro" / "agents"


#: At most this many configs are read for the list; the rest are left out.
#: shortcut: a cap, not paging; raise it if someone keeps more agents than this.
AGENT_CONFIGS_MAX = 500


def installed_agents(directory: Path | None = None) -> list[str]:
    """The agent names the global agent configs declare, sorted, each once.

    Every ``*.json`` in the folder is read through the gateway's pinned reader
    (no symlink followed, each one capped) and only its ``"name"`` is kept, and
    only when it is a valid agent name. Nothing else of a config leaves here.

    shortcut: looks at the global ``~/.kiro/agents`` only, not a project's own
    ``.kiro/agents``; widen it if an agent installed per project should count.
    """
    folder = directory if directory is not None else agents_dir()
    try:
        candidates = sorted(folder.glob("*.json"))[:AGENT_CONFIGS_MAX]
        root = str(folder.resolve())
    except OSError:
        return []
    names: set[str] = set()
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
        name = config.get("name") if isinstance(config, dict) else None
        if valid_agent_name(name):
            names.add(name)
    return sorted(names)


def agent_installed(name: str, directory: Path | None = None) -> bool:
    """Whether *name* is one of :func:`installed_agents`, the list the card offers."""
    return valid_agent_name(name) and name in installed_agents(directory)


def settings_payload(root: Path | None = None, directory: Path | None = None) -> dict[str, Any]:
    """What ``GET /settings`` answers: the choice, whether the custom agent is
    installed, the agent that will really open beside a paper (``""`` for the
    built-in one), and the installed agents the person can choose from (names
    only)."""
    saved = read_settings(root)
    name = saved[CUSTOM_AGENT_KEY]
    agents = installed_agents(directory)
    installed = bool(name) and name in agents
    effective = name if saved[AGENT_KEY] == CUSTOM and installed else ""
    return {
        AGENT_KEY: saved[AGENT_KEY],
        CUSTOM_AGENT_KEY: name,
        "custom_agent_installed": installed,
        "effective_agent": effective,
        "installed_agents": agents,
    }
