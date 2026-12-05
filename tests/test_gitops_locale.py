"""Papyrus reads git's own messages, so git must print them in English.

``commit`` reads "nothing to commit" and ``pull`` reads "CONFLICT" out of git's
output to tell a clean tree and a rebase conflict from a failure. Git translates
those messages into the user's language. The real-git tests below run Papyrus's
own ``commit``, ``push``, ``pull`` and ``status`` on a German desktop, and skip
where git has no German catalog or the locale is not installed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from backend import gitops


def _raw_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Git as the person's own terminal runs it: this process's environment, unpinned."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )


_GERMAN_SETUPS = {
    # The German locale itself.
    "de-locale": {"LC_ALL": "de_DE.UTF-8", "LANG": "de_DE.UTF-8"},
    # Desktop sessions also set LANGUAGE, which gettext honours under every locale but
    # C and POSIX. It needs only git's German catalog, not an installed de_DE locale.
    "de-language": {"LC_ALL": "C.UTF-8", "LANG": "C.UTF-8", "LANGUAGE": "de"},
}


@pytest.fixture(params=sorted(_GERMAN_SETUPS))
def german_desktop(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A German desktop, with the host's git configuration held away."""
    if not shutil.which("git"):  # pragma: no cover - git is present on CI
        pytest.skip("git is not installed")
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    monkeypatch.delenv("LANGUAGE", raising=False)
    for key, value in {
        **_GERMAN_SETUPS[request.param],
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }.items():
        monkeypatch.setenv(key, value)
    probe = tmp_path / "probe"
    probe.mkdir()
    _raw_git(probe, "init", "-q", ".")
    _raw_git(probe, "commit", "-q", "--allow-empty", "-m", "i")
    clean = subprocess.run(
        ["git", "commit", "-m", "x"],
        cwd=probe,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if "nothing to commit" in clean.stdout.lower():
        pytest.skip(f"git prints English under {request.param} here (no catalog or locale)")


def _paper_with_origin(tmp_path: Path, name: str = "paper") -> tuple[Path, Path]:
    """A bare origin and a clone of it holding one pushed commit."""
    origin = tmp_path / "origin.git"
    if not origin.exists():
        _raw_git(tmp_path, "init", "-q", "--bare", str(origin))
    paper = tmp_path / name
    _raw_git(tmp_path, "clone", "-q", str(origin), str(paper))
    return origin, paper


@pytest.mark.asyncio
async def test_the_pin_reaches_the_spawned_child(
    fake_host, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "paper"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    fake_host.sandbox.result = (0, b"", b"")
    await gitops._git(["status"], cwd=repo)
    env = next(c.kwargs["env"] for c in fake_host.sandbox.calls if "status" in c.argv)
    assert env["LC_ALL"] == "C"


@pytest.mark.asyncio
async def test_commit_and_push_on_a_clean_paper_pushes(
    tmp_path: Path, german_desktop: None
) -> None:
    origin, paper = _paper_with_origin(tmp_path)
    (paper / "main.tex").write_text("one\n", encoding="utf-8")
    _raw_git(paper, "add", "-A")
    _raw_git(paper, "commit", "-q", "-m", "not pushed yet")
    _raw_git(paper, "push", "-q", "-u", "origin", "HEAD")
    _raw_git(paper, "commit", "-q", "--allow-empty", "-m", "committed, never pushed")

    assert await gitops.commit(paper, "again") == "nothing to commit"
    await gitops.push(paper)
    head = _raw_git(paper, "rev-parse", "HEAD").stdout
    assert _raw_git(origin, "rev-parse", "HEAD").stdout == head


@pytest.mark.asyncio
async def test_a_rebase_conflict_is_aborted_and_reported(
    tmp_path: Path, german_desktop: None
) -> None:
    _origin, first = _paper_with_origin(tmp_path, "first")
    (first / "main.tex").write_text("one\n", encoding="utf-8")
    _raw_git(first, "add", "-A")
    _raw_git(first, "commit", "-q", "-m", "base")
    _raw_git(first, "push", "-q", "-u", "origin", "HEAD")
    _origin, second = _paper_with_origin(tmp_path, "second")
    (second / "main.tex").write_text("remote\n", encoding="utf-8")
    _raw_git(second, "commit", "-q", "-am", "remote")
    _raw_git(second, "push", "-q")
    (first / "main.tex").write_text("local\n", encoding="utf-8")
    _raw_git(first, "commit", "-q", "-am", "local")

    with pytest.raises(gitops.GitConflict):
        await gitops.pull(first)
    assert not (first / ".git" / "rebase-merge").exists()
    assert not (first / ".git" / "rebase-apply").exists()
    assert (first / "main.tex").read_text(encoding="utf-8") == "local\n"


@pytest.mark.asyncio
async def test_non_ascii_file_names_come_through_as_before(
    tmp_path: Path, german_desktop: None
) -> None:
    _origin, paper = _paper_with_origin(tmp_path)
    (paper / "Über.tex").write_text("x\n", encoding="utf-8")
    (paper / "ñandú.tex").write_text("x\n", encoding="utf-8")
    for quote_path in ("true", "false"):
        _raw_git(paper, "config", "core.quotePath", quote_path)
        unpinned = _raw_git(paper, "status", "--porcelain").stdout.splitlines()
        assert (await gitops.status(paper)).changes == unpinned
