"""Every place Papyrus reaches into the Kiro Crew gateway, in one module.

An external app's Python runs inside the gateway process. Papyrus needs two
kinds of host surface, and both are public:

1. **The App Kit context** handed to its hooks (``ctx``): the data directory,
   the owner gate (``ctx.require_owner``), the audit log (``ctx.audit``),
   outbound redaction (``ctx.scrub``) and the verified download
   (``ctx.verified_download``, App Kit level 20). Each is read off the context
   with ``getattr`` and has a fallback that is never MORE permissive than the
   host: no owner gate refuses everyone, no scrubber withholds the text, no
   audit sink logs locally, no downloader refuses the compiler install.

2. **The backend SDK**, ``kiro_crew.apps.backend_sdk`` (App Kit
   ``api-reference.md``, "Backend SDK"): the gateway's own sandboxed spawn, its
   sensitive-path gate, its pinned reader, its git config-hook scanner, its
   descriptor path lookup and its atomic write, each a delegate to the control
   the gateway itself enforces. Papyrus runs a TeX compiler and ``git`` over
   content that may have arrived by ``git clone`` from anywhere, so a copy of
   any of these here would be a control that looks present and drifts from the
   gateway's.

Nothing else in ``backend/`` names ``kiro_crew`` (``tests/test_no_host_imports.py``
pins that), and this module reaches only the backend SDK, lazily and by name,
through :func:`_host_attr`. Every name it uses was published by App Kit level
:data:`HOST_SDK_LEVEL` at the latest, and the package's own ``SDK_LEVEL`` is
checked as well as each name: on an older gateway the whole package reads as
absent. When a name is missing, the operation that needs it is REFUSED (compile
and git answer "sandbox unavailable", a path reads as sensitive, a settings read
fails, the compiler install fails with its reason), never run without it, and
``register_routes`` reports why through ``ctx.health``.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import threading
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

logger = logging.getLogger("kirocrew.app.papyrus")

APP_NAME = "papyrus"

#: The App Kit seam level of the context this app is written against: the owner
#: gate, the scrubber and the audit sink are level 1.
REQUIRED_SDK_LEVEL = 1

#: The public backend SDK package.
SDK = "kiro_crew.apps.backend_sdk"

#: The App Kit seam level that publishes every backend SDK name this app uses.
#: Level 21 added ``hide_data_home_secrets`` on the spawn names, which the
#: compiler needs; every other name used here is older.
HOST_SDK_LEVEL = 21

#: The App Kit seam level from which a person can choose the agent a paper's chat
#: opens on: the gateway's own agent list for an app's route (``ctx.agent_roster``,
#: level 26). ``ctx.chat_slots.open`` takes ``agent`` from level 24, so a host with
#: the list also has that. Below it every chat opens on the default agent.
AGENT_CHOICE_SDK_LEVEL = 26

#: Shown when the gateway lacks the sandboxed spawn. Names the cause and what the
#: operator can do, without an internal module path.
NO_HOST_SANDBOX = (
    "This Kiro Crew does not provide the sandboxed process launch Papyrus needs "
    "to run the compiler and git safely, so nothing was run. Update Kiro Crew."
)


# ── host resolution ─────────────────────────────────────────────────────────


def _host_attr(module: str, name: str) -> Any | None:
    """``module.name`` from the running gateway, or ``None`` when it has none.

    The one seam tests replace: a fake host answers here, so no test needs a
    Kiro Crew install. A name whose binding fails is not provided.
    """
    try:
        mod = importlib.import_module(module)
        return getattr(mod, name, None)
    except Exception:  # noqa: BLE001 - any import or binding failure means "not provided"
        return None


def sdk_package_level() -> int:
    """The backend SDK's own ``SDK_LEVEL``; 0 when the package is absent."""
    level = _host_attr(SDK, "SDK_LEVEL")
    return level if isinstance(level, int) and not isinstance(level, bool) else 0


def _sdk(name: str) -> Any | None:
    """One backend SDK name, or ``None`` when the package is absent or too old.

    A name an older gateway spells the same way may not be the control this app
    was written against, so below :data:`HOST_SDK_LEVEL` every name reads as
    absent.
    """
    if sdk_package_level() < HOST_SDK_LEVEL:
        return None
    return _host_attr(SDK, name)


def _sdk_error(name: str) -> tuple[type[BaseException], ...]:
    """The SDK's exception class *name* as an ``except`` tuple; empty when absent."""
    err = _sdk(name)
    return (err,) if isinstance(err, type) and issubclass(err, BaseException) else ()


# ── route records ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Route:
    """One ``hooks.routes`` record, accepted structurally by the gateway.

    A level-1 ``RouteRegistry`` takes any record with a str ``method``, a str
    ``path`` (relative to ``/api/apps/papyrus``) and a callable
    ``handler(request, ctx)``.
    """

    method: str
    path: str
    handler: Callable[[Any, Any], Awaitable[Any]]


#: What each group of backend SDK names is needed for, for the health report.
_CAPABILITIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "compiling and git are refused: this Kiro Crew has no sandboxed process launch",
        ("run_sandboxed_async", "minimal_env", "SandboxUnavailableError", "OutputLimitExceeded"),
    ),
    (
        "git is refused: this Kiro Crew cannot check a repository's git hooks",
        ("git_hook_disable_args_async", "GitHookScanError"),
    ),
    (
        "every file is refused: this Kiro Crew has no sensitive-path gate",
        ("is_sensitive_path",),
    ),
    (
        "paper settings cannot be read: this Kiro Crew has no pinned file reader",
        ("read_bytes_nofollow", "FileTooLargeError"),
    ),
    (
        "the one-click compiler install is refused: this Kiro Crew has no descriptor "
        "path lookup or atomic install",
        ("fd_real_path", "atomic_write"),
    ),
)

_EXCEPTION_NAMES = frozenset(
    {"SandboxUnavailableError", "OutputLimitExceeded", "GitHookScanError", "FileTooLargeError"}
)


def _provided(name: str) -> bool:
    value = _sdk(name)
    if name in _EXCEPTION_NAMES:
        return isinstance(value, type) and issubclass(value, BaseException)
    return callable(value)


def capability_issues(ctx: Any) -> list[str]:
    """Why this gateway serves Papyrus only in part; ``[]`` when it serves all of it."""
    issues: list[str] = []
    if sdk_level(ctx) < REQUIRED_SDK_LEVEL or not callable(getattr(ctx, "require_owner", None)):
        issues.append(
            "every request is refused: this Kiro Crew has no owner gate for apps "
            f"(App Kit level {sdk_level(ctx)}, Papyrus needs {REQUIRED_SDK_LEVEL})"
        )
    if not redaction_available_on(ctx):
        issues.append("compiler and git output is withheld: this Kiro Crew has no redaction seam")
    package_level = sdk_package_level()
    if package_level < HOST_SDK_LEVEL:
        issues.append(
            "compiling, git, file reads and the compiler install are refused: this Kiro "
            f"Crew's backend SDK is at App Kit level {package_level}, and Papyrus needs "
            f"{HOST_SDK_LEVEL}. Update Kiro Crew."
        )
    else:
        for issue, names in _CAPABILITIES:
            if not all(_provided(name) for name in names):
                issues.append(issue)
    if not callable(getattr(ctx, "verified_download", None)):
        issues.append(
            "the one-click compiler install is refused: this Kiro Crew has no verified download"
        )
    return issues


# ── the bound app context ───────────────────────────────────────────────────

_ctx: Any | None = None
_ctx_lock = threading.Lock()


def bind(ctx: Any) -> None:
    """Remember the context the gateway handed to ``register_routes``.

    Papyrus's work reaches the context from places no request passes through
    (the compiler-install thread, the git and compiler runners), so the context
    is held here. A later context replaces an earlier one: an update or a
    re-enable hands a fresh one.
    """
    global _ctx
    with _ctx_lock:
        _ctx = ctx


def bound() -> Any | None:
    with _ctx_lock:
        return _ctx


def data_dir() -> Path:
    """The app's data directory (``<data home>/apps/papyrus/data``).

    Raises when no context is bound rather than guessing a location: a guess
    would put papers somewhere the gateway does not manage.
    """
    ctx = bound()
    path = getattr(ctx, "data_dir", None)
    if path is None:
        raise RuntimeError("papyrus: no app context is bound")
    return Path(path)


def sdk_level(ctx: Any) -> int:
    """The seam level the gateway reports; 0 for a gateway that predates the field."""
    level = getattr(ctx, "sdk_level", 0)
    return level if isinstance(level, int) and not isinstance(level, bool) else 0


# ── the agents a person can choose ──────────────────────────────────────────


def agent_choice_available() -> bool:
    """Whether this gateway lists its agents to an app and opens a chat on a named one."""
    ctx = bound()
    return sdk_level(ctx) >= AGENT_CHOICE_SDK_LEVEL and callable(getattr(ctx, "agent_roster", None))


async def agent_names(request: Any) -> list[str] | None:
    """The agent templates the dashboard's own agent picker offers, by name.

    ``[]`` on a gateway without the list, ``None`` when it could not be read. Bots
    are left out: the gateway never runs an app's chat as one. So is an agent only a
    markdown file declares, which some harnesses do not start. Only names are kept.
    """
    if not agent_choice_available():
        return []
    try:
        response = await bound().agent_roster(request)  # type: ignore[union-attr]
        if response.status != 200:
            return None
        body = bytes(response.body or b"")
        # The gateway compresses a long list for a browser that accepts it.
        if response.headers.get("Content-Encoding") == "gzip":
            body = zlib.decompress(body, 31)
        rows = json.loads(body)["agents"]
        return [
            row["name"]
            for row in rows
            if row.get("selection_kind") == "template"
            and not row.get("markdown_only")
            and isinstance(row["name"], str)
        ]
    except Exception:  # noqa: BLE001 - no list is an answer; the chat still opens
        logger.warning("papyrus: the agent list could not be read", exc_info=True)
        return None


# ── owner gate ──────────────────────────────────────────────────────────────


#: The level from which ``ctx.require_owner`` takes ``host_only``. The app runs below it.
HOST_ONLY_SDK_LEVEL = 115


async def require_owner(
    ctx: Any, request: Any, operation: str, *, host_only: bool = False
) -> Any | None:
    """``None`` when the caller is the dashboard owner, else the refusal to return.

    *operation* is bare (``"compile"``): the host prefixes the app name when it
    audits a denial. A gateway without the seam refuses everyone.

    *host_only* asks for the machine's owner alone. A gateway below
    :data:`HOST_ONLY_SDK_LEVEL` does not know the argument and gets the plain call. That
    is on purpose: a refusal there would take the action from its owner too.
    """
    gate = getattr(ctx, "require_owner", None)
    if not callable(gate):
        from aiohttp import web

        return web.json_response(
            {"error": "owner authorization required", "code": "owner_only"}, status=403
        )
    if host_only and sdk_level(ctx) >= HOST_ONLY_SDK_LEVEL:
        return await gate(request, operation, host_only=True)
    return await gate(request, operation)


# ── outbound redaction ──────────────────────────────────────────────────────


def redact(text: str) -> str | None:
    """*text* through the gateway's active redaction policy, or ``None``.

    ``None`` means the text must be withheld: the context has no scrubber, or the
    scrubber raised (a host whose companion policy could not compose raises on
    purpose, and the answer to that is not to show the text unscanned).
    """
    scrub = getattr(bound(), "scrub", None)
    outbound = getattr(scrub, "outbound", None)
    if not callable(outbound):
        return None
    try:
        result = outbound(text)
    except Exception:  # noqa: BLE001 - fail closed: withhold, never forward unscanned
        logger.warning("papyrus: redaction failed; output withheld")
        return None
    cleaned = getattr(result, "text", None)
    return cleaned if isinstance(cleaned, str) else None


def redaction_available_on(ctx: Any) -> bool:
    scrub = getattr(ctx, "scrub", None)
    return callable(getattr(scrub, "outbound", None))


# ── audit ───────────────────────────────────────────────────────────────────


def audit(operation: str, outcome: str, *, resources: str = "", error: str = "") -> None:
    """One security-event row through ``ctx.audit``. Fire-and-forget.

    *operation* is bare; the host records it as ``papyrus.<operation>``.
    """
    sink = getattr(bound(), "audit", None)
    record = getattr(sink, "record", None)
    if not callable(record):
        logger.info("papyrus: %s %s (no audit sink)", operation, outcome)
        return
    try:
        record(operation, outcome, resources=resources[:200], error=error[:200] if error else "")
    except Exception:  # noqa: BLE001 - auditing must never break the operation
        logger.debug("papyrus: audit emit failed", exc_info=True)


# ── sandboxed child processes ───────────────────────────────────────────────


class SandboxUnavailableError(RuntimeError):
    """No child was started: the gateway could not (or would not) sandbox it.

    ``kind`` is the host's own classification when it refused (``"no_backend"``,
    ``"transient"``, ...), or ``"host_missing"`` when the gateway has no
    sandboxed spawn at all.
    """

    def __init__(self, message: str, *, kind: str = "host_missing") -> None:
        super().__init__(message)
        self.kind = kind


class OutputLimitExceeded(RuntimeError):
    """The child wrote more than its output cap to a pipe and was stopped.

    ``stdout`` and ``stderr`` are what was kept, at most ``limit`` bytes of each.
    """

    def __init__(self, limit: int, stdout: bytes, stderr: bytes) -> None:
        super().__init__(f"the child wrote more than {limit} bytes to a pipe and was stopped")
        self.limit = limit
        self.stdout = stdout
        self.stderr = stderr


def _translate(exc: BaseException) -> SandboxUnavailableError:
    return SandboxUnavailableError(str(exc), kind=str(getattr(exc, "kind", "") or "no_backend"))


async def run_sandboxed_async(
    argv: list[str],
    *,
    mode: str,
    env: Mapping[str, str],
    cwd: Path | str,
    timeout: float,
    max_output_bytes: int,
    hide_data_home_secrets: bool = False,
) -> tuple[int, bytes, bytes]:
    """Run *argv* through the gateway's sandboxed spawn: ``(returncode, stdout, stderr)``.

    ``backend_sdk.run_sandboxed_async``: the spawn is prepared off the loop
    through the gateway's sandbox chokepoint at *mode* with *env* scrubbed,
    started under its resource limits in a process group of its own, and on a
    timeout or a cancel that group and the child's tree are killed and the child
    reaped. *hide_data_home_secrets* hides the gateway's own secret list from the
    child at the default and the live data home, leaving only the four governance
    ceilings readable (and never writable).

    Raises :class:`SandboxUnavailableError` when the gateway lacks the spawn or
    refuses to sandbox the child (nothing was started), :class:`OutputLimitExceeded`
    past *max_output_bytes* on a pipe, ``subprocess.TimeoutExpired`` past
    *timeout*, and ``OSError`` when the program cannot be started.
    """
    impl = _sdk("run_sandboxed_async")
    if not callable(impl):
        raise SandboxUnavailableError(NO_HOST_SANDBOX)
    refused = _sdk_error("SandboxUnavailableError")
    overflow = _sdk_error("OutputLimitExceeded")
    kwargs: dict[str, Any] = {}
    if hide_data_home_secrets:
        kwargs["hide_data_home_secrets"] = True
    try:
        result = await impl(
            list(argv),
            mode=mode,
            env=dict(env),
            cwd=str(cwd),
            timeout=timeout,
            max_output_bytes=max_output_bytes,
            **kwargs,
        )
    except refused as exc:
        raise _translate(exc) from exc
    except overflow as exc:
        raise OutputLimitExceeded(
            int(getattr(exc, "limit", max_output_bytes)),
            bytes(getattr(exc, "stdout", b"") or b""),
            bytes(getattr(exc, "stderr", b"") or b""),
        ) from exc
    return (
        int(result.returncode or 0),
        bytes(result.stdout or b""),
        bytes(result.stderr or b""),
    )


def minimal_env(**extra: str) -> dict[str, str]:
    """The gateway's credential-free base environment for a child, plus *extra*."""
    impl = _sdk("minimal_env")
    if not callable(impl):
        raise SandboxUnavailableError(NO_HOST_SANDBOX)
    return dict(impl(**extra))


def process_env(**extra: str) -> dict[str, str]:
    """This process's environment plus *extra*, for a spawn the chokepoint scrubs.

    The gateway's sandboxed spawn scrubs the environment it is handed (the
    credential variables are dropped), the same pass it applies to its own
    environment when it is handed none, so this only adds *extra* on top.
    """
    env = dict(os.environ)
    env.update(extra)
    return env


# ── path and read gates ─────────────────────────────────────────────────────


def is_sensitive_path(path: str) -> bool:
    """The gateway's sensitive-path gate. ``True`` (refuse) when it has none."""
    impl = _sdk("is_sensitive_path")
    if not callable(impl):
        return True
    return bool(impl(path))


class FileTooLargeError(Exception):
    """A read exceeded its byte cap (also raised for the host's own type)."""


def read_bytes_nofollow(
    path: str, within_root: str, *, max_bytes: int, within_root_is_canonical: bool = False
) -> bytes | None:
    """The gateway's descriptor-pinned, link-refusing file read.

    ``None`` for an absent or refused file, as the host answers. Raises
    ``OSError`` when the gateway has no such reader, so the caller treats the
    file as unreadable rather than reading it by name.
    """
    impl = _sdk("read_bytes_nofollow")
    if not callable(impl):
        raise OSError("papyrus: the gateway provides no pinned file reader")
    too_large = _sdk_error("FileTooLargeError")
    try:
        return impl(
            path,
            within_root=within_root,
            max_bytes=max_bytes,
            within_root_is_canonical=within_root_is_canonical,
        )
    except too_large as exc:
        raise FileTooLargeError(str(exc)) from exc


# ── git config hooks ────────────────────────────────────────────────────────


class ConfigHookScanError(RuntimeError):
    """The repository's config hooks could not be enumerated, so git must not run."""


async def git_hook_disable_args_async(
    cwd: Path, *, mode: str, env: Mapping[str, str] | None = None
) -> list[str]:
    """``-c`` arguments disabling every config-defined hook git can see in *cwd*.

    ``backend_sdk.git_hook_disable_args_async``: the listing git runs through the
    gateway's sandbox chokepoint at *mode* with *env* scrubbed, as the real call
    does. A gateway without the scanner refuses: git is not run with hooks it
    could not list. A refused sandbox raises :class:`SandboxUnavailableError`.
    """
    impl = _sdk("git_hook_disable_args_async")
    if not callable(impl):
        raise ConfigHookScanError(
            "This Kiro Crew cannot check the repository's git hooks, so git was not run. "
            "Update Kiro Crew."
        )
    scan_errors = _sdk_error("GitHookScanError")
    refused = _sdk_error("SandboxUnavailableError")
    try:
        return list(
            await impl(cwd, mode=mode, env=dict(env) if env is not None else None)
        )
    except refused as exc:
        raise _translate(exc) from exc
    except scan_errors as exc:
        raise ConfigHookScanError(str(exc)) from exc


# ── the managed compiler install ────────────────────────────────────────────


class DownloadRefused(OSError):
    """The verified download installed nothing; the message is the host's reason."""


def verified_download(url: str, dest: str, *, sha256: str, size: int) -> Path:
    """``ctx.verified_download``: one pinned https file into the app's data directory.

    *dest* is relative to the data directory and its folders must exist. Nothing
    is visible at *dest* until the sha256 and the exact size both match. BLOCKING
    for the whole transfer: never call it on the event loop. Raises
    :class:`DownloadRefused` when the context has no downloader or the host
    refused or failed the fetch; the message names a host and never the url's path.
    """
    impl = getattr(bound(), "verified_download", None)
    if not callable(impl):
        raise DownloadRefused("this Kiro Crew has no verified download")
    try:
        return Path(impl(url, dest, sha256=sha256, size=size))
    except (OSError, ValueError, TypeError) as exc:
        raise DownloadRefused(str(exc)) from exc


def fd_real_path(fd: int) -> str | None:
    """Where an open descriptor really is, or ``None`` (refuse) when unknown."""
    impl = _sdk("fd_real_path")
    if not callable(impl):
        return None
    try:
        real = impl(fd)
    except OSError:
        return None
    return real if isinstance(real, str) else None


def atomic_write_bytes(path: Path, content: bytes, *, mode: int) -> None:
    """``backend_sdk.atomic_write``: a unique temp file beside *path*, then one rename.

    *mode* is applied before the rename, so the file is never visible at *path*
    with other bits. Raises ``OSError`` when the gateway has no such writer.
    """
    impl = _sdk("atomic_write")
    if not callable(impl):
        raise OSError("papyrus: the gateway provides no atomic install")
    impl(path, content, mode=mode)
