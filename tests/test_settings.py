"""Tests for the app-wide settings (``backend/settings.py``) and their routes.

The one setting is which agent opens beside a paper. What must hold:

* the default, and anything the reader cannot trust, is the built-in agent;
* a saved choice reads back, and switching to built-in keeps the saved name;
* only a valid agent name is ever saved, and a refusal writes nothing;
* the agents offered are the names the global agent configs declare, and only
  those names leave the backend;
* a name that is not one of them is refused at save time, and writes nothing;
* the agent the button opens is the custom one only when it is chosen AND still
  installed: an agent removed after it was saved falls back to the built-in one.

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
        assert settings.read_settings() == {"agent": "builtin", "custom_agent": ""}

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            "[1, 2]",
            json.dumps({"agent": "custom"}),
            json.dumps({"agent": "custom", "custom_agent": "../../etc/passwd"}),
            json.dumps({"agent": "custom", "custom_agent": "a*"}),
            json.dumps({"agent": "custom", "custom_agent": "name\n"}),
            json.dumps({"agent": "custom", "custom_agent": 7}),
            json.dumps({"agent": "anything", "custom_agent": "my-writer"}),
        ],
    )
    def test_a_file_it_cannot_trust_reads_as_builtin(self, content: str) -> None:
        _settings_file().write_text(content, encoding="utf-8")
        assert settings.read_settings()["agent"] == "builtin"

    def test_an_oversized_file_reads_as_builtin(self) -> None:
        padding = "x" * settings.SETTINGS_MAX_BYTES
        _settings_file().write_text(
            json.dumps({"agent": "custom", "custom_agent": "my-writer", "pad": padding}),
            encoding="utf-8",
        )
        assert settings.read_settings() == {"agent": "builtin", "custom_agent": ""}

    def test_a_symlinked_file_is_not_followed(self, tmp_path: Path) -> None:
        elsewhere = tmp_path / "elsewhere.json"
        elsewhere.write_text(json.dumps({"agent": "custom", "custom_agent": "x"}), encoding="utf-8")
        try:
            _settings_file().symlink_to(elsewhere)
        except OSError:
            pytest.skip("this platform cannot create a symlink here")
        assert settings.read_settings()["agent"] == "builtin"


class TestWriteSettings:
    def test_a_saved_choice_reads_back(self) -> None:
        settings.write_settings("custom", "my-writer")
        assert settings.read_settings() == {"agent": "custom", "custom_agent": "my-writer"}

    def test_builtin_without_a_name_keeps_the_saved_name(self) -> None:
        settings.write_settings("custom", "my-writer")
        settings.write_settings("builtin", None)
        assert settings.read_settings() == {"agent": "builtin", "custom_agent": "my-writer"}

    @pytest.mark.parametrize(("mode", "name"), [("custom", ""), ("custom", None), ("other", "x"), ("custom", "a b")])
    def test_an_invalid_setting_is_refused_and_writes_nothing(self, mode: str, name: str | None) -> None:
        with pytest.raises(ValueError):
            settings.write_settings(mode, name)
        assert not _settings_file().exists()


# ── installed detection ─────────────────────────────────────────────────────


class TestInstalledAgents:
    def test_the_declared_names_are_listed_sorted_and_once(self, agents: Path) -> None:
        _install(agents, "zeta.json", "zeta")
        _install(agents, "local-Package-my-writer.json", "my-writer")
        _install(agents, "my-writer.json", "my-writer")
        _install(agents, "file-name-is-not-the-name.json", "alpha")
        assert settings.installed_agents() == ["alpha", "my-writer", "zeta"]
        assert settings.agent_installed("alpha") and not settings.agent_installed("file-name-is-not-the-name")

    def test_only_the_name_of_a_config_is_kept(self, agents: Path) -> None:
        _install(agents, "my-writer.json", "my-writer")
        listed = settings.installed_agents()
        assert listed == ["my-writer"] and all(isinstance(n, str) for n in listed)
        payload = settings.settings_payload()
        assert "write well" not in json.dumps(payload) and str(agents) not in json.dumps(payload)

    @pytest.mark.parametrize(
        "config",
        [
            "{",
            "[1]",
            json.dumps({"prompt": "no name"}),
            json.dumps({"name": 7}),
            json.dumps({"name": "../escape"}),
            json.dumps({"name": "two words"}),
            json.dumps({"name": "x" * 65}),
        ],
    )
    def test_a_config_without_a_valid_name_is_left_out(self, agents: Path, config: str) -> None:
        (agents / "bad.json").write_text(config, encoding="utf-8")
        _install(agents, "good.json", "good")
        assert settings.installed_agents() == ["good"]

    def test_a_huge_config_is_skipped(self, agents: Path) -> None:
        (agents / "big.json").write_text(
            json.dumps({"name": "big", "pad": "x" * settings.AGENT_CONFIG_MAX_BYTES}), encoding="utf-8"
        )
        assert settings.installed_agents() == []

    def test_a_symlinked_config_is_not_followed(self, agents: Path, tmp_path: Path) -> None:
        outside = _install(tmp_path, "outside.json", "outside")
        try:
            (agents / "outside.json").symlink_to(outside)
        except OSError:
            pytest.skip("this platform cannot create a symlink here")
        assert settings.installed_agents() == []

    def test_other_files_are_not_read(self, agents: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _install(agents, "a.json", "a")
        (agents / "a.lock").write_text(json.dumps({"name": "lock"}), encoding="utf-8")
        opened: list[str] = []
        real = _host.read_bytes_nofollow

        def _spy(path: str, *args: Any, **kwargs: Any) -> bytes | None:
            opened.append(Path(path).name)
            return real(path, *args, **kwargs)

        monkeypatch.setattr(settings, "read_bytes_nofollow", _spy)
        assert settings.installed_agents() == ["a"]
        assert opened == ["a.json"]

    def test_the_number_of_configs_read_is_capped(self, agents: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "AGENT_CONFIGS_MAX", 2)
        for name in ("a", "b", "c"):
            _install(agents, f"{name}.json", name)
        assert settings.installed_agents() == ["a", "b"]

    def test_no_folder_is_no_agent(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "agents_dir", lambda: tmp_path / "missing")
        assert settings.installed_agents() == []
        assert not settings.agent_installed("my-writer")

    @pytest.mark.parametrize("name", ["", "*", "../my-writer", "a/b", "[ab]"])
    def test_a_name_that_is_not_an_agent_name_is_never_installed(self, agents: Path, name: str) -> None:
        _install(agents, "a.json", "a")
        assert not settings.agent_installed(name)


# ── the routes ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestSettingsRoutes:
    async def test_get_answers_the_builtin_agent_by_default(self, agents: Path) -> None:
        response = await routes._handle_get_settings(_request("GET"))
        assert _json_of(response) == {
            "agent": "builtin",
            "custom_agent": "",
            "custom_agent_installed": False,
            "effective_agent": "",
            "installed_agents": [],
        }

    async def test_get_lists_the_installed_agents(self, agents: Path) -> None:
        _install(agents, "b.json", "beta")
        _install(agents, "a.json", "alpha")
        body = _json_of(await routes._handle_get_settings(_request("GET")))
        assert body["installed_agents"] == ["alpha", "beta"]

    async def test_a_chosen_installed_agent_is_the_effective_one(self, agents: Path) -> None:
        _install(agents, "my-writer.json", "my-writer")
        response = await routes._handle_put_settings(
            _request("PUT", {"agent": "custom", "custom_agent": " my-writer "})
        )
        assert response.status == 200
        body = _json_of(response)
        assert body["effective_agent"] == "my-writer" and body["custom_agent_installed"] is True
        again = _json_of(await routes._handle_get_settings(_request("GET")))
        assert again == body

    @pytest.mark.parametrize("mode", ["custom", "builtin"])
    async def test_an_agent_that_is_not_installed_is_refused_and_writes_nothing(
        self, agents: Path, mode: str
    ) -> None:
        _install(agents, "other.json", "other")
        response = await routes._handle_put_settings(
            _request("PUT", {"agent": mode, "custom_agent": "my-writer"})
        )
        assert response.status == 400
        assert _json_of(response)["code"] == "agent_not_installed"
        assert not _settings_file().exists()

    async def test_custom_with_a_saved_name_that_is_gone_is_refused(self, agents: Path) -> None:
        config = _install(agents, "my-writer.json", "my-writer")
        await routes._handle_put_settings(_request("PUT", {"agent": "custom", "custom_agent": "my-writer"}))
        await routes._handle_put_settings(_request("PUT", {"agent": "builtin"}))
        config.unlink()
        response = await routes._handle_put_settings(_request("PUT", {"agent": "custom"}))
        assert response.status == 400 and _json_of(response)["code"] == "agent_not_installed"
        assert settings.read_settings()["agent"] == "builtin"

    async def test_a_saved_agent_removed_later_falls_back(self, agents: Path) -> None:
        config = _install(agents, "my-writer.json", "my-writer")
        await routes._handle_put_settings(_request("PUT", {"agent": "custom", "custom_agent": "my-writer"}))
        config.unlink()
        body = _json_of(await routes._handle_get_settings(_request("GET")))
        assert body["agent"] == "custom" and body["custom_agent"] == "my-writer"
        assert body["custom_agent_installed"] is False and body["effective_agent"] == ""
        assert body["installed_agents"] == []

    async def test_builtin_is_still_saved_after_the_agent_is_gone(self, agents: Path) -> None:
        config = _install(agents, "my-writer.json", "my-writer")
        await routes._handle_put_settings(_request("PUT", {"agent": "custom", "custom_agent": "my-writer"}))
        config.unlink()
        response = await routes._handle_put_settings(_request("PUT", {"agent": "builtin"}))
        assert response.status == 200
        assert _json_of(response)["agent"] == "builtin"

    async def test_builtin_keeps_the_name_and_opens_no_agent(self, agents: Path) -> None:
        _install(agents, "my-writer.json", "my-writer")
        await routes._handle_put_settings(_request("PUT", {"agent": "custom", "custom_agent": "my-writer"}))
        body = _json_of(await routes._handle_put_settings(_request("PUT", {"agent": "builtin"})))
        assert body["custom_agent"] == "my-writer" and body["effective_agent"] == ""

    @pytest.mark.parametrize(
        ("payload", "code"),
        [
            ({}, "invalid_agent"),
            ({"agent": "papyrus"}, "invalid_agent"),
            ({"agent": 1}, "invalid_agent"),
            ({"agent": "custom", "custom_agent": "../x"}, "invalid_custom_agent"),
            ({"agent": "custom", "custom_agent": None}, "invalid_custom_agent"),
            ({"agent": "custom", "custom_agent": "x" * 65}, "invalid_custom_agent"),
            ({"agent": "custom", "custom_agent": ""}, "custom_agent_required"),
            ({"agent": "custom"}, "custom_agent_required"),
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
        response = await routes._handle_put_settings(_request("PUT", {"agent": "builtin"}))
        assert response.status == 500
        assert _json_of(response)["code"] == "settings_unwritable"
