from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from .entity import SolarboyEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([SolarboySensor(entry.runtime_data, key, name) for key, name in (
        ("status", "Controller status"), ("route", "Control path"),
        ("proposed", "Proposed limit"), ("applied", "Applied limit"))])


class SolarboySensor(SolarboyEntity, SensorEntity):
    def __init__(self, controller, key, name):
        super().__init__(controller, key, name)
        self.key = key
        if key in {"proposed", "applied"}:
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = "W"
            self._attr_suggested_display_precision = 0

    @property
    def native_value(self):
        return getattr(self.coordinator.data, self.key)

    @property
    def extra_state_attributes(self):
        if self.key != "status":
            return None
        v = self.coordinator.data
        return {"mode": self.coordinator.mode, "feedback": v.power_source,
                "curtailment_enabled": v.curtailing, "feed_in_price": v.price,
                "battery_trial": v.probe, "detail": v.detail, "calculation": v.inputs,
                "proposed_watts": v.proposed}
