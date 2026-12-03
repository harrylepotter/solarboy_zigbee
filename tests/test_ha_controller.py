"""Run in the Home Assistant Python environment with the repository on sys.path."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, Mock

from custom_components.solarboy.controller import Controller, View
from custom_components.solarboy.policy import Feedback, Probe, calculate
from custom_components.solarboy.transport import Lan, LinkError, meter_id, meter_power

READ = Feedback(False, None, 7000, -2000, 123, True)


class PolicyTest(unittest.TestCase):
    def test_reference_tariff_thresholds_zero_and_ramp(self):
        def plan(data, price):
            return calculate(data, price, 100, 0, None, Probe(), 0).watts
        self.assertIsNone(plan(READ, 0))
        self.assertEqual(plan(READ, -0.2), 5100)
        active = replace(READ, enabled=True, limit=7000)
        self.assertEqual(plan(active, 0.009), 6000)
        self.assertIsNone(plan(active, 0.01))
        self.assertEqual(plan(replace(READ, solar=0, grid=-200), -0.1), 0)

    def test_trial_clock_starts_at_confirmed_target(self):
        data = replace(READ, enabled=True, limit=3000)
        p = calculate(data, -0.1, 80, -1700, None, Probe(), 10)
        self.assertEqual((p.watts, p.target, p.confirmed(100)), (4000, 5350, Probe("trial")))
        data = replace(data, limit=4900)
        p = calculate(data, -0.1, 80, -1700, None, p.probe, 400)
        self.assertEqual(p.confirmed(400), Probe("trial", 400))
        p = calculate(data, -0.1, 80, -1700, None, p.confirmed(400), 700)
        self.assertEqual((p.watts, p.confirmed(705)), (5100, Probe("rest", 705)))
        p = calculate(data, -0.1, 80, 0, None, p.confirmed(705), 1005)
        self.assertEqual((p.watts, p.probe), (5350, Probe("trial")))

    def test_load_fallback_and_soc_taper(self):
        no_meter = replace(READ, solar=None, grid=None)
        p = calculate(no_meter, -0.01, 97.7, -1100, 1000, Probe(), 5)
        self.assertEqual(p.watts, 1600)
        self.assertEqual(calculate(no_meter, -0.01, 98, -1100, 1000, Probe(), 5).watts, 1100)

    def test_appliance_covered_by_battery_during_curtailment(self):
        def plan(solar, grid, limit, battery=1800, load=2210):
            data = replace(READ, enabled=True, solar=solar, grid=grid, limit=limit)
            return calculate(data, -0.1, 100, battery, load, Probe(), 0)

        first = plan(410, 0, 410)
        self.assertEqual((first.target, first.watts), (2310, 1410))
        self.assertEqual(plan(1410, 0, first.watts).watts, 2310)
        # The fast Envoy readings catch up before the next Powerwall sample.
        self.assertEqual(plan(2210, 0, 2310).target, 2310)
        self.assertEqual(plan(410, 600, 1410, battery=500).target, 1610)
        self.assertEqual(plan(410, 0, 410, load=None).target, 510)
        # The heater switches off while the last discharge reading is still high.
        stopped = plan(2200, -1800, 2310)
        self.assertEqual((stopped.target, stopped.watts), (500, 1310))

    def test_lan_meter_history_and_mapping(self):
        rows = [{"eid": 2, "activePower": -600, "timestamp": 140}, {"eid": 1, "activePower": 800, "timestamp": 142}]
        self.assertEqual(meter_power(rows, (1, 2), 150), (800, -600, 140))
        self.assertIsNone(meter_power(rows, (1, 2), 156))
        self.assertIsNone(meter_power(rows+rows, (1, 2), 145))
        meter = {"measurementType": "production", "eid": 1, "state": "enabled", "meteringStatus": "normal"}
        self.assertEqual(meter_id([meter], "production"), 1)
        self.assertIsNone(meter_id([meter, meter], "production"))
        self.assertIsNone(meter_id([{**meter, "statusFlags": ["fault"]}], "production"))


class LanTest(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_clock_and_absolute_limit_readback(self):
        lan = Lan(None, "envoy")
        settings = {"enable": True, "export_limit": False, "enable_dynamic_limiting": False,
                    "limit_value_W": 3456.0}
        meters = [{"eid": i, "measurementType": kind, "state": "enabled", "meteringStatus": "normal"}
                  for i, kind in enumerate(("production", "net-consumption"), 1)]
        rows = [{"eid": 1, "activePower": 3400, "timestamp": 100},
                {"eid": 2, "activePower": -99, "timestamp": 101}]
        lan.request = AsyncMock(side_effect=[({"dynamic_pel_settings": settings}, 102),
                                             (meters, 102), (rows, 102)])
        self.assertEqual(await lan.read(), Feedback(True, 3456, 3400, -99, 100, True))

    async def test_envoy_payload_number_types_and_zero(self):
        lan = Lan(None, "envoy")
        lan.request = AsyncMock(return_value=({}, None))
        await lan.send(0)
        endpoint, payload = lan.request.await_args.args
        self.assertEqual(endpoint, "/ivp/ss/dpel")
        settings = payload["dynamic_pel_settings"]
        self.assertIs(settings["enable"], True)
        self.assertIs(type(settings["limit_value_W"]), float)
        self.assertEqual(settings["limit_value_W"], 0.0)
        self.assertIs(type(settings["slew_rate"]), float)
        await lan.send(None)
        self.assertIs(lan.request.await_args.args[1]["dynamic_pel_settings"]["enable"], False)


class ControlTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        c = self.c = Controller.__new__(Controller)
        c.hass = Mock()
        c.entry = Mock(options={"mode":"auto"})
        c.zigbee, c.lan = Mock(), Mock()
        for route, name in ((c.zigbee, "Zigbee"), (c.lan, "LAN")):
            route.name = name
            route.read = AsyncMock(return_value=READ)
            route.send = AsyncMock()
        c.probe = Probe()
        c.pending = None
        c.next_refresh = float("inf")
        c.write_after = 0
        c.data = View()
        c.async_set_updated_data = Mock(side_effect=lambda v: setattr(c, "data", v))
        c.input_value = {"price":-0.12, "battery":0, "soc":100, "load":5000}.__getitem__

    def test_meter_proposal_uses_recent_battery_and_load_reports(self):
        c = self.c
        del c.input_value  # Use the real HA state and unit conversion.
        c.entry.data = {k: k for k in ("price", "soc", "battery", "load")}
        now = datetime.now(timezone.utc)
        states = {key: Mock(state=str(value), attributes={"unit_of_measurement": unit},
                            last_reported=now - timedelta(seconds=60))
                  for key, value, unit in (("load", 2.21, "kW"), ("battery", 1.8, "kW"),
                                           ("price", -0.1, "$/kWh"), ("soc", 99, "%"))}
        c.hass.states.get.side_effect = states.get
        data = replace(READ, enabled=True, solar=410, grid=0, limit=410)
        decision, _, inputs = c.proposal(data)
        self.assertEqual((decision.target, inputs["load_w"]), (2310, 2210))
        for key in ("load", "battery"):
            with self.subTest(stale=key):
                states[key].last_reported = now - timedelta(seconds=100)
                self.assertEqual(c.proposal(data)[0].target, 510)
                states[key].last_reported = now
        states["load"].state = "unavailable"
        self.assertEqual(c.proposal(data)[0].target, 510)

    async def test_failover_then_prefer_bridge_again(self):
        c = self.c
        c.zigbee.read.side_effect = LinkError("offline")
        self.assertIs((await c.select_route())[0], c.lan)
        c.zigbee.read.side_effect = None
        self.assertIs((await c.select_route())[0], c.zigbee)

    async def test_uncertain_write_is_reconciled_before_any_second_write(self):
        c = self.c
        c.zigbee.send.side_effect = LinkError("lost response")
        await c.update_control()
        self.assertEqual(c.data.status, "Checking command outcome")
        c.zigbee.read.side_effect = LinkError("offline")
        await c.update_control()
        c.lan.send.assert_not_awaited()
        c.lan.read.return_value = replace(READ, enabled=True, limit=5100)
        await c.update_control()
        self.assertIsNone(c.pending)
        self.assertEqual(c.data.status, "Limiting")
        c.lan.send.assert_not_awaited()

    async def test_preview_and_missing_production_meter_never_write(self):
        c = self.c
        c.entry.options = {"mode":"preview"}
        await c.update_control()
        self.assertEqual(c.data.proposed, 5100)
        c.zigbee.send.assert_not_awaited()
        c.entry.options = {"mode":"auto"}
        c.zigbee.read.side_effect = LinkError("offline")
        c.lan.read.return_value = replace(READ, production_ok=False, solar=None, grid=None)
        await c.update_control()
        self.assertEqual(c.data.status, "Waiting for healthy production meter")
        c.lan.send.assert_not_awaited()

    async def test_turn_off_releases_without_tariff_or_meters(self):
        c = self.c
        c.entry.options = {"mode":"releasing"}
        c.input_value = Mock(side_effect=AssertionError)
        c.zigbee.read.return_value = replace(READ, enabled=True, limit=0)
        await c.update_control()
        c.zigbee.send.assert_awaited_once_with(None)


if __name__ == "__main__":
    unittest.main()
