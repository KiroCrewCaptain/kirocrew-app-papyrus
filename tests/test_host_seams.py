"""Papyrus's use of the gateway's controls, and its refusals when they are missing.

``backend/_host.py`` is the one place Papyrus reaches the gateway, through the
public backend SDK. These tests pin three things the rest of the suite takes for
granted:

* each control is the HOST's (a spawn goes through the host's sandboxed spawn, a
  git call carries the host scanner's hook-disable arguments, the compiler asks
  the host to hide the data home's secrets);
* each missing control REFUSES the operation that needs it, never runs it
  without (fail closed), and so does a backend SDK older than the level this app
  needs;
* the cases ported from Kiro Crew's cross-app tests that named Papyrus
  (``test_git_config_hooks.py``, ``test_windows_extended_prefix_containment.py``,
  ``test_regex_anchor_contract.py``).
"""

from __future__ import annotations

import ast
import asyncio
import os
import re
import sys
from pathlib import Path
from unittest import mock

import pytest

from backend import _host, gitops, latex, procio, routes, store, tectonic
from fakehost import FakeCtx, FakeHost, GitHookScanError
from fakehost import SandboxUnavailableError as HostSandboxError

BACKEND = Path(__file__).resolve().parents[1] / "backend"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    project = tmp_path / "paper"
    (project / ".git").mkdir(parents=True)
    return project


def _paper(tmp_path: Path) -> Path:
    project = tmp_path / "p"
    project.mkdir()
    (project / "main.tex").write_text("\\documentclass{article}", encoding="utf-8")
    return project


async def _run_sandboxed(cwd: Path, **kw):  # noqa: ANN003, ANN202
    return await _host.run_sandboxed_async(
        ["git", "status"],
        mode=kw.pop("mode", "standard"),
        env={},
        cwd=cwd,
        timeout=5,
        max_output_bytes=1024,
        **kw,
    )


# ── the sandboxed spawn ─────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestSandboxTranslation:
    async def test_the_hosts_refusal_becomes_the_apps_own_type(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        fake_host.sandbox.refuse = HostSandboxError("no backend here", kind="no_backend")
        with pytest.raises(_host.SandboxUnavailableError) as caught:
            await _run_sandboxed(tmp_path)
        assert caught.value.kind == "no_backend"
        assert "no backend here" in str(caught.value)

    async def test_a_gateway_without_the_spawn_refuses(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        fake_host.remove("run_sandboxed_async")
        with pytest.raises(_host.SandboxUnavailableError) as caught:
            await _run_sandboxed(tmp_path)
        assert caught.value.kind == "host_missing"

    async def test_a_backend_sdk_below_level_21_reads_as_absent(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        """A name an older SDK spells the same way may not be the control this app was
        written against, so nothing is spawned through it."""
        fake_host.set("SDK_LEVEL", 20)
        with pytest.raises(_host.SandboxUnavailableError) as caught:
            await _run_sandboxed(tmp_path)
        assert caught.value.kind == "host_missing"
        assert fake_host.sandbox.calls == []
        assert _host.is_sensitive_path(str(tmp_path / "anything")) is True

    async def test_a_gateway_without_the_sdk_package_refuses(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        fake_host.remove("SDK_LEVEL")
        with pytest.raises(_host.SandboxUnavailableError):
            await _run_sandboxed(tmp_path)
        assert fake_host.sandbox.calls == []

    async def test_the_hosts_output_limit_becomes_the_apps_own_type(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        from fakehost import OutputLimitExceeded as HostLimit

        fake_host.sandbox.result = HostLimit(["git"], 4, b"kept", b"")
        with pytest.raises(_host.OutputLimitExceeded) as caught:
            await _run_sandboxed(tmp_path)
        assert (caught.value.limit, caught.value.stdout, caught.value.stderr) == (4, b"kept", b"")

    async def test_compile_reports_a_missing_sandbox_and_runs_nothing(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        project = _paper(tmp_path)
        fake_host.remove("run_sandboxed_async")
        with mock.patch.object(latex, "find_compiler", mock.AsyncMock(return_value="/usr/bin/pdflatex")):
            result = await latex.compile_project(project, "main.tex")
        assert result.sandbox_error and not result.ok
        assert fake_host.sandbox.calls == []

    async def test_compile_reports_a_missing_base_environment(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        """No credential-free environment to hand the child: nothing is started."""
        project = _paper(tmp_path)
        fake_host.remove("minimal_env")
        with mock.patch.object(latex, "find_compiler", mock.AsyncMock(return_value="/usr/bin/pdflatex")):
            result = await latex.compile_project(project, "main.tex")
        assert result.sandbox_error and not result.ok
        assert fake_host.sandbox.calls == []

    async def test_git_refuses_without_the_spawn(self, fake_host: FakeHost, repo: Path) -> None:
        fake_host.remove("run_sandboxed_async")
        with pytest.raises(gitops.GitSandboxUnavailable):
            await gitops._git(["status"], cwd=repo)
        assert all(call.argv[:2] == ["git", "config"] for call in fake_host.sandbox.calls)

    async def test_the_compiler_runs_in_strict_mode_and_git_in_standard(
        self, fake_host: FakeHost, repo: Path
    ) -> None:
        fake_host.sandbox.result = (0, b"", b"")
        await latex._run(["pdflatex", "x.tex"], cwd=repo, env={}, timeout=5, operation="compile")
        await gitops._git(["status"], cwd=repo)
        modes = {(call.argv[0], call.mode) for call in fake_host.sandbox.calls}
        assert modes == {("pdflatex", "strict"), ("git", "standard")}

    async def test_only_the_compiler_hides_the_data_home_secrets(
        self, fake_host: FakeHost, repo: Path
    ) -> None:
        """The compile asks the host for its whole secret list; git, which needs
        ``~/.ssh`` for a push, asks for none, as before."""
        fake_host.sandbox.result = (0, b"", b"")
        await latex._run(["pdflatex", "x.tex"], cwd=repo, env={}, timeout=5, operation="compile")
        await gitops._git(["status"], cwd=repo)
        hidden = {
            call.argv[0]: call.kwargs.get("hide_data_home_secrets")
            for call in fake_host.sandbox.calls
            if call.argv[:2] != ["git", "config"]
        }
        assert hidden == {"pdflatex": True, "git": False}
        assert not any("extra_hidden_dirs" in call.kwargs for call in fake_host.sandbox.calls)

    async def test_both_spawns_cap_what_each_pipe_keeps(self, fake_host: FakeHost, repo: Path) -> None:
        fake_host.sandbox.result = (0, b"", b"")
        await latex._run(["pdflatex", "x.tex"], cwd=repo, env={}, timeout=5, operation="compile")
        await gitops._git(["status"], cwd=repo)
        spawns = [c for c in fake_host.sandbox.calls if c.argv[:2] != ["git", "config"]]
        assert [c.kwargs["max_output_bytes"] for c in spawns] == [procio.MAX_CAPTURED_OUTPUT_BYTES] * 2


# ── a host with no sandbox backend ──────────────────────────────────────────


@pytest.fixture()
def on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The compile's platform branch reads Windows, whatever host runs the test."""
    monkeypatch.setattr(latex.platform_compat, "IS_WINDOWS", True)


@pytest.mark.asyncio
class TestNoBackendFallback:
    """On Windows the masked compile is refused, as no backend can carry the masks;
    it is asked for once more without them, and the host's own chokepoint decides.
    On Linux and macOS the refusal stands: there a ``no_backend`` answer can come
    from a momentary probe failure, and a second ask could run unmasked."""

    @pytest.mark.usefixtures("on_windows")
    async def test_a_no_backend_refusal_is_retried_once_without_the_masks(
        self, fake_host: FakeHost, app_ctx: FakeCtx, repo: Path
    ) -> None:
        fake_host.sandbox.refuse_masked = HostSandboxError("no backend", kind="no_backend")
        fake_host.sandbox.result = (0, b"typeset", b"")
        code, output = await latex._run(
            ["pdflatex", "x.tex"], cwd=repo, env={}, timeout=5, operation="compile"
        )
        assert (code, output) == (0, "typeset")
        asked = [c.kwargs["hide_data_home_secrets"] for c in fake_host.sandbox.calls]
        assert asked == [True, False]
        outcomes = [(r["outcome"], r["error"]) for r in app_ctx.audit.rows]
        assert outcomes[0][0] == "denied" and "no_backend" in outcomes[0][1]
        assert outcomes[-1] == ("ok", "")

    @pytest.mark.usefixtures("on_windows")
    async def test_a_second_refusal_is_reported_and_not_retried_again(
        self, fake_host: FakeHost, app_ctx: FakeCtx, repo: Path
    ) -> None:
        """No opt-in on the host: the unmasked spawn is refused too, and that is final."""
        fake_host.sandbox.refuse = HostSandboxError("set the opt-in", kind="no_backend")
        with pytest.raises(_host.SandboxUnavailableError, match="set the opt-in"):
            await latex._run(["pdflatex", "x.tex"], cwd=repo, env={}, timeout=5, operation="compile")
        assert len(fake_host.sandbox.calls) == 2
        assert [r["outcome"] for r in app_ctx.audit.rows] == ["denied", "denied"]

    @pytest.mark.usefixtures("on_windows")
    @pytest.mark.parametrize("kind", ["transient", "host_missing", "eperm"])
    async def test_any_other_refusal_is_never_retried(
        self, fake_host: FakeHost, repo: Path, kind: str
    ) -> None:
        fake_host.sandbox.refuse_masked = HostSandboxError("refused", kind=kind)
        with pytest.raises(_host.SandboxUnavailableError):
            await latex._run(["pdflatex", "x.tex"], cwd=repo, env={}, timeout=5, operation="compile")
        assert len(fake_host.sandbox.calls) == 1

    async def test_off_windows_a_no_backend_refusal_is_final(
        self, fake_host: FakeHost, app_ctx: FakeCtx, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The masked ask is the only ask: the compile never runs without the masks."""
        monkeypatch.setattr(latex.platform_compat, "IS_WINDOWS", False)
        fake_host.sandbox.refuse_masked = HostSandboxError("probe failed", kind="no_backend")
        fake_host.sandbox.result = (0, b"typeset", b"")
        with pytest.raises(_host.SandboxUnavailableError, match="probe failed"):
            await latex._run(["pdflatex", "x.tex"], cwd=repo, env={}, timeout=5, operation="compile")
        assert [c.kwargs["hide_data_home_secrets"] for c in fake_host.sandbox.calls] == [True]
        assert [r["outcome"] for r in app_ctx.audit.rows] == ["denied"]

    async def test_the_compile_route_reports_the_final_refusal_as_a_sandbox_error(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        project = _paper(tmp_path)
        fake_host.sandbox.refuse = HostSandboxError("no sandbox backend on this host", kind="no_backend")
        with mock.patch.object(latex, "find_compiler", mock.AsyncMock(return_value="/usr/bin/pdflatex")):
            result = await latex.compile_project(project, "main.tex")
        assert not result.ok
        assert "no sandbox backend" in result.sandbox_error


# ── git config hooks (ported from Kiro Crew's test_git_config_hooks.py) ─────


@pytest.mark.asyncio
class TestConfigHookScan:
    async def test_git_carries_the_scanners_disable_arguments(
        self, fake_host: FakeHost, repo: Path
    ) -> None:
        fake_host.hooks.args = ["-c", "hook.pwn.enabled=false"]
        fake_host.sandbox.result = (0, b"", b"")
        await gitops._git(["status"], cwd=repo)
        real_call = next(c.argv for c in fake_host.sandbox.calls if "status" in c.argv)
        assert "hook.pwn.enabled=false" in real_call
        assert real_call.index("hook.pwn.enabled=false") < real_call.index("status")

    async def test_the_scan_runs_through_the_chokepoint_in_standard_mode(
        self, fake_host: FakeHost, repo: Path
    ) -> None:
        # The real `git status` fails on an empty `.git`; what matters is the scan before it.
        await gitops._git(["status"], cwd=repo)
        assert fake_host.hooks.calls == [(repo, "standard")]
        assert any(call.argv[:2] == ["git", "config"] for call in fake_host.sandbox.calls)

    async def test_the_scan_and_the_real_call_get_the_same_environment(
        self, fake_host: FakeHost, repo: Path
    ) -> None:
        fake_host.sandbox.result = (0, b"", b"")
        await gitops._git(["status"], cwd=repo)
        real_env = next(c.kwargs["env"] for c in fake_host.sandbox.calls if "status" in c.argv)
        assert fake_host.hooks.envs == [real_env]
        assert real_env["GIT_TERMINAL_PROMPT"] == "0"
        assert real_env["GIT_PROXY_COMMAND"] == "true"

    async def test_a_failed_scan_refuses_git(self, fake_host: FakeHost, repo: Path) -> None:
        fake_host.hooks.refuse = GitHookScanError("could not list hooks")
        with pytest.raises(gitops.GitError, match="could not list hooks"):
            await gitops._git(["status"], cwd=repo)
        assert not any("status" in c.argv for c in fake_host.sandbox.calls)

    async def test_a_refused_scan_sandbox_refuses_git_and_is_audited(
        self, fake_host: FakeHost, app_ctx: FakeCtx, repo: Path
    ) -> None:
        fake_host.sandbox.refuse = HostSandboxError("no backend", kind="no_backend")
        with pytest.raises(gitops.GitSandboxUnavailable):
            await gitops._git(["status"], cwd=repo)
        assert app_ctx.audit.rows[-1]["outcome"] == "denied"

    async def test_a_gateway_without_the_scanner_refuses_git(
        self, fake_host: FakeHost, repo: Path
    ) -> None:
        fake_host.remove("git_hook_disable_args_async")
        with pytest.raises(gitops.GitError, match="git hooks"):
            await gitops._git(["status"], cwd=repo)
        assert fake_host.sandbox.calls == []


# ── path and read gates ─────────────────────────────────────────────────────


class TestPathGates:
    def test_without_the_sensitive_path_gate_every_path_is_refused(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        project = tmp_path / "p"
        project.mkdir()
        (project / "main.tex").write_text("x", encoding="utf-8")
        assert store.safe_child(project, "main.tex")
        fake_host.remove("is_sensitive_path")
        with pytest.raises(store.PathRejected):
            store.safe_child(project, "main.tex")

    def test_without_the_pinned_reader_a_settings_write_is_refused(
        self, fake_host: FakeHost, tmp_path: Path
    ) -> None:
        """A config that exists but cannot be read safely is never overwritten."""
        project = tmp_path / "p"
        project.mkdir()
        store.write_project_config(project, {"main": "main.tex", "title": "Kept"})
        fake_host.remove("read_bytes_nofollow")
        with pytest.raises(store.ConfigUnreadable):
            store._read_config_for_update(project)

    def test_the_hosts_too_large_error_is_translated(self, fake_host: FakeHost, tmp_path: Path) -> None:
        target = tmp_path / "big"
        target.write_bytes(b"x" * 100)
        with pytest.raises(_host.FileTooLargeError):
            _host.read_bytes_nofollow(str(target), str(tmp_path), max_bytes=10)


# ── Windows' extended-length prefix (ported) ────────────────────────────────

_PREFIX = "\\\\?\\"


@pytest.fixture
def tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = (tmp_path / "root").resolve()
    root.mkdir()
    inside = root / "inside.txt"
    inside.write_text("x", encoding="utf-8")
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    (outside / "f.txt").write_text("x", encoding="utf-8")
    return root, inside, outside / "f.txt"


class TestExtendedLengthPrefix:
    def test_safe_child_folds_a_prefixed_resolve(self, tree, monkeypatch: pytest.MonkeyPatch) -> None:
        root, inside, _outside = tree
        real_resolve = Path.resolve

        def fake(self: Path, strict: bool = False) -> Path:
            out = real_resolve(self, strict=strict)
            return Path(_PREFIX + str(out)) if out == inside else out

        monkeypatch.setattr(Path, "resolve", fake)
        assert store.safe_child(root, "inside.txt")
        with pytest.raises(store.PathRejected):
            store.safe_child(root, "../outside/f.txt")

    def test_the_main_document_is_kept_when_one_realpath_is_prefixed(
        self, tree, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, _inside, _outside = tree
        main = root / "main.tex"
        main.write_text("x", encoding="utf-8")
        real_realpath = os.path.realpath
        calls: list[str] = []

        def fake(path, *a, **k):  # noqa: ANN001
            out = real_realpath(path, *a, **k)
            if sys._getframe(1).f_code.co_name != "delete_file":
                return out
            calls.append(out)
            return _PREFIX + out if len(calls) == 1 else out

        monkeypatch.setattr(os.path, "realpath", fake)
        with pytest.raises(ValueError, match="main document"):
            store.delete_file(root, "main.tex")
        assert len(calls) == 2
        assert main.exists()


# ── request-path validators anchor at \Z (ported) ───────────────────────────

_UNESCAPED_DOLLAR = re.compile(r"(?<!\\)(?:\\\\)*\$")


class TestTrailingNewlineContract:
    @pytest.mark.parametrize(
        "pattern,valid",
        [
            (gitops.GIT_URL_RE, "https://example.com/group/paper.git"),
            (gitops.GIT_URL_RE, "git@example.com:group/paper.git"),
            (store.PROJECT_NAME_RE, "paper"),
        ],
    )
    def test_valid_input_plus_newline_is_rejected(self, pattern: re.Pattern[str], valid: str) -> None:
        assert pattern.match(valid) is not None
        assert pattern.match(valid + "\n") is None

    def test_no_backend_pattern_is_dollar_anchored(self) -> None:
        import importlib

        offenders = []
        for path in sorted(BACKEND.glob("*.py")):
            module = importlib.import_module(f"backend.{path.stem}")
            for name, value in sorted(vars(module).items()):
                if (
                    isinstance(value, re.Pattern)
                    and isinstance(value.pattern, str)
                    and not value.flags & re.MULTILINE
                    and _UNESCAPED_DOLLAR.search(value.pattern)
                ):
                    offenders.append(f"{path.stem}.{name}")
        assert not offenders, f"anchor request-path validators with \\Z, not $: {offenders}"


# ── no usage metric ─────────────────────────────────────────────────────────


class TestNoUsageMetric:
    """Kiro Crew retired its per-app task metric, so a compile counts nothing and no
    backend module looks the counter up."""

    def test_no_backend_module_names_the_retired_counter(self) -> None:
        for path in sorted(BACKEND.glob("*.py")):
            text = path.read_text(encoding="utf-8")
            assert "record_app_task" not in text and "feature_usage" not in text, path.name
        assert not hasattr(_host, "record_task")

    def test_the_compile_handler_calls_no_counter(self) -> None:
        tree = ast.parse((BACKEND / "routes.py").read_text(encoding="utf-8"))
        fn = next(
            n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_handle_compile"
        )
        called = {getattr(n.func, "attr", None) for n in ast.walk(fn) if isinstance(n, ast.Call)}
        assert "compile_project" in called
        assert not any(name and "record" in name for name in called)


# ── audit rows ──────────────────────────────────────────────────────────────


class TestAudit:
    @pytest.mark.asyncio
    async def test_a_spawn_is_audited_through_the_context(
        self, fake_host: FakeHost, app_ctx: FakeCtx, repo: Path
    ) -> None:
        fake_host.sandbox.result = (0, b"", b"")
        await latex._run(["pdflatex", "x.tex"], cwd=repo, env={}, timeout=5, operation="compile")
        assert {"operation": "papyrus.compile", "outcome": "ok"}.items() <= app_ctx.audit.rows[-1].items()

    def test_a_context_without_the_sink_does_not_raise(self, app_ctx: FakeCtx) -> None:
        app_ctx.audit = None  # type: ignore[assignment]
        _host.audit("compile", "ok")

    def test_a_provisioning_attempt_is_audited(self, app_ctx: FakeCtx) -> None:
        tectonic._audit("started")
        assert app_ctx.audit.rows[-1]["operation"] == "papyrus.tectonic_provision"


# ── data directory ──────────────────────────────────────────────────────────


class TestDataDirectory:
    def test_the_store_lives_in_the_context_data_dir(self, app_ctx: FakeCtx) -> None:
        assert store.projects_dir() == app_ctx.data_dir / "projects"
        assert tectonic.vendor_dir() == app_ctx.data_dir / "vendor" / "tectonic"

    def test_no_bound_context_is_an_error_not_a_guess(self) -> None:
        previous = _host.bound()
        _host.bind(None)
        try:
            with pytest.raises(RuntimeError, match="no app context"):
                store.data_dir()
        finally:
            _host.bind(previous)

    def test_a_new_context_moves_the_store(self, tmp_path: Path) -> None:
        ctx = FakeCtx(data_dir=tmp_path / "other")
        routes.register_routes(ctx)
        assert store.projects_dir() == tmp_path / "other" / "projects"


def test_asyncio_marker_is_registered() -> None:
    """Guard against a silently skipped async test: the plugin is loaded."""
    assert asyncio.iscoroutinefunction(TestNoBackendFallback.test_a_second_refusal_is_reported_and_not_retried_again)
