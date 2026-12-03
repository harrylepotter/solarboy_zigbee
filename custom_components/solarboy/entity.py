from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from .const import DOMAIN


class SolarboyEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, controller, key, name):
        super().__init__(controller)
        self._attr_name = name
        self._attr_unique_id = f"{controller.entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, controller.entry.entry_id)},
                                            name="Solarboy", manufacturer="Solarboy", model="HA controller")
