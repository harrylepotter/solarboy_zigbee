from homeassistant.components.switch import SwitchEntity
from .entity import SolarboyEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([AutomaticControl(entry.runtime_data, "automatic", "Automatic curtailment")])


class AutomaticControl(SolarboyEntity, SwitchEntity):
    @property
    def is_on(self):
        return self.coordinator.mode == "auto"

    async def async_turn_on(self, **kwargs):
        await self.coordinator.set_auto(True)

    async def async_turn_off(self, **kwargs):
        await self.coordinator.set_auto(False)
