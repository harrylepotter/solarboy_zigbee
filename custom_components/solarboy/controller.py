"""Run Solarboy on HA's event loop with one outstanding Envoy command."""
import asyncio
from dataclasses import dataclass, replace
from datetime import timedelta
import logging
from math import isfinite
from time import monotonic

from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import BRIDGE, DOMAIN, ENVOY, MODE
from .policy import Decision, Probe, calculate, limiting
from .transport import Lan, LinkError, Zigbee

_LOGGER = logging.getLogger(__name__)
# The C6 may still be completing the POST and its verification GETs after a lost reply.
SETTLE = 45


@dataclass(frozen=True)
class View:
    status: str = "Starting"
    route: str | None = None
    power_source: str | None = None
    proposed: int | None = None
    applied: float | None = None
    curtailing: bool | None = None
    price: float | None = None
    probe: str = "idle"
    detail: str | None = None
    inputs: dict | None = None


@dataclass(frozen=True)
class Pending:
    decision: Decision
    route: str
    stamp: float | None
    sent: float


class Controller(DataUpdateCoordinator[View]):
    def __init__(self, hass, entry):
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry)
        self.entry = entry
        self.zigbee = Zigbee(hass, entry.data[BRIDGE])
        self.lan = Lan(hass, entry.data[ENVOY])
        self.lock = asyncio.Lock()
        self.probe = Probe()
        self.pending = None
        self.next_refresh = 0.0
        self.write_after = monotonic() + SETTLE if self.mode != "preview" else 0.0
        self.data = View()
        self.stopped = False

    @property
    def mode(self):
        return self.entry.options.get(MODE, "preview")

    def persist_mode(self, mode):
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, MODE: mode})

    def start(self):
        self.entry.async_on_unload(async_track_time_interval(self.hass, self.tick, timedelta(seconds=5)))

    async def set_auto(self, enable):
        async with self.lock:
            if self.stopped:
                return
            if enable:
                self.persist_mode("auto")
            elif self.mode == "auto":
                self.persist_mode("releasing")
            await self.update_control()

    async def tick(self, _now=None):
        if self.stopped or self.lock.locked():
            return
        async with self.lock:
            await self.update_control()

    def input_value(self, key):
        entity_id = self.entry.data[key]
        state = self.hass.states.get(entity_id)
        if state is None:
            raise ValueError(f"Waiting for {entity_id}")
        try:
            value = float(state.state)
            if not isfinite(value):
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError(f"Waiting for {entity_id}") from None
        unit = state.attributes.get("unit_of_measurement")
        if key == "soc" and unit == "%" and 0 <= value <= 100:
            return value
        if key in {"battery", "load"} and unit in {"W", "kW"}:
            return value * (1000 if unit == "kW" else 1)
        if key == "price":
            if (dt_util.utcnow() - state.last_reported).total_seconds() > 3600:
                raise ValueError("Feed-in price has not been reported for an hour")
            if unit in {"$/kWh", "AUD/kWh"}:
                return value
            if unit in {"c/kWh", "¢/kWh"}:
                return value / 100
        raise ValueError(f"Invalid units or range for {entity_id}")

    async def select_route(self):
        partial = None
        errors = []
        for route in (self.zigbee, self.lan):
            try:
                data = await route.read()
            except LinkError as exc:
                errors.append(str(exc))
            else:
                if data.solar is not None:
                    return route, data
                if partial is None or (not partial[1].production_ok and data.production_ok):
                    partial = (route, data)
        if partial:
            return partial
        raise LinkError(" / ".join(errors))

    async def reconnect(self):
        if monotonic() < self.next_refresh:
            return
        self.next_refresh = monotonic() + 60
        try:
            await self.zigbee.command(0, {})
        except LinkError:
            pass

    def proposal(self, data):
        if self.mode == "releasing":
            return Decision(None, None, Probe()), None, None
        price = self.input_value("price")
        if not limiting(price, data.enabled):
            return Decision(None, None, Probe()), price, None
        soc, battery = self.input_value("soc"), self.input_value("battery")
        load = None
        if data.solar is None:
            load = self.input_value("load")
        elif battery > 0:
            load = self.fresh_household_load()
        decision = calculate(data, price, soc, battery, load, self.probe, monotonic())
        inputs = {"solar_w": data.solar, "grid_w": data.grid, "load_w": load,
                  "battery_w": battery, "soc": soc, "previous_limit_w": data.limit,
                  "gateway_enabled": data.enabled, "sample_unix": data.stamp}
        return decision, price, inputs

    def fresh_household_load(self):
        # These Powerwall sensors report about once a minute. An old discharge
        # reading must not keep a higher production limit after an appliance stops.
        now = dt_util.utcnow()
        for key in ("battery", "load"):
            state = self.hass.states.get(self.entry.data[key])
            if state is None or not 0 <= (now - state.last_reported).total_seconds() <= 90:
                return None
        try:
            return self.input_value("load")
        except ValueError:
            return None

    async def update_control(self):
        try:
            route, data = await self.select_route()
        except LinkError as exc:
            self.async_set_updated_data(View(status="Waiting for Envoy", detail=str(exc)))
            await self.reconnect()
            return
        if route is self.lan:
            await self.reconnect()
        view = View(route=route.name, applied=data.limit if data.enabled else None,
                    curtailing=data.enabled, power_source=route.name if data.solar is not None else "HA load",
                    probe=self.probe.phase)
        now = monotonic()
        if self.pending:
            wait = self.pending
            same_route = route.name == wait.route
            # Always reconcile an ambiguous write on a later read. A matching C6
            # result also checks both DPEL mode flags in the gateway.
            confirmed = data.matches(wait.decision.watts) and (
                not same_route or route is self.lan or
                (data.result == 2 and (data.stamp != wait.stamp or data.stamp is None)))
            if confirmed:
                self.probe = wait.decision.confirmed(now)
                self.pending = None
            elif now - wait.sent < SETTLE:
                status = "Command rejected" if same_route and data.result == 3 else "Awaiting readback"
                self.async_set_updated_data(replace(view, status=status, proposed=wait.decision.watts))
                return
            else:
                self.pending = None  # Recompute from current tariff, meters and actual limit.
        try:
            decision, price, inputs = self.proposal(data)
        except ValueError as exc:
            self.async_set_updated_data(replace(view, status="Waiting for input", detail=str(exc)))
            return
        view = replace(view, proposed=decision.watts, price=price, probe=decision.probe.phase, inputs=inputs)
        if self.mode == "preview":
            self.async_set_updated_data(replace(view, status="Preview"))
            return
        if data.matches(decision.watts):
            self.probe = decision.confirmed(now)
            if self.mode == "releasing":
                self.persist_mode("preview")
            status = "Preview" if self.mode == "preview" else ("Limiting" if data.enabled else "Unlimited")
            self.async_set_updated_data(replace(view, status=status, probe=self.probe.phase))
            return
        if now < self.write_after:
            self.async_set_updated_data(replace(view, status="Reconciling after restart"))
            return
        if decision.watts is not None and not data.production_ok:
            self.async_set_updated_data(replace(view, status="Waiting for healthy production meter"))
            return
        self.pending = Pending(decision, route.name, data.stamp, now)
        try:
            await route.send(decision.watts)
            self.async_set_updated_data(replace(view, status="Awaiting readback"))
        except LinkError as exc:
            self.async_set_updated_data(replace(view, status="Checking command outcome", detail=str(exc)))
