"""Coherent Envoy snapshots over ZHA or the configured Enphase LAN client."""
import asyncio
from email.utils import parsedate_to_datetime
from math import isfinite
from time import monotonic

import aiohttp
from homeassistant.components.zha.helpers import get_zha_gateway
from pyenphase.exceptions import EnvoyError
from zigpy.exceptions import ZigbeeException
from zigpy.types import EUI64

from .policy import Feedback


class LinkError(Exception):
    """A transport could not provide a usable read or delivery acknowledgement."""


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


class Zigbee:
    name = "Zigbee"

    def __init__(self, hass, ieee):
        self.hass = hass
        self.ieee = EUI64.convert(ieee)
        self.stamp = None
        self.advanced = 0.0
        self.seen_progress = False

    def device(self):
        device = get_zha_gateway(self.hass).get_device(self.ieee)
        if device is None or not device.available:
            raise LinkError("ZHA bridge unavailable")
        return device

    async def read(self):
        try:
            async with asyncio.timeout(5):
                cluster = self.device().async_get_cluster(1, 0xFC10)
                values, failed = await cluster.read_attributes(list(range(7)), allow_cache=False,
                                                               split_requests=False, retries=0)
                if failed or not all(k in values for k in range(7)):
                    raise LinkError("Incomplete Zigbee read")
        except (KeyError, ValueError, ZigbeeException, TimeoutError) as exc:
            raise LinkError("Zigbee read failed") from exc
        conn, solar, grid, stamp, state, limit, result = (values[i] for i in range(7))
        if state not in (0, 1) or conn not in (4, 5):
            raise LinkError("Envoy not ready on Zigbee")
        limit = float(limit) if number(limit) and limit >= 0 else None
        if conn == 4:
            return Feedback(bool(state), limit, None, None, None, True, int(result))
        now = monotonic()
        if not stamp or not number(solar) or not number(grid):
            raise LinkError("Invalid Zigbee meter sample")
        if self.stamp != stamp:
            self.seen_progress = self.stamp is not None and stamp > self.stamp
            self.stamp, self.advanced = stamp, now
        if not self.seen_progress or now - self.advanced > 15:
            raise LinkError("Waiting for advancing Envoy meter timestamp")
        return Feedback(bool(state), limit, float(solar), float(grid), int(stamp), True, int(result))

    async def command(self, command, params):
        try:
            async with asyncio.timeout(6):
                cluster = self.device().async_get_cluster(1, 0xFC10)
                response = await cluster.command(command, **params, retries=0)
                status = getattr(response, "status", None)
                if status is not None and int(status) != 0:
                    raise LinkError(f"Zigbee command status {int(status)}")
        except (TimeoutError, ValueError, KeyError, ZigbeeException) as exc:
            raise LinkError("Zigbee delivery unconfirmed") from exc

    async def send(self, watts):
        await self.command(2 if watts is None else 1, {} if watts is None else {"watts": watts})


def meter_id(meters, kind):
    if not isinstance(meters, list):
        return None
    found = [m for m in meters if isinstance(m, dict) and m.get("measurementType") == kind]
    if len(found) != 1:
        return None
    m = found[0]
    if m.get("state") != "enabled" or m.get("meteringStatus") != "normal" or m.get("statusFlags"):
        return None
    return m.get("eid") if number(m.get("eid")) else None


def meter_power(rows, ids, now):
    if not isinstance(rows, list) or None in ids or ids[0] == ids[1] or now is None:
        return None
    power, stamps = [], []
    for eid in ids:
        found = [r for r in rows if isinstance(r, dict) and r.get("eid") == eid]
        if len(found) != 1:
            return None
        w, t = found[0].get("activePower"), found[0].get("timestamp")
        if not number(w) or not number(t) or not -5 <= now - t <= 15:
            return None
        power.append(w)
        stamps.append(t)
    if power[0] < -50 or abs(stamps[0] - stamps[1]) > 5:
        return None
    return max(0, power[0]), power[1], min(stamps)


class Lan:
    name = "LAN"

    def __init__(self, hass, entry_id):
        self.hass, self.entry_id = hass, entry_id

    async def request(self, endpoint, payload=None):
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        coordinator = getattr(entry, "runtime_data", None)
        if coordinator is None:
            raise LinkError("Enphase LAN integration offline")
        try:
            # The public request() retries POST on transport errors. Use pyenphase
            # 4.4's single-attempt implementation with the same authenticated client.
            async with asyncio.timeout(4):
                async with await coordinator.envoy._request(endpoint, payload) as response:
                    response.raise_for_status()
                    body = await response.read()
                    if not body and payload is not None:
                        return {}, None
                    data = await response.json(content_type=None)
                    date = response.headers.get("Date")
                    return data, parsedate_to_datetime(date).timestamp() if date else None
        except (EnvoyError, aiohttp.ClientError, TimeoutError, ValueError, TypeError) as exc:
            raise LinkError(f"LAN request failed at {endpoint}") from exc

    async def read(self):
        status, _ = await self.request("/ivp/ss/dpel")
        dpel = status.get("dynamic_pel_settings") if isinstance(status, dict) else None
        if not isinstance(dpel, dict) or not isinstance(dpel.get("enable"), bool):
            raise LinkError("Invalid LAN DPEL status")
        limit = dpel.get("limit_value_W")
        if (not number(limit) or limit < 0 or dpel.get("export_limit") is not False or
                dpel.get("enable_dynamic_limiting") is not False):
            limit = None
        production, sample = None, None
        try:
            meters, _ = await self.request("/ivp/meters")
            production = meter_id(meters, "production")
            grid = meter_id(meters, "net-consumption")
            if production is not None and grid is not None:
                rows, date = await self.request("/ivp/meters/readings")
                sample = meter_power(rows, (production, grid), date)
        except LinkError:
            pass  # DPEL can still be released without production metering.
        return Feedback(dpel["enable"], limit, *(sample or (None, None, None)), production is not None)

    async def send(self, watts):
        payload = {"dynamic_pel_settings": {"enable": watts is not None, "export_limit": False,
                   "limit_value_W": float(watts) if watts is not None else 0,
                   "slew_rate": 50.0, "enable_dynamic_limiting": False},
                   "filename": "site_settings", "version": "00.00.01"}
        ack, _ = await self.request("/ivp/ss/dpel", payload)
        if isinstance(ack, dict) and (ack.get("err") or ack.get("error")):
            raise LinkError("Envoy rejected LAN command")
