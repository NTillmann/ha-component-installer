"""Set up only from the add-on's Supervisor discovery: installing the add-on is the consent."""

from __future__ import annotations

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

KEYS = ("host", "port", "token", "domain")


class ComponentInstallerFlow(ConfigFlow, domain="component_installer"):
    VERSION = 1

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        data = {k: discovery_info.config[k] for k in KEYS}
        await self.async_set_unique_id(discovery_info.slug)
        self._abort_if_unique_id_configured(updates=data)
        return self.async_create_entry(title=f"{data['domain']} installer", data=data)
