"""Home Assistant controller for the Solarboy Envoy bridge."""
from homeassistant.const import Platform
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .controller import Controller

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = (Platform.SENSOR, Platform.SWITCH)


async def async_setup_entry(hass, entry):
    controller = Controller(hass, entry)
    entry.runtime_data = controller
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    controller.start()
    await controller.tick()
    return True


async def async_unload_entry(hass, entry):
    controller = entry.runtime_data
    async with controller.lock:
        controller.stopped = True
        unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        controller.stopped = unloaded
        return unloaded
