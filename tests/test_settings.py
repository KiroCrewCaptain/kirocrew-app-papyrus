"""Tests for the app-wide settings (``backend/settings.py``) and their routes.

The one setting is which agent the Co-author button opens. What must hold:

* the default, and anything the reader cannot trust, is the built-in agent;
* a saved choice reads back, and switching to built-in keeps the saved name;
* only a valid agent name is ever saved, and a refusal writes nothing;
* "installed" means a global agent config declares that exact name, and only
  files named for that agent are opened;
* the agent the button opens is the custom one only when it is chosen AND
  installed.

No test reads the real home: ``settings.agents_dir`` points at a temporary folder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from backend import _host, routes, settings, store


@pytest.fixture()
def agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "agents"
    folder.mkdir()
    monkeypatch.setattr(settings, "agents_dir", lambda: folder)
    return folder


def _install(folder: Path, file_name: str, name: str) -> Path:
    path = folder / file_name
    path.write_text(json.dumps({"name": name, "prompt": "write well"}), encoding="utf-8")
    return path


def _request(method: str, body: dict[str, Any] | None = None) -> web.Request:
    request = make_mocked_request(method, f"{routes.API_BASE}/settings")
    request.json = mock.AsyncMock(return_value=body if body is not None else {})  # type: ignore[method-assign]
    return request


def _json_of(response: web.StreamResponse) -> dict[str, Any]:
    assert isinstance(response, web.Response)
    assert isinstance(response.body, (bytes, bytearray))
    return json.loads(response.body)


def _settings_file() -> Path:
    return store.data_dir() / settings.SETTINGS_FILENAME


# ── reading and writing ─────────────────────────────────────────────────────


class TestReadSettings:
    def test_no_file_is_the_builtin_agent(self) -> None:
        assert settings.read_settings() == {"coauthor_agent": "builtin", "custom_agent": ""}

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            "[1, 2]",
            json.dumps({"coauthor_agent": "custom"}),
            json.dumps({"coauthor_agent": "custom", "custom_agent": "../../etc/passwd"}),
            json.dumps({"coauthor_agent": "custom", "custom_agent": "a*"}),
            json.dumps({"coauthor_agent": "custom", "custom_agent": "name\n"}),
            json.dumps({"coauthor_agent": "custom", "custom_agent": 7}),
            json.dumps({"coauthor_agent": "anything", "custom_agent": "my-writer"}),
        ],
    )
    def test_a_file_it_cannot_trust_reads_as_builtin(self, content: str) -> None:
        _settings_file().write_text(content, encoding="utf-8")
        assert settings.read_settings()["coauthor_agent"] == "builtin"

    def test_an_oversized_file_reads_as_builtin(self) -> None:
        padding = "x" * settings.SETTINGS_MAX_BYTES
        _settings_file().write_text(
            json.dumps({"coauthor_agent": "custom", "custom_agent": "my-writer", "pad": padding}),
            encoding="utf-8",
        )
        assert settings.read_settings() == {"coauthor_agent": "builtin", "custom_agent": ""}

    def test_a_symlinked_file_is_not_followed(self, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere.json"
        elsewhere.write_text(json.dumps({"coauthor_agent": "custom", "custom_agent": "x"}), encoding="utf-8")
        try:
            _settings_file().symlink_to(elsewhere)
        except OSError:
            pytest.skip("this platform cannot create a symlink here")
        assert settings.read_settings()["coauthor_agent"] == "builtin"


class TestWriteSettings:
    def test_a_saved_choice_reads_back(self) -> None:
        settings.write_settings("custom", "my-writer")
        assert settings.read_settings() == {"coauthor_agent": "custom", "custom_agent": "my-writer"}

    def test_builtin_without_a_name_keeps_the_saved_name(self) -> None:
        settings.write_settings("custom", "my-writer")
        settings.write_settings("builtin", None)
        assert settings.read_settings() == {"coauthor_agent": "builtin", "custom_agent": "my-writer"}

    @pytest.mark.parametrize(("mode", "name"), [("custom", ""), ("custom", None), ("other", "x"), ("custom", "a b")])
    def test_an_invalid_setting_is_refused_and_writes_nothing(self, mode: str, name: str | None) -> None:
        with pytest.raises(ValueError):
            settings.write_settings(mode, name)
        assert not _settings_file().exists()


# ── installed detection ─────────────────────────────────────────────────────


class TestAgentInstalled:
    def test_a_config_named_for_the_agent_counts(self, agents: Path) -> None:
        _install(agents, "my-writer.json", "my-writer")
        assert settings.agent_installed("my-writer")

    def test_an_installer_prefixed_file_counts(self, agents: Path) -> None:
        _install(agents, "local-Package-my-writer.json", "my-writer")
        assert settings.agent_installed("my-writer")

    def test_the_declared_name_must_match(self, agents: Path) -> None:
        _install(agents, "my-writer.json", "someone-else")
        assert not settings.agent_installed("my-writer")

    def test_other_agents_files_are_never_opened(self, agents: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _install(agents, "unrelated.json", "my-writer")
        _install(agents, "my-writer-old.json", "my-writer")
        opened: list[str] = []
        real = _host.read_bytes_nofollow

        def _spy(path: str, *args: Any, **kwargs: Any) -> bytes | None:
            opened.append(Path(path).name)
            return real(path, *args, **kwargs)

        monkeypatch.setattr(settings, "read_bytes_nofollow", _spy)
        assert not settings.agent_installed("my-writer")
        assert opened == []

    def test_no_folder_is_not_installed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "agents_dir", lambda: tmp_path / "missing")
        assert not settings.agent_installed("my-writer")

    def test_a_corrupt_or_huge_config_is_skipped(self, agents: Path) -> None:
        (agents / "my-writer.json").write_text("{", encoding="utf-8")
        (agents / "a-my-writer.json").write_text(
            json.dumps({"name": "my-writer", "pad": "x" * settings.AGENT_CONFIG_MAX_BYTES}), encoding="utf-8"
        )
        assert not settings.agent_installed("my-writer")

    @pytest.mark.parametrize("name", ["", "*", "../my-writer", "a/b", "[ab]"])
    def test_a_name_that_is_not_an_agent_name_is_never_looked_up(self, agents: Path, name: str) -> None:
        _install(agents, "a.json", "a")
        assert not settings.agent_installed(name)


# ── the routes ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestSettingsRoutes:
    async def test_get_answers_the_builtin_agent_by_default(self, agents: Path) -> None:
        response = await routes._handle_get_settings(_request("GET"))
        assert _json_of(response) == {
            "coauthor_agent": "builtin",
            "custom_agent": "",
            "custom_agent_installed": False,
            "effective_agent": "",
        }

    async def test_a_chosen_installed_agent_is_the_effective_one(self, agents: Path) -> None:
        _install(agents, "my-writer.json", "my-writer")
        response = await routes._handle_put_settings(
            _request("PUT", {"coauthor_agent": "custom", "custom_agent": " my-writer "})
        )
        assert response.status == 200
        body = _json_of(response)
        assert body["effective_agent"] == "my-writer" and body["custom_agent_installed"] is True
        again = _json_of(await routes._handle_get_settings(_request("GET")))
        assert again == body

    async def test_a_chosen_agent_that_is_not_installed_falls_back(self, agents: Path) -> None:
        response = await routes._handle_put_settings(
            _request("PUT", {"coauthor_agent": "custom", "custom_agent": "my-writer"})
        )
        body = _json_of(response)
        assert body["coauthor_agent"] == "custom" and body["custom_agent"] == "my-writer"
        assert body["custom_agent_installed"] is False and body["effective_agent"] == ""

    async def test_builtin_keeps_the_name_and_opens_no_agent(self, agents: Path) -> None:
        _install(agents, "my-writer.json", "my-writer")
        await routes._handle_put_settings(_request("PUT", {"coauthor_agent": "custom", "custom_agent": "my-writer"}))
        body = _json_of(await routes._handle_put_settings(_request("PUT", {"coauthor_agent": "builtin"})))
        assert body["custom_agent"] == "my-writer" and body["effective_agent"] == ""

    @pytest.mark.parametrize(
        ("payload", "code"),
        [
            ({}, "invalid_coauthor_agent"),
            ({"coauthor_agent": "papyrus"}, "invalid_coauthor_agent"),
            ({"coauthor_agent": 1}, "invalid_coauthor_agent"),
            ({"coauthor_agent": "custom", "custom_agent": "../x"}, "invalid_custom_agent"),
            ({"coauthor_agent": "custom", "custom_agent": None}, "invalid_custom_agent"),
            ({"coauthor_agent": "custom", "custom_agent": "x" * 65}, "invalid_custom_agent"),
            ({"coauthor_agent": "custom", "custom_agent": ""}, "custom_agent_required"),
            ({"coauthor_agent": "custom"}, "custom_agent_required"),
        ],
    )
    async def test_a_bad_request_is_a_400_and_writes_nothing(
        self, agents: Path, payload: dict[str, Any], code: str
    ) -> None:
        response = await routes._handle_put_settings(_request("PUT", payload))
        assert response.status == 400
        assert _json_of(response)["code"] == code
        assert not _settings_file().exists()

    async def test_an_unwritable_file_is_a_500(self, agents: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _refuse(*_args: Any, **_kwargs: Any) -> None:
            raise PermissionError("read-only")

        monkeypatch.setattr(settings, "atomic_write", _refuse)
        response = await routes._handle_put_settings(_request("PUT", {"coauthor_agent": "builtin"}))
        assert response.status == 500
        assert _json_of(response)["code"] == "settings_unwritable"
