"""The companion integration against a mocked add-on API."""

import types

import pytest
from homeassistant.config_entries import SOURCE_HASSIO, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.setup import async_setup_component

from custom_components.component_installer import loaded
from custom_components.component_installer.update import label
from pytest_homeassistant.common import MockConfigEntry

URL = "http://abcd1234-component-installer:8099"
DATA = {"host": "abcd1234-component-installer", "port": 8099, "token": "t0ken", "domain": "demo"}
HEAD, DEV = "1" * 40, "2" * 40


def status(installed=HEAD, dev=False, **extra):
    return {"domain": "demo", "installed": installed, "dev": dev, "latest": HEAD, "latest_subject": "Fix it",
            "check_error": None, "last_result": None, "public_key": "ssh-ed25519 AAAA installer", "busy": False,
            **extra}


async def setup(hass: HomeAssistant, aioclient_mock, answer) -> MockConfigEntry:
    aioclient_mock.post(f"{URL}/check", json=answer)
    aioclient_mock.post(f"{URL}/report", json={})
    entry = MockConfigEntry(domain="component_installer", unique_id="abcd1234_component_installer", data=DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def calls(aioclient_mock, path):
    return [c[2] for c in aioclient_mock.mock_calls if str(c[1]).endswith(path)]


async def test_discovery_creates_the_entry(hass, custom):
    info = HassioServiceInfo(config={**DATA, "addon": "Component installer"}, name="Component installer",
                             slug="abcd1234_component_installer", uuid="x")
    result = await hass.config_entries.flow.async_init("component_installer", context={"source": SOURCE_HASSIO},
                                                       data=info)
    assert result["type"] == "create_entry" and result["data"] == DATA  # the add-on name is not stored
    again = await hass.config_entries.flow.async_init("component_installer", context={"source": SOURCE_HASSIO},
                                                      data=info)
    assert again["type"] == "abort" and again["reason"] == "already_configured"


async def test_update_entity_shows_versions_and_key(hass, custom, aioclient_mock):
    await setup(hass, aioclient_mock, status())
    state = hass.states.get("update.demo")
    assert state.state == "off"
    assert state.attributes["installed_version"] == HEAD[:12] == state.attributes["latest_version"]
    assert state.attributes["deploy_public_key"] == "ssh-ed25519 AAAA installer"
    assert state.attributes["release_summary"] == "Fix it"
    assert "t0ken" not in str(state.attributes)
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == "Bearer t0ken"


async def test_dev_install_shows_an_update_and_check_now(hass, custom, aioclient_mock):
    await setup(hass, aioclient_mock, status(installed=DEV, dev=True))
    state = hass.states.get("update.demo")
    assert state.state == "on" and state.attributes["installed_version"] == "dev-" + DEV[:12]
    before = len(calls(aioclient_mock, "/check"))
    await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call("homeassistant", "update_entity", {"entity_id": "update.demo"}, blocking=True)
    assert len(calls(aioclient_mock, "/check")) == before + 1


async def test_install_latest_and_a_version(hass, custom, aioclient_mock):
    await setup(hass, aioclient_mock, status(installed=DEV, dev=True))
    aioclient_mock.post(f"{URL}/install", json={"commit": HEAD, "dev": False}, status=202)
    await hass.services.async_call("update", "install", {"entity_id": "update.demo"}, blocking=True)
    await hass.services.async_call("update", "install", {"entity_id": "update.demo", "version": DEV}, blocking=True)
    assert calls(aioclient_mock, "/install") == [{"version": None}, {"version": DEV}]


async def test_install_refusal_is_an_error(hass, custom, aioclient_mock):
    await setup(hass, aioclient_mock, status(installed=DEV, dev=True))
    aioclient_mock.post(f"{URL}/install", json={"error": "unknown commit abcdef1"}, status=409)
    with pytest.raises(HomeAssistantError, match="unknown commit"):
        await hass.services.async_call("update", "install", {"entity_id": "update.demo", "version": "abcdef1"},
                                       blocking=True)


async def test_unreachable_addon_makes_the_entity_unavailable(hass, custom, aioclient_mock):
    aioclient_mock.post(f"{URL}/check", exc=TimeoutError())
    aioclient_mock.post(f"{URL}/report", exc=TimeoutError())
    entry = MockConfigEntry(domain="component_installer", unique_id="u", data=DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("update.demo").state == "unavailable"
    assert entry.state is ConfigEntryState.LOADED


def fake_integration(monkeypatch, module):
    class Integration:
        async def async_get_component(self):
            return module

    async def get(hass, domain):
        return Integration()

    monkeypatch.setattr("custom_components.component_installer.async_get_integration", get)


async def test_load_report_after_start(hass, custom, aioclient_mock, monkeypatch):
    module = types.ModuleType("demo")
    module.INSTALLED_COMMIT = HEAD
    fake_integration(monkeypatch, module)
    await setup(hass, aioclient_mock, status())
    from custom_components.component_installer import STARTED

    assert calls(aioclient_mock, "/report") == [{"domain": "demo", "started": STARTED, "ok": True, "commit": HEAD,
                                                 "detail": "0 entries set up"}]
    assert hass.states.get("update.demo").attributes["loaded_commit"] == HEAD


async def test_loaded_reports_failures(hass, custom, monkeypatch):
    report = await loaded(hass, "no_such_domain")
    assert report["ok"] is False and report["commit"] is None and "import failed" in report["detail"]
    fake_integration(monkeypatch, types.ModuleType("demo"))
    MockConfigEntry(domain="demo", state=ConfigEntryState.SETUP_ERROR).add_to_hass(hass)
    report = await loaded(hass, "demo")
    assert report["ok"] is False and report["commit"] is None and report["detail"] == "entries: ['setup_error']"


def test_label():
    assert label(None, False) is None and label("unmanaged", False) == "unmanaged"
    assert label(HEAD, True) == "dev-" + HEAD[:12]


def test_process_start_is_the_process_birth_not_the_import(tmp_path):
    """Astra 85: the epoch is when the Core process started, however late it first imported the companion."""
    import os

    from custom_components.component_installer import process_start

    (tmp_path / "self").mkdir()
    fields = ["S"] + ["0"] * 18 + [str(500 * os.sysconf("SC_CLK_TCK"))] + ["0"] * 10
    (tmp_path / "self/stat").write_text("4242 (python3 (core)) " + " ".join(fields) + "\n")
    (tmp_path / "stat").write_text("cpu  1 2 3\nbtime 1765700000\nprocesses 9\n")
    assert process_start(tmp_path) == 1765700000 + 500
    import sys
    from unittest import mock

    with mock.patch.object(sys, "platform", "darwin"):  # off Linux (tests): the import time stands in
        assert abs(process_start(tmp_path / "missing") - __import__("time").time()) < 5
    with mock.patch.object(sys, "platform", "linux"):
        assert process_start(tmp_path / "missing") is None  # on Linux: fail closed
