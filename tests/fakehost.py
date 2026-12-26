"""A stand-in for the Kiro Crew gateway, so the tests need no Kiro Crew install.

``backend/_host.py`` resolves every backend SDK name through one function,
``_host._host_attr(module, name)``. :class:`FakeHost` answers it from a table of
small, offline implementations keyed ``(SDK, name)``; a test that needs a
different host (one without the sandbox, one whose sandbox refuses, an older
SDK) edits the table through the ``fake_host`` fixture.

These fakes stand in for the host's controls, they do not re-implement them: the
sandbox fake runs the argv unwrapped, the sensitive-path fake knows a handful of
names. What the tests check is that Papyrus routes every spawn, path and read
through the host and refuses when the host does. The controls themselves are
tested in Kiro Crew.

:class:`FakeCtx` is the ``AppContext`` the gateway hands the hooks, with the
fields Papyrus reads (App Kit level 1, and ``verified_download`` from level 20).
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import web

#: The backend SDK package every name below is published by.
SDK = "kiro_crew.apps.backend_sdk"

#: The level the fake SDK reports: the App Kit level of a current gateway.
SDK_LEVEL = 23

# ── sandbox ─────────────────────────────────────────────────────────────────


class SandboxUnavailableError(RuntimeError):
    """The host's own refusal type (``backend_sdk.SandboxUnavailableError``)."""

    def __init__(self, message: str = "no sandbox backend", *, kind: str = "no_backend") -> None:
        super().__init__(message)
        self.kind = kind


class OutputLimitExceeded(subprocess.SubprocessError):
    """The host's ``backend_sdk.OutputLimitExceeded``."""

    def __init__(self, cmd: list[str], limit: int, stdout: bytes, stderr: bytes) -> None:
        super().__init__(f"the child wrote more than {limit} bytes to a pipe and was stopped")
        self.cmd = cmd
        self.limit = limit
        self.stdout = stdout
        self.stderr = stderr


@dataclass
class SpawnRecord:
    argv: list[str]
    mode: str
    kwargs: dict[str, Any]


class FakeSandbox:
    """The host's ``run_sandboxed_async``: records each call, runs the argv unwrapped.

    ``refuse`` refuses every spawn; ``refuse_masked`` refuses only a spawn that asks
    for masks (``hide_data_home_secrets``), as the gateway does on a host with no
    sandbox backend. ``result`` replaces the real child with a fixed
    ``(returncode, stdout, stderr)``, or with an exception to raise.
    """

    def __init__(self) -> None:
        self.calls: list[SpawnRecord] = []
        self.refuse: BaseException | None = None
        self.refuse_masked: BaseException | None = None
        self.result: tuple[int, bytes, bytes] | BaseException | None = None

    def record(self, argv: list[str], mode: str, **kwargs: Any) -> None:
        self.calls.append(SpawnRecord(list(argv), mode, dict(kwargs)))
        if self.refuse is not None:
            raise self.refuse
        if kwargs.get("hide_data_home_secrets") and self.refuse_masked is not None:
            raise self.refuse_masked

    async def run_sandboxed_async(
        self,
        argv: list[str],
        *,
        mode: str = "standard",
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout: float | None = None,
        max_output_bytes: int | None = None,
        hide_data_home_secrets: bool = False,
        **kw: Any,
    ) -> "subprocess.CompletedProcess[bytes]":
        self.record(
            argv,
            mode,
            env=env,
            cwd=cwd,
            timeout=timeout,
            max_output_bytes=max_output_bytes,
            hide_data_home_secrets=hide_data_home_secrets,
            **kw,
        )
        if isinstance(self.result, BaseException):
            raise self.result
        if self.result is not None:
            code, out, err = self.result
            return subprocess.CompletedProcess(argv, code, out, err)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise subprocess.TimeoutExpired(argv, timeout or 0.0) from None
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            raise
        if max_output_bytes is not None and max(len(out), len(err)) > max_output_bytes:
            raise OutputLimitExceeded(
                argv, max_output_bytes, out[:max_output_bytes], err[:max_output_bytes]
            )
        return subprocess.CompletedProcess(argv, proc.returncode or 0, out, err)


# ── security ────────────────────────────────────────────────────────────────

#: Path components the fake's sensitive-path gate refuses wherever they appear.
SENSITIVE_COMPONENTS = frozenset({".ssh", ".aws", ".gnupg", ".local_secret", "sel_hmac.key"})


def is_sensitive_path(path: str, base_dir: str | None = None) -> bool:
    parts = {p.lower() for p in Path(path).parts}
    return bool(parts & SENSITIVE_COMPONENTS)


def minimal_env(**extra: str) -> dict[str, str]:
    keep = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP", "LANG")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(extra)
    return env


class FileTooLargeError(Exception):
    """The host's ``backend_sdk.FileTooLargeError``."""


def read_bytes_nofollow(
    raw: str,
    *,
    within_root: str | None = None,
    max_bytes: int | None = None,
    within_root_is_canonical: bool = False,
) -> bytes | None:
    """No-follow, hard-link-refusing, contained, capped read (the host's contract)."""
    try:
        fd = os.open(raw, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return None
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return None
        if within_root is not None:
            real = os.path.realpath(raw)
            root = within_root if within_root_is_canonical else os.path.realpath(within_root)
            if os.path.commonpath([real, root]) != root:
                return None
        if max_bytes is not None and st.st_size > max_bytes:
            raise FileTooLargeError(raw)
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


# ── git config hooks ────────────────────────────────────────────────────────


class GitHookScanError(RuntimeError):
    """The host's ``backend_sdk.GitHookScanError``."""


class FakeHookScanner:
    """The host's ``git_hook_disable_args_async``: its listing git runs in the sandbox."""

    def __init__(self, sandbox: FakeSandbox) -> None:
        self.sandbox = sandbox
        self.calls: list[tuple[Path, str]] = []
        self.envs: list[dict[str, str] | None] = []
        self.args: list[str] = []
        self.refuse: BaseException | None = None

    async def git_hook_disable_args_async(
        self, cwd: Path, *, mode: str = "standard", env: dict[str, str] | None = None
    ) -> list[str]:
        self.calls.append((Path(cwd), mode))
        self.envs.append(env)
        # The host runs its listing git through the same chokepoint; so does this.
        self.sandbox.record(["git", "config", "--get-regexp", r"^hook\."], mode, env=env)
        if self.refuse is not None:
            raise self.refuse
        return list(self.args)


# ── descriptor paths and the atomic write ───────────────────────────────────


def fd_real_path(fd: int) -> str | None:
    """Where an open descriptor really is (``/proc/self/fd``, ``F_GETPATH``, Win32)."""
    try:
        if sys.platform.startswith("linux"):
            return os.readlink(f"/proc/self/fd/{fd}")
        if sys.platform == "darwin":
            import fcntl

            buf = fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH", 50), b"\0" * 1024)
            return os.fsdecode(buf.split(b"\0", 1)[0])
        if sys.platform == "win32":
            import ctypes
            import msvcrt
            from ctypes import wintypes

            handle = msvcrt.get_osfhandle(fd)
            get = ctypes.windll.kernel32.GetFinalPathNameByHandleW  # type: ignore[attr-defined]
            get.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
            get.restype = wintypes.DWORD
            buf = ctypes.create_unicode_buffer(32768)
            n = get(handle, buf, 32768, 0)
            if not n:
                return None
            text = buf.value
            if text.startswith("\\\\?\\UNC\\"):
                return "\\\\" + text[8:]
            if text.startswith("\\\\?\\"):
                return text[4:]
            return text
    except OSError:
        return None
    return None


def atomic_write(
    path: Path | str,
    content: str | bytes,
    *,
    fsync: bool = False,
    mode: int | None = None,
    newline: str | None = None,
    restrict_to_owner: bool = False,
) -> None:
    """A unique ``O_EXCL`` temp file beside *path*, the mode, then one rename."""
    target = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        data = content.encode("utf-8") if isinstance(content, str) else content
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if mode is not None and os.name != "nt":
                os.fchmod(handle.fileno(), mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# ── the verified download ───────────────────────────────────────────────────


class VerifiedDownloadError(OSError):
    """The host's ``backend_sdk.VerifiedDownloadError``."""


def redact_url(url: str) -> str:
    """Scheme, host and port only (the host's shape)."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}"


class FakeDownloader:
    """``ctx.verified_download``: https only, pinned by sha256 and exact size.

    Streams *url* through ``urllib.request.build_opener`` (which the tests mock)
    into a staging file in the destination's own folder, and installs it at
    *dest* only when both pins match. Every failure raises
    :class:`VerifiedDownloadError` naming the host, never the url's path.
    """

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, dest: str, *, sha256: str, size: int) -> Path:
        self.calls.append({"url": url, "dest": dest, "sha256": sha256, "size": size})
        if not isinstance(size, int) or size < 1 or len(sha256) != 64:
            raise ValueError("a verified download needs a sha256 and an exact size")
        rel = Path(dest)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError("dest must be a relative path inside the data directory")
        target = self.data_dir / rel
        if not target.parent.is_dir():
            raise VerifiedDownloadError(f"the destination folder does not exist in {self.data_dir}")
        if not url.lower().startswith("https://"):
            raise ValueError("a verified download is https only")
        staging = target.parent / f".{os.urandom(16).hex()}.kc-dl"
        digest = hashlib.sha256()
        try:
            opener = urllib.request.build_opener()
            with opener.open(url, timeout=600) as response, open(staging, "xb") as out:
                done = 0
                while True:
                    chunk = response.read(1 << 18)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > size:
                        raise VerifiedDownloadError(
                            f"more than {size} bytes from {redact_url(url)}"
                        )
                    out.write(chunk)
                    digest.update(chunk)
            if done != size:
                raise VerifiedDownloadError(f"{done} bytes, not {size}, from {redact_url(url)}")
            if digest.hexdigest() != sha256:
                raise VerifiedDownloadError(f"sha256 mismatch from {redact_url(url)}")
            os.replace(staging, target)
            return target
        except VerifiedDownloadError:
            raise
        except Exception as exc:  # noqa: BLE001 - the host reports the type, not the text
            raise VerifiedDownloadError(
                f"download failed ({type(exc).__name__}) from {redact_url(url)}"
            ) from None
        finally:
            with contextlib.suppress(OSError):
                staging.unlink()


# ── the host table ──────────────────────────────────────────────────────────


class FakeHost:
    """Answers ``_host._host_attr`` from :attr:`table`."""

    def __init__(self, data_home: Path) -> None:
        self.sandbox = FakeSandbox()
        self.hooks = FakeHookScanner(self.sandbox)
        self.data_home = data_home
        self.table: dict[tuple[str, str], Any] = {
            (SDK, "SDK_LEVEL"): SDK_LEVEL,
            (SDK, "run_sandboxed_async"): self.sandbox.run_sandboxed_async,
            (SDK, "SandboxUnavailableError"): SandboxUnavailableError,
            (SDK, "OutputLimitExceeded"): OutputLimitExceeded,
            (SDK, "minimal_env"): minimal_env,
            (SDK, "is_sensitive_path"): is_sensitive_path,
            (SDK, "read_bytes_nofollow"): read_bytes_nofollow,
            (SDK, "FileTooLargeError"): FileTooLargeError,
            (SDK, "git_hook_disable_args_async"): self.hooks.git_hook_disable_args_async,
            (SDK, "GitHookScanError"): GitHookScanError,
            (SDK, "fd_real_path"): fd_real_path,
            (SDK, "atomic_write"): atomic_write,
        }

    def attr(self, module: str, name: str) -> Any | None:
        return self.table.get((module, name))

    def remove(self, name: str) -> None:
        """Take one backend SDK name away, as an older or smaller gateway lacks it."""
        self.table.pop((SDK, name), None)

    def set(self, name: str, value: Any) -> None:
        """Replace one backend SDK name."""
        self.table[(SDK, name)] = value


# ── the app context ─────────────────────────────────────────────────────────


@dataclass
class ScrubResult:
    text: str
    credentials_removed: int = 0
    urls_removed: int = 0
    redacted: bool = False


class FakeScrub:
    """``ctx.scrub``: redacts the credential shapes the tests use; ``raises`` fails it."""

    def __init__(self) -> None:
        self.calls = 0
        self.raises: BaseException | None = None

    def outbound(self, text: str) -> ScrubResult:
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        import re

        out = re.sub(
            r"(ghp_|glpat-|xoxb-|sk-)[A-Za-z0-9_\-]{6,}|AKIA[A-Z0-9]{12,}|"
            r"(?=[A-Za-z0-9/+]*\d)(?=[A-Za-z0-9/+]*[A-Za-z])[A-Za-z0-9/+]{32,}|password=\S+|https?://[^\s/@:]+:[^\s/@]+@",
            "[REDACTED]",
            text,
        )
        return ScrubResult(out, redacted=out != text)


class FakeAudit:
    def __init__(self) -> None:
        self.rows: list[dict[str, str]] = []

    def record(self, operation: str, outcome: str, *, resources: str = "", error: str = "") -> None:
        self.rows.append(
            {"operation": f"papyrus.{operation}", "outcome": outcome, "resources": resources, "error": error}
        )


class FakeHealth:
    def __init__(self) -> None:
        self.status = "healthy"
        self.issues: list[str] = []

    def mark_degraded(self, issue: str) -> None:
        self.status = "degraded"
        self.issues.append(issue)


OWNER = "U-OWNER"
#: Someone the owner shares the gateway with: passes the plain gate, never ``host_only``.
TEAMMATE = "U-TEAMMATE"


@dataclass
class FakeRoster:
    """The host's ``ctx.agent_roster`` (App Kit level 26): ``GET /api/agents/catalog``.

    ``rows`` are the answer's rows; ``status`` is its status; ``compress`` sends the
    body the way the host sends a long one to a browser that accepts gzip.
    """

    rows: list[dict[str, Any]] = field(default_factory=list)
    status: int = 200
    compress: bool = False
    calls: int = 0

    def install(self, name: Any, **over: Any) -> None:
        self.rows.append({"name": name, "selection_kind": "template", "markdown_only": False, **over})

    def remove(self, name: str) -> None:
        self.rows = [row for row in self.rows if row["name"] != name]

    async def __call__(self, request: web.Request) -> web.Response:
        assert isinstance(request, web.Request)
        self.calls += 1
        body = json.dumps({"agents": self.rows, "default_agent": "kirocrew"}).encode()
        headers = {"Content-Encoding": "gzip"} if self.compress else {}
        return web.Response(
            body=gzip.compress(body) if self.compress else body,
            status=self.status,
            headers=headers,
            content_type="application/json",
        )


@dataclass
class FakeCtx:
    """The gateway's ``AppContext`` at App Kit level 1, as Papyrus reads it.

    ``require_owner`` is the host predicate: the configured owner, as a dashboard
    subject (no app claim). :data:`TEAMMATE` passes too unless ``host_only`` is asked,
    an argument the host knows from level 115 on. Everyone else gets the host's 403
    ``owner_only``.
    """

    data_dir: Path
    name: str = "papyrus"
    sdk_level: int = SDK_LEVEL
    scrub: FakeScrub = field(default_factory=FakeScrub)
    audit: FakeAudit = field(default_factory=FakeAudit)
    health: FakeHealth = field(default_factory=FakeHealth)
    owner: str | None = OWNER
    owner_calls: list[str] = field(default_factory=list)
    verified_download: Any = None

    def __post_init__(self) -> None:
        if self.verified_download is None:
            self.verified_download = FakeDownloader(self.data_dir)

    async def require_owner(
        self, request: web.Request, operation: str, **scope: bool
    ) -> web.StreamResponse | None:
        if scope and self.sdk_level < 115:
            raise TypeError("require_owner() got an unexpected keyword argument")
        self.owner_calls.append(operation)
        user = request.get("user", OWNER)
        app_claim = request.get("app", "")
        if self.owner is not None and user == self.owner and app_claim == "" and "app" in request:
            return None
        if self.owner is not None and "user" not in request and "app" not in request:
            # A test request that carries no identity is the owner's dashboard call.
            return None
        if user == TEAMMATE and request.get("app") == "" and not scope.get("host_only"):
            return None
        return web.json_response({"error": "owner only", "code": "owner_only"}, status=403)
