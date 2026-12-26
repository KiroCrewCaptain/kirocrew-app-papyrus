"""Papyrus — backend routes, as an external app's ``backend.hooks.routes``.

``register_routes(ctx)`` returns structural route records (``_host.Route``),
which the gateway's ``RouteRegistry`` serves under ``/api/apps/papyrus/<path>``
while the app is enabled and deregisters on disable. There is NO separate server
process and no port of its own: the upstream app ran a stdlib
``ThreadingHTTPServer``, which cannot participate in the gateway's auth, CSP, or
audit, and whose blocking ``subprocess.run`` calls would have to be re-plumbed
anyway.

Routes (browser-facing, same-origin authed; paths relative to the app's base):

  GET    /health                    -> {"status","compiler","git","managed"}
  POST   /compiler/provision        -> 202, then poll /health
  GET    /settings                  -> {"agent","custom_agent","custom_agent_installed","effective_agent","installed_agents","agent_choice"}
  PUT    /settings                  {"agent","custom_agent"?}
  GET    /projects                  -> {"projects": [...]}
  POST   /projects                  {"name", "template"?}
  POST   /projects/clone            {"url", "name"?}
  GET    /project?name=<n>          -> {"name","title","main_file","files","has_pdf"}
  DELETE /project?name=<n>          -> {"ok": true}
  GET    /files?name=<n>            -> {"files": [...]}
  GET    /file?name=<n>&path=<p>    -> {"path", "content"}
  PUT    /file                      {"name","path","content"}
  POST   /file                      {"name","path","content"?}  (create)
  DELETE /file?name=<n>&path=<p>    -> {"ok": true}
  PUT    /main                      {"name","path"}
  PUT    /title                     {"name","title","generation"} -> {"ok","title"}
  POST   /compile                   {"name"} -> CompileResult
  GET    /pdf?name=<n>              -> application/pdf
  GET    /git?name=<n>              -> GitStatus
  POST   /git/commit                {"name","message"?}
  POST   /git/push                  {"name"}
  POST   /git/pull                  {"name"}

Authorization is deny-by-default at four layers, in this order:

1. The app is opt-in (``defaultEnabled: false``), and the gateway's route
   registry serves these routes only while it is enabled, so a disabled app
   answers 404 with no check here.
2. Owner-only, INCLUDING reads, enforced in :func:`_owner_only` through the
   host's own gate (``ctx.require_owner``), which answers anyone but the
   dashboard owner with 403 ``owner_only``. The papers are the owner's private
   drafts, and the git routes run with the owner's own git credentials, so that
   covers a non-owner dashboard subject and every app token, papyrus's own
   included: the page fetches with the owner's session cookie, and the co-author
   agent edits files with its own file tools, so no app-token caller exists. A
   gateway without the gate refuses every caller. Deleting a paper
   (:data:`_HOST_ONLY`) is the machine owner's alone.
3. ``_project`` — the project name must be a single validated slug that resolves
   inside the app's own data dir (``store.safe_project_dir``), and the directory
   must exist. A name that fails either is a 400/404, never a filesystem touch.
4. ``store.safe_child`` — every relative path (read, write, create, delete, main
   selection) is re-validated against the resolved project root, which is what
   rejects traversal and symlink escapes.

Every blocking call — filesystem walks, file reads/writes, and the compiler and
git subprocesses — runs off the event loop. See the module docstrings in
``latex.py`` and ``gitops.py``.

**Path validation is itself blocking, and is offloaded too.** ``_project`` /
``_project_for_create`` / ``_safe_relative`` are the containment gate above, and
each one calls ``Path.resolve()`` plus a ``stat``-family probe — real syscalls,
which on a stalled network filesystem (a ``KIROCREW_HOME`` on NFS/SMB) block for
as long as the mount takes to answer. The gateway runs every session, cron job and
the liveness heartbeat on ONE asyncio loop, so a validation call left inline would
freeze all of them until the watchdog killed the process. Each handler therefore
groups its validation together with the filesystem work it authorizes into ONE
sync closure behind a single ``asyncio.to_thread`` hop.

Grouping is what keeps the ordering honest: validation still runs FIRST, and no
``await`` sits between the check and the use it authorizes, so the check/use
window is *narrower* than it was when the gate ran on the loop. The three
handlers that cannot group — ``clone``, ``compile`` and the four ``git`` routes,
whose next step is an ``await`` on a subprocess that needs the validated path —
take one hop for validation alone. ``web.HTTPException`` raised inside a worker
thread propagates through the ``await`` unchanged (and subclasses none of
``ValueError``/``OSError``/``FileExistsError``, so the handlers' ``except``
ladders cannot swallow it), which is what lets the gate keep answering 400/404/409
from off the loop. Pinned by ``tests/test_routes.py``
``::TestNoBlockingCallsOnTheLoop``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from functools import wraps
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiohttp import web

from . import _host, doc_title, gitops, latex, settings, store, tectonic
from .slugs import refused_slug_char

logger = logging.getLogger("kirocrew.app.papyrus")

#: Where the gateway's route registry serves this app's routes. The records
#: below carry paths relative to it.
API_BASE = "/api/apps/papyrus"

#: Starter document for a new project. Deliberately minimal and package-standard
#: (amsmath/graphicx/hyperref/natbib/booktabs are what a paper actually uses).
DEFAULT_TEMPLATE = r"""\documentclass[11pt]{article}
\usepackage[utf8]{inputenc}
\usepackage{amsmath,amssymb}
\usepackage{graphicx}
\usepackage{hyperref}
\usepackage{natbib}
\usepackage{booktabs}

\title{Untitled Paper}
\author{Author Name}
\date{\today}

\begin{document}
\maketitle

\begin{abstract}
Your abstract here.
\end{abstract}

\section{Introduction}

Start writing here.

\bibliographystyle{plainnat}
\bibliography{references}

\end{document}
"""

#: Cap on an accepted JSON request body. The editor's saves are the large ones;
#: a thesis chapter is comfortably inside this, and the cap stops a client from
#: making the gateway buffer an arbitrary amount.
MAX_BODY_BYTES = 16 * 1024 * 1024

_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
_CtxHandler = Callable[[web.Request, Any], Awaitable[web.StreamResponse]]

#: Shown in place of subprocess output when it cannot be redacted.
WITHHELD = "[output withheld: redaction unavailable]"


#: The operations only the machine's owner may ask for: what they destroy, nothing restores.
_HOST_ONLY = frozenset({"delete_project"})


def _owner_only(handler: _Handler) -> _CtxHandler:
    """Deny every request to anyone but the dashboard owner, reads included.

    The operation the host audits a denial under is the handler's verb
    (``papyrus.compile``, ``papyrus.read_file``): the bare name goes to
    ``ctx.require_owner``, which prefixes the app name itself.
    """

    operation = handler.__name__.removeprefix("_handle_")

    @wraps(handler)
    async def _wrapped(request: web.Request, ctx: Any) -> web.StreamResponse:
        if _host.bound() is not ctx:
            _host.bind(ctx)
        owner_denied = await _host.require_owner(
            ctx, request, operation, host_only=operation in _HOST_ONLY
        )
        if owner_denied is not None:
            return owner_denied
        return await handler(request)

    return _wrapped


def _clean(text: str) -> str:
    """Redact credentials + exfiltration URLs from tool output bound for the UI.

    Applies to the two surfaces that echo raw subprocess output: the LaTeX
    compile log and ``git``'s stderr. Both carry content this app does not
    author — a ``.tex`` is written by the agent or arrives wholesale from
    ``POST /projects/clone`` and can emit anything through ``\\message{}`` or an
    error path, and a failed push makes ``git`` echo the remote URL, which is
    where a personal access token embedded in a remote lives.

    The pass is the gateway's ACTIVE redaction policy (``ctx.scrub.outbound``),
    which is never weaker than its baseline credential and exfiltration passes.

    Fails CLOSED: with no scrubber, or one that raised, the text is dropped
    rather than forwarded unscanned.

    Deliberately NOT applied to a file's ``content`` (``GET /file``): that value
    populates the editor and is written straight back by a save, so redacting it
    would overwrite the user's own source with ``[REDACTED]`` markers. This is the
    same carve-out the gateway makes for its own steering-file handler.
    """
    if not text:
        return text
    cleaned = _host.redact(text)
    return WITHHELD if cleaned is None else cleaned


async def _json_body(request: web.Request) -> dict[str, Any]:
    """Read a JSON object body, or raise a 400 ``HTTPException``.

    Same Q1/Q2 posture as ``dashboard/handlers/_shared.read_bounded_json`` (a
    non-object is refused, and the catch spans the client-input failure set of
    ``LookupError``/``RecursionError``/``ValueError`` so an unknown ``charset=``
    codec is a 400, not a 500). Two deliberate divergences: the refusal is raised
    as an ``HTTPException`` rather than returned as a ``(body, response)`` tuple,
    matching this module's raise-based error envelope; and the ``MAX_BODY_BYTES``
    Content-Length cap is enforced up front. The catch is narrowed from the
    previous ``except Exception`` so a mid-read transport error propagates instead
    of being reported as a client mistake.
    """
    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        raise web.HTTPRequestEntityTooLarge(
            max_size=MAX_BODY_BYTES, actual_size=request.content_length
        )
    try:
        body = await request.json()
    except (LookupError, RecursionError, ValueError) as exc:
        raise web.HTTPBadRequest(reason="request body must be JSON") from exc
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(reason="request body must be a JSON object")
    return body


def _str_field(source: dict[str, Any], key: str) -> str:
    """A trimmed string field, or ``""`` for anything that is not a string.

    ``(source.get(k) or "").strip()`` raises ``AttributeError`` on a truthy
    non-string (``{"name": 1}``), which surfaces as a 500 for a plainly malformed
    request. Callers treat ``""`` as missing and answer 400.
    """
    value = source.get(key)
    return value.strip() if isinstance(value, str) else ""


def _invalid_name(typed: str) -> web.HTTPBadRequest:
    """A 400 whose JSON body names the rule and the refused character.

    ``code`` is what the dashboard switches on to explain the rule in the user's
    own language, and ``char`` lets that copy say which character it was (a name
    typed in another script is refused at its first letter). *typed* is the name
    as the caller sent it, before :func:`store.normalize_project_name`, so the
    character named is one the user typed -- not a lowercased stand-in that can
    look like an allowed Latin letter. The English ``error`` is for logs and
    clients without a catalog. Raised, not returned, because the name gate runs
    inside a worker-thread closure -- see the module docstring.
    """
    char = refused_slug_char(typed)
    error = (
        "invalid project name: use lowercase a-z, 0-9, '.', '_' or '-', "
        "starting with a letter or digit, at most 64 characters"
    )
    if char:
        error += f"; {char!r} is not allowed"
    payload = {"error": error, "code": "invalid_project_name", "char": char}
    return web.HTTPBadRequest(text=json.dumps(payload), content_type="application/json")


def _project(name: str) -> Path:
    """Resolve *name* to an existing project directory, or raise an HTTP error.

    This is the app's authorization gate for a project: the name must be one
    validated slug segment resolving inside the app's own data dir, and the
    directory must already exist. Both failures are explicit HTTP responses, so
    no unvalidated string reaches the filesystem.

    BLOCKING — ``safe_project_dir`` calls ``Path.resolve()`` and ``is_dir()``
    ``stat``s. Call it from inside a worker-thread closure, never on the loop.
    """
    if not name:
        raise web.HTTPBadRequest(reason="missing 'name'")
    try:
        project = store.safe_project_dir(name)
    except store.InvalidProjectName as exc:
        raise _invalid_name(name) from exc
    except store.PathRejected as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    if not project.is_dir():
        raise web.HTTPNotFound(reason="project not found")
    return project


def _project_for_create(name: str, typed: str) -> Path:
    """Resolve a project directory that must NOT yet exist.

    *name* is the normalized name that is validated and created; *typed* is what
    the user sent, used only to name the refused character.

    BLOCKING — ``Path.resolve()`` plus an ``exists()`` ``stat``. Worker thread only.
    """
    if not name:
        raise web.HTTPBadRequest(reason="missing 'name'")
    try:
        project = store.safe_project_dir(name)
    except store.InvalidProjectName as exc:
        raise _invalid_name(typed) from exc
    except store.PathRejected as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    # Before `exists()`: on Windows `nul` exists in every folder, so the probe says 409.
    if store.is_unportable_project_name(name):
        payload = {
            "error": (
                "invalid project name: Windows cannot keep a folder name that ends in '.' "
                "or whose part before the first '.' is a device name such as 'con' or 'nul'"
            ),
            "code": "unportable_project_name",
        }
        raise web.HTTPBadRequest(text=json.dumps(payload), content_type="application/json")
    if project.exists():
        raise web.HTTPConflict(reason="project already exists")
    return project


def _safe_relative(project: Path, relative: str) -> str:
    """Validate a caller-supplied relative path, returning it unchanged.

    The resolved path is discarded on purpose: the store functions re-resolve it
    themselves, so there is exactly one place that decides what a path means. This
    call is here to turn a rejection into a 400 before any store call runs.

    BLOCKING — ``safe_child`` calls ``Path.resolve()``. Worker thread only.
    """
    if not relative:
        raise web.HTTPBadRequest(reason="missing 'path'")
    try:
        store.safe_child(project, relative)
    except store.PathRejected as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    return relative


# ── health ──────────────────────────────────────────────────────────────────


async def _handle_health(request: web.Request) -> web.StreamResponse:
    """Report whether a compiler and git are available on this host.

    The UI uses this to explain "press Cmd+S does nothing" before the user has a
    compiler installed, rather than surfacing it as a failed compile. It also
    carries the ``managed`` block — whether this platform has a pinned Tectonic
    build, whether one is installed, and the provisioning job's live state — so
    the same poll drives both the warning banner and the install progress.
    """
    compiler = await latex.find_compiler()
    has_git = await asyncio.to_thread(gitops.git_available)
    managed = await asyncio.to_thread(tectonic.managed_status)
    return web.json_response(
        {
            "status": "ok",
            "compiler": Path(compiler).name if compiler else "",
            "git": has_git,
            "managed": managed,
        }
    )


# ── app settings ────────────────────────────────────────────────────────────


def _agents_unavailable() -> web.Response:
    return web.json_response(
        {"error": "the list of agents cannot be read right now", "code": "agents_unavailable"},
        status=503,
    )


async def _handle_get_settings(request: web.Request) -> web.StreamResponse:
    """GET /settings — which agent opens beside a paper.

    ``effective_agent`` is the one it will really open, ``""`` for the built-in
    agent, which it also is when the chosen agent is not installed.
    ``installed_agents`` is the list the person can choose from: names only.
    ``agent_choice`` is false on a Kiro Crew that cannot open a chosen agent.
    """
    names = await _host.agent_names(request)
    if names is None:
        return _agents_unavailable()
    return web.json_response(
        await asyncio.to_thread(
            settings.settings_payload,
            settings.selectable(names),
            agent_choice=_host.agent_choice_available(),
        )
    )


async def _handle_put_settings(request: web.Request) -> web.StreamResponse:
    """PUT /settings ``{"agent", "custom_agent"?}`` — save; answers like GET.

    ``custom_agent`` is optional: left out, the saved name is kept, so switching
    back to the built-in agent does not forget it. ``custom`` needs a name, and
    any name saved must be one of the installed agents (``installed_agents``):
    the card offers only those, and the route refuses any other.
    """
    body = await _json_body(request)
    mode = body.get(settings.AGENT_KEY)
    if not isinstance(mode, str) or mode not in settings.AGENT_MODES:
        return web.json_response(
            {
                "error": "agent must be one of: " + ", ".join(settings.AGENT_MODES),
                "code": "invalid_agent",
            },
            status=400,
        )
    name: str | None = None
    if settings.CUSTOM_AGENT_KEY in body:
        raw = body.get(settings.CUSTOM_AGENT_KEY)
        name = raw.strip() if isinstance(raw, str) else None
        if name is None or (name and not settings.valid_agent_name(name)):
            return web.json_response(
                {
                    "error": "custom_agent must be an agent name: letters, digits, '.', '_' "
                    "and '-', at most 64 characters",
                    "code": "invalid_custom_agent",
                },
                status=400,
            )

    names = await _host.agent_names(request)
    if names is None:
        return _agents_unavailable()
    agents = settings.selectable(names)

    def _save() -> dict[str, Any] | None:
        # The name that would be saved: the one sent, or for `custom` the saved one.
        # Switching to the built-in agent stays possible after that agent is gone.
        target = name
        if target is None and mode == settings.CUSTOM:
            target = settings.read_settings()[settings.CUSTOM_AGENT_KEY]
        if target and target not in agents:
            return None
        settings.write_settings(mode, name)
        return settings.settings_payload(agents, agent_choice=_host.agent_choice_available())

    try:
        payload = await asyncio.to_thread(_save)
    except ValueError:
        # `custom` with no name given and none saved.
        return web.json_response(
            {"error": "name the agent to use", "code": "custom_agent_required"}, status=400
        )
    except OSError:
        logger.warning("papyrus: could not save settings", exc_info=True)
        return web.json_response(
            {"error": "the Papyrus settings file cannot be written", "code": "settings_unwritable"},
            status=500,
        )
    if payload is None:
        return web.json_response(
            {
                "error": "that agent is not installed on this computer",
                "code": "agent_not_installed",
            },
            status=400,
        )
    return web.json_response(payload)


# ── managed compiler provisioning ───────────────────────────────────────────


async def _handle_provision_compiler(request: web.Request) -> web.StreamResponse:
    """POST /compiler/provision — install the app's managed Tectonic compiler.

    Answers **202 immediately** and the UI polls ``GET /health``: the transfer is
    ~10-22MB, far longer than a request should hold open. The work runs on a
    daemon thread inside :func:`tectonic.provision_in_background`, so no
    filesystem or network call touches the event loop.

    **This is not the system-package install that ``pptx-maker`` deliberately
    refuses.** That decision — "installing a system package is a host-level action
    a web request must not take", pinned there by the absence of
    ``POST /deps/install`` — stands. This endpoint invokes no package manager and
    no privilege: it downloads ONE sha256-pinned, self-contained binary into this
    app's OWN data dir (``…/apps/papyrus/data/vendor/tectonic/``), never a system
    prefix, never ``PATH``, and it is undone by deleting that directory. See the
    module docstring of :mod:`.tectonic` and the spec's "Managed compiler"
    section.

    Explicitly user-triggered rather than automatic on enable, and never at
    startup: a 22MB fetch must be a decision, not a side effect of opening a page.
    Idempotent — an already-installed compiler answers 200 instead of downloading
    again.
    """
    if await asyncio.to_thread(tectonic.binary_installed):
        return web.json_response({"ok": True, "state": tectonic.STATE_DONE})
    if not await asyncio.to_thread(tectonic.platform_supported):
        # A 32-bit Linux box, a BSD, or Windows-on-ARM: there is no pinned build,
        # so say so plainly and leave the manual install path intact.
        return web.json_response(
            {
                "error": "no pinned Tectonic build for this platform",
                "code": "compiler_unsupported_platform",
            },
            status=422,
        )
    started = await asyncio.to_thread(tectonic.provision_in_background)
    if not started:
        # A job is already in flight; the UI is polling /health for it either way.
        return web.json_response({"ok": True, "state": tectonic.STATE_DOWNLOADING}, status=202)
    logger.info("papyrus: started managed Tectonic provisioning (%s)", tectonic.TECTONIC_RELEASE_TAG)
    return web.json_response({"ok": True, "state": tectonic.STATE_DOWNLOADING}, status=202)


# ── projects ────────────────────────────────────────────────────────────────


def _display_title(title: str, name: str) -> str:
    """Redact a paper title bound for the list, falling back to the identifier.

    A title is not authored by this app alone: it is stored in ``.papyrus.json``,
    which arrives wholesale with ``POST /projects/clone``. That makes it the same class of text as the compile
    log — untrusted content rendered in the dashboard — so it takes the same
    redaction pass, which is also what keeps a token pasted into a title out of
    the paper list.

    Falls back to the directory name when redaction is unavailable or eats the
    whole value: ``_clean``'s withheld-output marker is the right answer for a log
    pane and the wrong one for a name, and the identifier is always displayable.

    The length cap comes AFTER redaction, on purpose: cut first, and a credential
    straddling :data:`store.MAX_TITLE_CHARS` loses its tail, the redactor does
    not recognize what is left, and that prefix reaches the dashboard.
    """
    redacted = _host.redact(title) if title else ""
    cleaned = (redacted or "").strip()
    if not cleaned:
        return name
    return cleaned[: store.MAX_TITLE_CHARS].strip()


async def _handle_list_projects(request: web.Request) -> web.StreamResponse:
    def _rows() -> list[dict[str, Any]]:
        """BLOCKING — list and redact in one hop: redaction is CPU work per row."""
        rows = []
        for project in store.list_projects():
            row = project.to_dict()
            row["title"] = _display_title(str(row["title"]), project.name)
            rows.append(row)
        return rows

    return web.json_response({"projects": await asyncio.to_thread(_rows)})


async def _handle_create_project(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    typed = _str_field(body, "name")
    name = store.normalize_project_name(typed)
    template = body.get("template")
    content = template if isinstance(template, str) and template.strip() else DEFAULT_TEMPLATE

    def _create() -> None:
        """BLOCKING — validate, then create, in ONE hop.

        The 409-on-existing check and the ``mkdir`` that depends on it stay in the
        same closure with no ``await`` between them, so offloading the gate does not
        widen the window in which a concurrent create could win the name.
        """
        # Size FIRST, before anything is created. `write_file` raises for an oversized
        # body, but by then `mkdir` has already taken the name — so a 9 MiB template
        # answered 500 and left an empty project directory behind, making every later
        # create of that name answer 409. The user could neither use the name nor see
        # why. Validating up front means the failure leaves no trace.
        if len(content.encode("utf-8")) > store.MAX_FILE_BYTES:
            raise web.HTTPRequestEntityTooLarge(
                max_size=store.MAX_FILE_BYTES,
                actual_size=len(content.encode("utf-8")),
            )
        project = _project_for_create(name, typed)
        try:
            # `exist_ok=False` (the default) on purpose: the FileExistsError is the
            # authoritative answer to "did someone else take this name", and it is the
            # only one free of a check/use window. `_project_for_create`'s `exists()`
            # probe above narrows the window but cannot close it — two worker threads
            # can both pass it — so the loser's FileExistsError is caught here rather
            # than 500ing the request on what is really a 409.
            #
            # Same conflict, same status, as the probe reports; the user sees "project
            # already exists" either way rather than a server error for a name clash
            # they can fix by picking another.
            project.mkdir(parents=True)
        except FileExistsError as exc:
            raise web.HTTPConflict(reason="project already exists") from exc
        store.write_file(project, store.DEFAULT_MAIN_FILE, content)
        store.write_file(project, "references.bib", "")

    await asyncio.to_thread(_create)
    logger.info("papyrus: created project %s", name)
    return web.json_response({"name": name, "main_file": store.DEFAULT_MAIN_FILE}, status=201)


def _name_from_document(project: Path, main_file: str, generation: str) -> None:
    """BLOCKING — save a fresh clone's document title as its display name, once.

    A cloned paper is named once, when it is created, like a paper created here.
    The caller skips a request that named the folder; a display name the
    repository ships is kept. *generation* is the one :func:`gitops.clone`
    returned: a paper deleted and created again under this name since then has
    another, and keeps its own name. Best effort: a missing or refused title, a
    refused path, or an unwritable ``.papyrus.json`` leaves the folder name and
    never fails the clone.
    """
    try:
        title = doc_title.document_title(store.read_text_file(project, main_file))
    except (store.PathRejected, OSError, ValueError):
        return
    if not title:
        return
    with store.config_lock(project):
        # Checked under the lock a delete takes: the name is saved only while the
        # folder still holds the paper this request cloned, so a title read from a
        # paper that replaced it is never saved either.
        if not generation or store.project_generation(project) != generation:
            return
        if store.read_project_config(project).get(store.PROJECT_TITLE_KEY):
            return
        try:
            store.set_project_title_locked(project, title)
        except (store.TitleRejected, store.ConfigWriteRefused, OSError):
            return


async def _handle_clone_project(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    url = _str_field(body, "url")
    if not url:
        raise web.HTTPBadRequest(reason="missing 'url'")
    requested = _str_field(body, "name") or gitops.derive_project_name(url)
    name = store.normalize_project_name(requested)
    # Validation alone in this hop: the very next step is an `await` on a git
    # subprocess that needs the resolved path, so there is nothing to group it
    # with. The check/use window is unchanged — it was already an `await` wide,
    # and `git clone` refuses a non-empty destination at the syscall regardless.
    project = await asyncio.to_thread(_project_for_create, name, requested)

    try:
        generation = await gitops.clone(url, project)
    except gitops.GitSandboxUnavailable as exc:
        # Narrower subclass first — see `_handle_git_commit`.
        return web.json_response(
            {"error": _clean(str(exc)), "code": "git_sandbox_unavailable"},
            status=422,
        )
    except gitops.GitError as exc:
        return web.json_response(
            {"error": _clean(str(exc)), "output": _clean(exc.output), "code": "git_failed"},
            status=422,
        )

    main_file = await asyncio.to_thread(store.resolve_main_file, project)
    if main_file is None:
        # A repo with no .tex is not a paper. Remove the clone so the name is
        # free again and the user is not left with an unopenable project.
        # `delete_project` (an `rmtree_force` under the config lock) because this
        # tree is a git checkout by construction — see `_handle_delete_project`
        # for why `ignore_errors` is not enough on Windows — and because a title
        # write racing the cleanup would otherwise recreate the rejected paper.
        await asyncio.to_thread(store.delete_project, project)
        return web.json_response({"error": "no .tex file found in repository", "code": "no_tex_in_repository"}, status=422)
    if not _str_field(body, "name"):
        await asyncio.to_thread(_name_from_document, project, main_file, generation)
    logger.info("papyrus: cloned project %s", name)
    return web.json_response({"name": name, "main_file": main_file}, status=201)


async def _handle_get_project(request: web.Request) -> web.StreamResponse:
    name = request.query.get("name", "").strip()

    def _read() -> tuple[Path, str | None, str, list[str], bool]:
        """BLOCKING — authorize the name, then walk the project, in ONE hop."""
        project = _project(name)
        main_file = store.resolve_main_file(project)
        if main_file is None:
            return project, None, "", [], False
        return (
            project,
            main_file,
            # The SAME resolution the list uses, so the workspace header and the
            # row that opened it cannot disagree about what the paper is called.
            # Resolved here rather than derived on the client: the client holds
            # only `name`, and a paper opened by URL never went through the list.
            # Redacted in this hop, off the event loop, like the compile log.
            _display_title(store.project_title(project), project.name),
            store.list_files(project),
            bool((pdf := store.pdf_path(project, main_file)) and pdf.is_file()),
        )

    project, main_file, title, files, has_pdf = await asyncio.to_thread(_read)
    if main_file is None:
        raise web.HTTPNotFound(reason="no .tex file found in project")
    return web.json_response(
        {
            "name": project.name,
            # Through the SAME redaction the list row takes (applied in `_read`):
            # the title is untrusted (a cloned `.tex` or `.papyrus.json` supplies
            # it) and it lands in the dashboard header.
            "title": title,
            "main_file": main_file,
            "files": files,
            "has_pdf": has_pdf,
        }
    )


async def _handle_delete_project(request: web.Request) -> web.StreamResponse:
    name = request.query.get("name", "").strip()

    def _delete() -> tuple[Path, bool]:
        """BLOCKING — authorize the name, then remove the tree, in ONE hop."""
        project = _project(name)
        # `rmtree_force`, not `rmtree(..., ignore_errors=True)`: a cloned paper
        # carries a git checkout, and git writes loose objects read-only. On
        # Windows the read-only ATTRIBUTE blocks the unlink itself (POSIX consults
        # the parent directory instead), so `ignore_errors` silently left
        # `.git/objects` on disk and this handler still answered `ok: true` — the
        # name stayed taken and the next create answered 409 with no explanation.
        return project, store.delete_project(project)

    project, removed = await asyncio.to_thread(_delete)
    if not removed:
        logger.warning("papyrus: could not fully delete project %s", project.name)
        return web.json_response(
            {
                "error": "the paper could not be fully deleted",
                "code": "project_delete_incomplete",
            },
            status=500,
        )
    logger.info("papyrus: deleted project %s", project.name)
    return web.json_response({"ok": True})


# ── files ───────────────────────────────────────────────────────────────────


async def _handle_list_files(request: web.Request) -> web.StreamResponse:
    name = request.query.get("name", "").strip()

    def _list() -> list[str]:
        """BLOCKING — authorize the name, then walk the tree, in ONE hop."""
        return store.list_files(_project(name))

    files = await asyncio.to_thread(_list)
    return web.json_response({"files": files})


async def _handle_read_file(request: web.Request) -> web.StreamResponse:
    name = request.query.get("name", "").strip()
    relative = request.query.get("path", "").strip()

    def _read() -> str:
        """BLOCKING — authorize name + path, then read, in ONE hop."""
        project = _project(name)
        return store.read_text_file(project, _safe_relative(project, relative))

    try:
        content = await asyncio.to_thread(_read)
    except store.PathRejected as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    except FileNotFoundError as exc:
        raise web.HTTPNotFound(reason="file not found") from exc
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    return web.json_response({"path": relative, "content": content})


async def _handle_save_file(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    name = _str_field(body, "name")
    relative = _str_field(body, "path")
    content = body.get("content")
    if not isinstance(content, str):
        raise web.HTTPBadRequest(reason="'content' must be a string")

    def _write() -> None:
        """BLOCKING — authorize name + path, then write, in ONE hop."""
        project = _project(name)
        store.write_file(project, _safe_relative(project, relative), content)

    try:
        await asyncio.to_thread(_write)
    except store.PathRejected as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    return web.json_response({"ok": True, "path": relative})


async def _handle_create_file(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    name = _str_field(body, "name")
    relative = _str_field(body, "path")
    raw = body.get("content")
    content = raw if isinstance(raw, str) else ""

    def _create() -> None:
        """BLOCKING — authorize name + path, then create, in ONE hop."""
        project = _project(name)
        store.create_file(project, _safe_relative(project, relative), content)

    try:
        await asyncio.to_thread(_create)
    except store.PathRejected as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    except FileExistsError as exc:
        raise web.HTTPConflict(reason="file already exists") from exc
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    return web.json_response({"ok": True, "path": relative}, status=201)


async def _handle_delete_file(request: web.Request) -> web.StreamResponse:
    name = request.query.get("name", "").strip()
    relative = request.query.get("path", "").strip()

    def _delete() -> None:
        """BLOCKING — authorize name + path, then delete, in ONE hop."""
        project = _project(name)
        store.delete_file(project, _safe_relative(project, relative))

    try:
        await asyncio.to_thread(_delete)
    except store.PathRejected as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    except FileNotFoundError as exc:
        raise web.HTTPNotFound(reason="file not found") from exc
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    return web.json_response({"ok": True})


async def _handle_set_main(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    name = _str_field(body, "name")
    relative = _str_field(body, "path")

    def _apply() -> None:
        """BLOCKING — authorize name + path, then set the main file, in ONE hop."""
        project = _project(name)
        _safe_relative(project, relative)
        if not store.safe_child(project, relative).is_file():
            raise FileNotFoundError(relative)
        if not store.set_main_file(project, relative):
            raise store.ConfigWriteRefused(project.name)

    try:
        await asyncio.to_thread(_apply)
    except store.PathRejected as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    except FileNotFoundError as exc:
        raise web.HTTPNotFound(reason="file not found") from exc
    except store.ConfigWriteRefused:
        return web.json_response(
            {
                "error": "this paper's settings file cannot be written, so the main "
                "document was not changed",
                "code": "project_config_refused",
            },
            status=409,
        )
    return web.json_response({"ok": True, "main_file": relative})


async def _handle_set_title(request: web.Request) -> web.StreamResponse:
    """Rename what the list DISPLAYS for a paper; the directory keeps its name.

    An empty ``title`` clears the override and the response carries whatever the
    list will show next — the directory name — so the client renders the answer
    instead of guessing.
    """
    body = await _json_body(request)
    name = _str_field(body, "name")
    # An explicit "" is how a rename is cleared, so it cannot double as "missing":
    # a body without a string title is refused, never read as a request to clear.
    if not isinstance(body.get("title"), str):
        raise web.HTTPBadRequest(reason="title must be a string")
    title = _str_field(body, "title")
    # Which paper the client's row is. Required: without it a row loaded before
    # a delete and a same-name create would rename the paper that replaced it.
    generation = body.get("generation")
    if not isinstance(generation, str) or not generation:
        raise web.HTTPBadRequest(reason="generation must be a non-empty string")

    def _apply() -> str:
        """BLOCKING — authorize the name, then write the config, in ONE hop.

        The config lock is taken BEFORE the existence check and held through the
        write. The generation check refuses a paper that was deleted and created
        again under the same name, whether that happened before this request
        arrived or while it waited for the lock: a delete forgets the token, so
        the paper that replaced it answers with a new one.
        """
        try:
            path = store.safe_project_dir(name)
        except store.PathRejected as exc:
            raise web.HTTPBadRequest(reason=str(exc)) from exc
        with store.config_lock(path):
            project = _project(name)
            if store.project_generation(project) != generation:
                raise store.ProjectReplaced(project.name)
            store.set_project_title_locked(project, title)
        # Redacted here, off the event loop.
        resolved = store.project_title(project)
        return _display_title(resolved, project.name)

    try:
        resolved = await asyncio.to_thread(_apply)
    except store.TitleRejected:
        return web.json_response(
            {
                "error": "this name has no displayable text; leave the field empty to clear it",
                "code": "title_rejected",
            },
            status=400,
        )
    except store.ConfigWriteRefused:
        return web.json_response(
            {
                "error": "this paper's settings file cannot be written, so the name was not saved",
                "code": "project_config_refused",
            },
            status=409,
        )
    except store.ProjectReplaced:
        return web.json_response(
            {
                "error": "this paper changed since the list was loaded; the list has been "
                "reloaded, press Enter to save the name again",
                "code": "project_replaced",
            },
            status=409,
        )
    return web.json_response({"ok": True, "title": resolved})


# ── compile + pdf ───────────────────────────────────────────────────────────


async def _handle_compile(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    name = _str_field(body, "name")

    def _resolve() -> tuple[Path, str | None]:
        """BLOCKING — authorize the name, then resolve the main doc, in ONE hop."""
        project = _project(name)
        return project, store.resolve_main_file(project)

    project, main_file = await asyncio.to_thread(_resolve)
    if main_file is None:
        raise web.HTTPNotFound(reason="no .tex file found in project")
    result = await latex.compile_project(project, main_file)
    if result.sandbox_error:
        # The compiler never ran: this host could not build an OS-level sandbox and
        # `strict` mode is not optional for a spawn that reads an untrusted `.tex`.
        # Distinct from `compile_failed` because the remedy is an operator config
        # change, not a document edit — a Windows host has no sandbox backend at
        # all, so without this the app's every compile read as "internal error".
        # The sandbox layer's own message carries the remedy (which opt-in to set,
        # or that an EPERM is a nesting artifact), so it is passed through
        # redacted rather than restated here.
        # The remedy rides `log`, NOT only `error`. The client's contract is "if the
        # body has `ok`, it IS a CompileResult" (`api.ts:172`), and it renders
        # `log` — so a body carrying `ok` plus a sibling `error` short-circuits that
        # branch and the remedy is discarded, leaving the diagnostics pane empty on
        # the one failure the user cannot diagnose themselves. `error` is kept
        # alongside for non-UI callers, and `code` is what the frontend keys on.
        return web.json_response(
            {
                "ok": False,
                "log": _clean(result.sandbox_error),
                "errors": [],
                "duration_ms": 0,
                "error": _clean(result.sandbox_error),
                "code": "compiler_sandbox_unavailable",
            },
            status=422,
        )
    payload = result.to_dict()

    def _redact_payload() -> None:
        """BLOCKING (regex over up to 20KB + 2 passes per diagnostic) — off the loop.

        The log is the compiler's raw stdout+stderr tail and each diagnostic message
        is a line lifted out of it, so both are redacted before they reach the UI.

        Offloaded because the COST IS DOCUMENT-CONTROLLED. A realistic log measures
        ~1ms, but `redact_credentials` is superlinear on a long unbroken token and a
        `.tex` can emit one on purpose (`\\message{AAAA…}`): 20KB of unbroken
        base64-ish text measured **~39ms**, which is 39ms of frozen gateway — every
        chat session, cron tick and the liveness heartbeat — on a request the
        document author triggers.
        """
        payload["log"] = _clean(str(payload.get("log") or ""))
        for diag in payload.get("errors") or []:
            diag["message"] = _clean(str(diag.get("message") or ""))
            # `file` too. It is parsed out of the SAME compiler line as `message` — a
            # `\input{...}` names any path the document chose, and TeX echoes it back
            # — so redacting one field and not its sibling left the identical leak one
            # key over. `None` is preserved rather than becoming `""`: the frontend
            # renders the file only when it is present.
            if diag.get("file"):
                diag["file"] = _clean(str(diag["file"]))

    await asyncio.to_thread(_redact_payload)
    if result.ok:
        return web.json_response(payload, status=200)
    # The failure body is spelled out as a dict LITERAL against a LITERAL status.
    # A computed status reads to the error-code scanner as `dynamic_status`, and a
    # bare variable or a `**spread` reads as `opaque_body` — in both cases it cannot
    # see the `code`, so only this form proves the contract holds.
    return web.json_response(
        {
            "ok": False,
            "log": payload["log"],
            "errors": payload.get("errors") or [],
            "duration_ms": payload.get("duration_ms", 0),
            "code": "compile_failed",
        },
        status=422,
    )


async def _handle_pdf(request: web.Request) -> web.StreamResponse:
    """Serve the compiled PDF.

    ``Content-Disposition: inline`` plus a restrictive per-response CSP: the
    document is rendered in the browser's own PDF viewer, and it is content the
    agent (or a cloned repo) produced, so it must not be able to run script in the
    dashboard's origin.
    """
    name = request.query.get("name", "").strip()

    def _resolve() -> tuple[Path, Path | None]:
        """BLOCKING — authorize and resolve the PDF path in ONE hop.

        Returns the PATH, not the bytes. Reading them here put the whole file in
        gateway memory: a PDF's size is decided by the document being compiled (and
        by a cloned repo, which can simply ship a large ``main.pdf``), so a single
        open of the viewer could exhaust the process. ``web.FileResponse`` streams
        from disk instead, so the response costs a buffer rather than the file.

        The check/use window widens from "none" to "the file could be deleted between
        `is_file()` and the send". That trade is deliberate and small: the failure mode
        is a 404 or a truncated download of a file the user just deleted, against an
        OOM that takes the whole gateway — every chat session, cron and the heartbeat
        — with it.
        """
        project = _project(name)
        main_file = store.resolve_main_file(project)
        if main_file is None:
            return project, None
        # `None` when the derived name is not contained — a cloned repo shipping
        # `main.pdf -> ~/.kiro/crew/.local_secret` would otherwise have that file
        # streamed straight to the browser by the `FileResponse` below.
        pdf = store.pdf_path(project, main_file)
        if pdf is None or not pdf.is_file():
            return project, None
        return project, pdf

    project, pdf_path = await asyncio.to_thread(_resolve)
    if pdf_path is None:
        raise web.HTTPNotFound(reason="no PDF yet — compile first")
    # Every header the buffered response carried is preserved. The CSP and `nosniff`
    # are load-bearing, not decoration: this is agent- or repo-produced content
    # rendered inline by the browser's own PDF viewer, so it must not be able to run
    # script in the dashboard's origin.
    return web.FileResponse(
        path=pdf_path,
        headers={
            "Content-Type": "application/pdf",
            "Content-Disposition": f'inline; filename="{project.name}.pdf"',
            "Content-Security-Policy": "sandbox; default-src 'none'; object-src 'none'",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


# ── git ─────────────────────────────────────────────────────────────────────
#
# Each of these four validates the project name in ONE thread hop and then awaits
# a git subprocess with the resolved path. There is nothing to group the check
# with — the use is the `await` itself — and grouping is impossible anyway, since
# `gitops` spawns through the event loop's own subprocess transport. The
# check/use window is therefore exactly what it was before the offload.


async def _handle_git_status(request: web.Request) -> web.StreamResponse:
    project = await asyncio.to_thread(_project, request.query.get("name", "").strip())
    try:
        result = await gitops.status(project)
    except gitops.GitError as exc:
        return web.json_response({"is_git": False, "error": _clean(str(exc))})
    payload = result.to_dict()
    # Commit subjects and `git status` lines are author-supplied text from the
    # repository, which may be one this app cloned rather than one it created.
    for key in ("changes", "recent_commits"):
        if isinstance(payload.get(key), list):
            payload[key] = [_clean(str(item)) for item in payload[key]]
    # `branch` is the same class of value and was the one string field here that
    # skipped the pass: a ref name is chosen by whoever authored the repository, it is
    # rendered in the toolbar, and a branch can legally be named almost anything. Same
    # omission shape as the diagnostic `file` above — redact the list fields, miss the
    # scalar beside them.
    if payload.get("branch"):
        payload["branch"] = _clean(str(payload["branch"]))
    return web.json_response(payload)


async def _handle_git_commit(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    project = await asyncio.to_thread(_project, _str_field(body, "name"))
    message = _str_field(body, "message") or gitops.DEFAULT_COMMIT_MESSAGE
    try:
        output = await gitops.commit(project, message)
    except gitops.GitSandboxUnavailable as exc:
        # Before the `GitError` clause because it is a subclass — the narrower
        # except must come first or this would be reported as `git_failed`, which
        # sends the user looking at their repository instead of at the one config
        # flag that is actually the remedy.
        return web.json_response(
            {"error": _clean(str(exc)), "code": "git_sandbox_unavailable"},
            status=422,
        )
    except gitops.GitError as exc:
        return web.json_response(
            {"error": _clean(str(exc)), "output": _clean(exc.output), "code": "git_failed"},
            status=422,
        )
    return web.json_response({"ok": True, "output": _clean(output)})


async def _handle_git_push(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    project = await asyncio.to_thread(_project, _str_field(body, "name"))
    try:
        output = await gitops.push(project)
    except gitops.GitSandboxUnavailable as exc:
        # Narrower subclass first — see `_handle_git_commit`.
        return web.json_response(
            {"error": _clean(str(exc)), "code": "git_sandbox_unavailable"},
            status=422,
        )
    except gitops.GitError as exc:
        # Two literal-status returns rather than `status=401 if ... else 422`: the
        # error-code scanner reads a computed status as `dynamic_status` and cannot
        # tell the response is an error at all.
        if exc.auth:
            return web.json_response(
                {
                    "error": _clean(str(exc)),
                    "output": _clean(exc.output),
                    "code": "git_auth_failed",
                },
                status=401,
            )
        return web.json_response(
            {"error": _clean(str(exc)), "output": _clean(exc.output), "code": "git_failed"},
            status=422,
        )
    return web.json_response({"ok": True, "output": _clean(output)})


async def _handle_git_pull(request: web.Request) -> web.StreamResponse:
    body = await _json_body(request)
    project = await asyncio.to_thread(_project, _str_field(body, "name"))
    try:
        output, stashed = await gitops.pull(project)
    except gitops.GitSandboxUnavailable as exc:
        # Narrower subclass first — see `_handle_git_commit`.
        return web.json_response(
            {"error": _clean(str(exc)), "code": "git_sandbox_unavailable"},
            status=422,
        )
    except gitops.GitConflict as exc:
        return web.json_response(
            {"error": _clean(str(exc)), "output": _clean(exc.output), "code": "git_conflict"},
            status=409,
        )
    except gitops.GitError as exc:
        return web.json_response(
            {"error": _clean(str(exc)), "output": _clean(exc.output), "code": "git_failed"},
            status=422,
        )
    return web.json_response({"ok": True, "output": _clean(output), "stashed": stashed})


# ── registration ────────────────────────────────────────────────────────────

#: Every route, as ``(method, relative path, handler)``. One table so the
#: registration and the tests that pin it cannot drift apart.
async def _handle_agent_chat(request: web.Request) -> web.StreamResponse:
    """Open, or reopen, the paper's own agent chat and answer its slot key.

    One chat per paper, owned by this app (``permissions.chatSlots``) and keyed
    ``papyrus-<paper>``, so the panel beside the PDF comes back to the same
    conversation on every visit. Like the built-in's session it is persistent,
    titled ``Papyrus: <paper>``. A new chat opens on the agent the person chose in
    the settings, else on their default agent; the gateway fixes a chat's agent when
    it is created, so one that exists keeps its own. ``agent`` names the chosen agent
    an empty chat runs on, and ``agent_fallback`` the chosen one a new chat could not
    use (gone, or refused by the gateway: an app's chat never runs as a Bot); each is
    there only when it applies. ``created``
    says the chat is new; ``empty`` says it holds no message the person sent,
    so the page hands it the paper's context. That context waits in the
    gateway's memory for the first message, so a restart or its hour's expiry
    drops it: an empty chat is handed it again on every open until the first
    message carries it. The chat's rows are read as roles only
    (``chat_slots.status``), never their text; a gateway without that read reports
    only a new chat as empty.
    """
    body = await _json_body(request)
    name = _str_field(body, "name")
    await asyncio.to_thread(_project, name)
    ctx = _host.bound()
    slots = getattr(ctx, "chat_slots", None)
    if slots is None:
        return web.json_response(
            {"error": "this Kiro Crew cannot open an app chat", "code": "agent_chat_unavailable"},
            status=409,
        )
    state = request.app["state"]
    key = f"{ctx.name}-{name}"
    try:
        live = slots.get(state, key)
        if live is None:
            live = await slots.restore(state, key, adopt_closed=True)
        chosen = ""
        if _host.agent_choice_available():
            chosen = await asyncio.to_thread(settings.chosen_agent)
        slot = None
        if live is None and chosen and chosen in (await _host.agent_names(request) or ()):
            try:
                slot, created = await slots.open(state, key, agent=chosen)
            except PermissionError:
                logger.warning("papyrus: this Kiro Crew refused the chosen agent for a paper chat")
        on_chosen = slot is not None
        if slot is None:
            slot, created = await slots.open(state, key)
    except PermissionError:
        return web.json_response(
            {"error": "the chat for this paper is not Papyrus's", "code": "agent_chat_refused"},
            status=403,
        )
    slots.set_title(state, slot, f"Papyrus: {name}", only_untitled=True)
    read_status = getattr(slots, "status", None)
    status = (read_status(state, slot.key) if callable(read_status) else None) or {}
    empty = bool(created) or (
        callable(read_status) and "user" not in (status.get("roles") or [])
    )
    answer: dict[str, Any] = {"key": slot.key, "created": bool(created), "empty": empty}
    if created and chosen:
        answer["agent" if on_chosen else "agent_fallback"] = chosen
    elif empty and chosen and status.get("agent") == chosen:
        answer["agent"] = chosen
    return web.json_response(answer)


ROUTES: tuple[tuple[str, str, _Handler], ...] = (
    ("GET", "/health", _handle_health),
    ("POST", "/compiler/provision", _handle_provision_compiler),
    ("GET", "/settings", _handle_get_settings),
    ("PUT", "/settings", _handle_put_settings),
    ("GET", "/projects", _handle_list_projects),
    ("POST", "/projects", _handle_create_project),
    ("POST", "/projects/clone", _handle_clone_project),
    ("GET", "/project", _handle_get_project),
    ("DELETE", "/project", _handle_delete_project),
    ("GET", "/files", _handle_list_files),
    ("GET", "/file", _handle_read_file),
    ("PUT", "/file", _handle_save_file),
    ("POST", "/file", _handle_create_file),
    ("DELETE", "/file", _handle_delete_file),
    ("PUT", "/main", _handle_set_main),
    ("PUT", "/title", _handle_set_title),
    ("POST", "/compile", _handle_compile),
    ("GET", "/pdf", _handle_pdf),
    ("GET", "/git", _handle_git_status),
    ("POST", "/git/commit", _handle_git_commit),
    ("POST", "/git/push", _handle_git_push),
    ("POST", "/git/pull", _handle_git_pull),
    ("POST", "/agent-chat", _handle_agent_chat),
)


def register_routes(ctx: Any) -> list[_host.Route]:
    """The ``backend.hooks.routes`` hook: bind *ctx* and return the route records.

    Registering touches no file: the data directory is created by the first
    request that needs it. A gateway below App Kit level 1, or one without the
    controls compiling and git need, is reported through ``ctx.health`` so the
    operator sees why those requests are refused.
    """
    _host.bind(ctx)
    for issue in _host.capability_issues(ctx):
        health = getattr(ctx, "health", None)
        mark = getattr(health, "mark_degraded", None)
        if callable(mark):
            mark(issue)
        logger.warning("papyrus: %s", issue)
    return [_host.Route(method, path, _owner_only(handler)) for method, path, handler in ROUTES]
