"""Select the ZHA bridge, Envoy entry and local tariff/battery sensors."""
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector
from zigpy.types import EUI64

from .const import BRIDGE, DOMAIN, ENVOY


class SolarboyFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        envoys = {e.entry_id: e.title for e in self.hass.config_entries.async_entries("enphase_envoy")}
        errors = {}
        if user_input is not None:
            try:
                ieee = EUI64.convert(user_input[BRIDGE])
                if len(ieee) != 8:
                    raise ValueError
            except (ValueError, TypeError, AssertionError):
                errors[BRIDGE] = "invalid_ieee"
            if not errors:
                return self.async_create_entry(title="Solarboy", data={**user_input, BRIDGE: str(ieee)})
        if not envoys:
            return self.async_abort(reason="no_envoy")
        schema = {vol.Required(BRIDGE): str,
                  vol.Required(ENVOY, default=next(iter(envoys))): vol.In(envoys)}
        for key in ("price", "soc", "battery", "load"):
            schema[vol.Required(key)] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor"))
        return self.async_show_form(step_id="user", data_schema=vol.Schema(schema), errors=errors)
