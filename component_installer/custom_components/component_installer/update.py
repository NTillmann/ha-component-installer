"""update.<domain>: installed vs latest commit of the branch; install latest or one exact commit."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

SCAN_INTERVAL = timedelta(hours=1)  # each update fetches the branch: hourly, and on homeassistant.update_entity


def label(commit: str | None, dev: bool) -> str | None:
    if commit is None or len(commit) != 40:
        return commit  # None, or "unmanaged" (a tree the add-on did not install)
    return ("dev-" if dev else "") + commit[:12]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    add([Installed(entry)], update_before_add=True)


class Installed(UpdateEntity):
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.SPECIFIC_VERSION

    def __init__(self, entry: ConfigEntry) -> None:
        self._addon = entry.runtime_data
        self._status: dict[str, Any] = {}
        self._attr_name = self._attr_title = self._addon.domain
        self._attr_unique_id = f"{entry.unique_id}_{self._addon.domain}"

    async def async_added_to_hass(self) -> None:
        self._addon.listeners.append(self.async_write_ha_state)
        self.async_on_remove(lambda: self._addon.listeners.remove(self.async_write_ha_state))

    async def async_update(self) -> None:
        try:
            self._status = await self._addon.call("POST", "/check")
            self._attr_available = True
        except HomeAssistantError:
            self._attr_available = False

    @property
    def installed_version(self) -> str | None:
        return label(self._status.get("installed"), self._status.get("dev", False))

    @property
    def latest_version(self) -> str | None:
        return label(self._status.get("latest"), False)

    @property
    def release_summary(self) -> str | None:
        return self._status.get("latest_subject")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        s = self._status
        return {"deploy_public_key": s.get("public_key"), "installed_commit": s.get("installed"),
                "latest_commit": s.get("latest"), "loaded_commit": self._addon.loaded.get("commit"),
                "check_error": s.get("check_error"), "last_result": s.get("last_result")}

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        return latest_version != installed_version  # commits have no order; any other commit is an update

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """The add-on stages the commit and answers; it then swaps it in and restarts Core itself."""
        await self._addon.call("POST", "/install", {"version": version})
