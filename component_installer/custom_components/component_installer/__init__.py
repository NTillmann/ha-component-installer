"""Companion of the Component installer add-on: an update entity for the one integration the add-on
installs, and the report, after each Core start, of which commit of that integration Core loaded."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from aiohttp import ClientError, ClientTimeout

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.loader import async_get_integration

LOGGER = logging.getLogger(__name__)


def process_start(proc: Path = Path("/proc")) -> float | None:
    """Wall time at which this process started: host boot time (`btime`) plus the process's start in clock ticks
    after boot (/proc/self/stat field 22). Off Linux (tests) the import time stands in; on Linux an unreadable
    /proc gives None, which the app never accepts (an install then restores: fail closed)."""
    try:
        ticks = int((proc / "self/stat").read_text().rsplit(")", 1)[1].split()[19])
        btime = next(int(line.split()[1]) for line in (proc / "stat").read_text().splitlines()
                     if line.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None if sys.platform == "linux" else time.time()


# When this Core process started. The app counts only reports of a Core process started after it asked for the
# restart (one host clock), so no report of the process that ran before can verify or fail an install.
STARTED = process_start()
FAILED = {ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY, ConfigEntryState.MIGRATION_ERROR,
          ConfigEntryState.FAILED_UNLOAD, ConfigEntryState.SETUP_IN_PROGRESS}


class AddOn:
    """The add-on's HTTP API on Supervisor's internal network (host, port and token from its discovery)."""

    def __init__(self, hass: HomeAssistant, data: dict) -> None:
        self._session = async_get_clientsession(hass)
        self._url = f"http://{data['host']}:{data['port']}"
        self._headers = {"Authorization": f"Bearer {data['token']}"}
        self.domain: str = data["domain"]
        self.loaded: dict = {}  # this Core's load report of the domain
        self.listeners: list = []  # called when it changes

    async def call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            async with self._session.request(method, self._url + path, json=body, headers=self._headers,
                                             timeout=ClientTimeout(total=300)) as response:
                data = await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"Component installer add-on unreachable: {err!r}") from err
        if response.status >= 400:
            raise HomeAssistantError(f"Component installer: {data.get('error', response.status)}")
        return data


async def loaded(hass: HomeAssistant, domain: str) -> dict:
    """Which commit of `domain` this Core imported (its INSTALLED_COMMIT) and whether its entries set up."""
    try:
        module = await (await async_get_integration(hass, domain)).async_get_component()
    except Exception as err:  # noqa: BLE001  (any import failure is the answer)
        return {"domain": domain, "started": STARTED, "ok": False, "commit": None,
                "detail": f"import failed: {err!r}"[:500]}
    for _ in range(120):  # entries still setting up when Core started
        states = [e.state for e in hass.config_entries.async_entries(domain)]
        if ConfigEntryState.SETUP_IN_PROGRESS not in states:
            break
        await asyncio.sleep(1)
    bad = sorted(s.value for s in states if s in FAILED)
    return {"domain": domain, "started": STARTED, "ok": not bad, "commit": getattr(module, "INSTALLED_COMMIT", None),
            "detail": f"entries: {bad}" if bad else f"{len(states)} entries set up"}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    entry.runtime_data = addon = AddOn(hass, dict(entry.data))
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.UPDATE])

    async def report(_: HomeAssistant) -> None:
        addon.loaded = await loaded(hass, addon.domain)
        for listener in addon.listeners:
            listener()
        try:
            await addon.call("POST", "/report", addon.loaded)
        except HomeAssistantError as err:
            LOGGER.warning("load report not delivered: %s", err)

    entry.async_on_unload(async_at_started(hass, report))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, [Platform.UPDATE])
