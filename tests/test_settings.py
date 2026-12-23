"""Tests for the app-wide settings (``backend/settings.py``) and their routes.

The one setting is which agent opens beside a paper. What must hold:

* the default, and anything the reader cannot trust, is the built-in agent;
* a saved choice reads back, and switching to built-in keeps the saved name;
* only a valid agent name is ever saved, and a refusal writes nothing;
* the agents offered are the templates in the gateway's own agent list, and only
  their names leave the backend;
* a name that is not one of them is refused at save time, and writes nothing;
* the agent the button opens is the custom one only when it is chosen AND still
  installed: an agent removed after it was saved falls back to the built-in one.

The gateway's list is :class:`tests.fakehost.FakeRoster`.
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
from fakehost import FakeCtx, FakeRoster


@pytest.fixture()
def agents(app_ctx: FakeCtx) -> FakeRoster:
    roster = FakeRoster()
    app_ctx.sdk_level = _host.AGENT_CHOICE_SDK_LEVEL
    app_ctx.agent_roster = roster  # type: ignore[attr-defined]
    return roster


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


# ── the agents offered ──────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestOfferedAgents:
    async def _offered(self) -> list[str]:
        return _json_of(await routes._handle_get_settings(_request("GET")))["installed_agents"]

    async def test_the_names_are_listed_sorted_and_once(self, agents: FakeRoster) -> None:
        for name in ("zeta", "my-writer", "my-writer", "alpha"):
            agents.install(name)
        assert await self._offered() == ["alpha", "my-writer", "zeta"]

    async def test_a_bot_and_a_markdown_only_agent_are_left_out(self, agents: FakeRoster) -> None:
        agents.install("a-bot", selection_kind="member")
        agents.install("notes", markdown_only=True)
        agents.install("good")
        assert await self._offered() == ["good"]

    @pytest.mark.parametrize("name", [7, "../escape", "two words", "x" * 65, "", "*"])
    async def test_a_name_this_app_cannot_save_is_left_out(self, agents: FakeRoster, name: Any) -> None:
        agents.install(name)
        agents.install("good")
        assert await self._offered() == ["good"]

    async def test_only_the_name_of_an_agent_is_kept(self, agents: FakeRoster) -> None:
        agents.install("my-writer", description="write well")
        response = await routes._handle_get_settings(_request("GET"))
        assert "write well" not in json.dumps(_json_of(response))

    async def test_a_compressed_list_is_read(self, agents: FakeRoster) -> None:
        agents.install("my-writer")
        agents.compress = True
        assert await self._offered() == ["my-writer"]

    @pytest.mark.parametrize("payload", [None, {"agent": "builtin"}])
    async def test_a_list_that_cannot_be_read_is_a_503_and_writes_nothing(
        self, agents: FakeRoster, payload: dict[str, Any] | None
    ) -> None:
        agents.status = 503
        if payload is None:
            response = await routes._handle_get_settings(_request("GET"))
        else:
            response = await routes._handle_put_settings(_request("PUT", payload))
        assert response.status == 503
        assert _json_of(response)["code"] == "agents_unavailable"
        assert not _settings_file().exists()

    async def test_an_older_host_offers_no_choice(self, agents: FakeRoster, app_ctx: FakeCtx) -> None:
        agents.install("my-writer")
        settings.write_settings("custom", "my-writer")
        app_ctx.sdk_level = _host.AGENT_CHOICE_SDK_LEVEL - 1
        body = _json_of(await routes._handle_get_settings(_request("GET")))
        assert body["agent_choice"] is False
        assert body["installed_agents"] == [] and body["effective_agent"] == ""
        assert agents.calls == 0


# ── the routes ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestSettingsRoutes:
    async def test_get_answers_the_builtin_agent_by_default(self, agents: FakeRoster) -> None:
        response = await routes._handle_get_settings(_request("GET"))
        assert _json_of(response) == {
            "agent": "builtin",
            "custom_agent": "",
            "custom_agent_installed": False,
            "effective_agent": "",
            "installed_agents": [],
            "agent_choice": True,
        }

    async def test_get_lists_the_installed_agents(self, agents: FakeRoster) -> None:
        agents.install("beta")
        agents.install("alpha")
        body = _json_of(await routes._handle_get_settings(_request("GET")))
        assert body["installed_agents"] == ["alpha", "beta"]

    async def test_a_chosen_installed_agent_is_the_effective_one(self, agents: FakeRoster) -> None:
        agents.install("my-writer")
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
        self, agents: FakeRoster, mode: str
    ) -> None:
        agents.install("other")
        response = await routes._handle_put_settings(
            _request("PUT", {"agent": mode, "custom_agent": "my-writer"})
        )
        assert response.status == 400
        assert _json_of(response)["code"] == "agent_not_installed"
        assert not _settings_file().exists()

    async def test_custom_with_a_saved_name_that_is_gone_is_refused(self, agents: FakeRoster) -> None:
        agents.install("my-writer")
        await routes._handle_put_settings(_request("PUT", {"agent": "custom", "custom_agent": "my-writer"}))
        await routes._handle_put_settings(_request("PUT", {"agent": "builtin"}))
        agents.remove("my-writer")
        response = await routes._handle_put_settings(_request("PUT", {"agent": "custom"}))
        assert response.status == 400 and _json_of(response)["code"] == "agent_not_installed"
        assert settings.read_settings()["agent"] == "builtin"

    async def test_a_saved_agent_removed_later_falls_back(self, agents: FakeRoster) -> None:
        agents.install("my-writer")
        await routes._handle_put_settings(_request("PUT", {"agent": "custom", "custom_agent": "my-writer"}))
        agents.remove("my-writer")
        body = _json_of(await routes._handle_get_settings(_request("GET")))
        assert body["agent"] == "custom" and body["custom_agent"] == "my-writer"
        assert body["custom_agent_installed"] is False and body["effective_agent"] == ""
        assert body["installed_agents"] == []

    async def test_builtin_is_still_saved_after_the_agent_is_gone(self, agents: FakeRoster) -> None:
        agents.install("my-writer")
        await routes._handle_put_settings(_request("PUT", {"agent": "custom", "custom_agent": "my-writer"}))
        agents.remove("my-writer")
        response = await routes._handle_put_settings(_request("PUT", {"agent": "builtin"}))
        assert response.status == 200
        assert _json_of(response)["agent"] == "builtin"

    async def test_builtin_keeps_the_name_and_opens_no_agent(self, agents: FakeRoster) -> None:
        agents.install("my-writer")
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
        self, agents: FakeRoster, payload: dict[str, Any], code: str
    ) -> None:
        response = await routes._handle_put_settings(_request("PUT", payload))
        assert response.status == 400
        assert _json_of(response)["code"] == code
        assert not _settings_file().exists()

    async def test_an_unwritable_file_is_a_500(self, agents: FakeRoster, monkeypatch: pytest.MonkeyPatch) -> None:
        def _refuse(*_args: Any, **_kwargs: Any) -> None:
            raise PermissionError("read-only")

        monkeypatch.setattr(settings, "atomic_write", _refuse)
        response = await routes._handle_put_settings(_request("PUT", {"agent": "builtin"}))
        assert response.status == 500
        assert _json_of(response)["code"] == "settings_unwritable"
