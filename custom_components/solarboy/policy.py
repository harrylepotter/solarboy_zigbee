"""Solarboy v6's tariff hysteresis, battery trials and production ramp."""
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class Feedback:
    enabled: bool
    limit: float | None
    solar: float | None
    grid: float | None  # positive import, negative export
    stamp: float | None
    production_ok: bool
    result: int | None = None

    def matches(self, watts: int | None) -> bool:
        if watts is None:
            return not self.enabled
        return self.enabled and self.limit is not None and abs(self.limit - watts) <= 1


@dataclass(frozen=True)
class Probe:
    phase: str = "idle"
    since: float | None = None


@dataclass(frozen=True)
class Decision:
    watts: int | None  # None releases the limit, zero is an active limit.
    target: float | None
    probe: Probe

    def confirmed(self, now: float) -> Probe:
        if self.watts is None or abs(self.watts - self.target) > 1:
            return self.probe
        if self.probe.phase == "trial" and self.probe.since is None:
            return Probe("trial", now)
        if self.probe.phase == "wind_down":
            return Probe("rest", now)
        return self.probe


def limiting(price: float, enabled: bool) -> bool:
    return price < (0.01 if enabled else 0.0)


def calculate(feedback: Feedback, price: float, soc: float, battery_w: float,
              load_w: float | None, probe: Probe, now: float) -> Decision:
    if not all(isfinite(v) for v in (price, soc, battery_w)) or not 0 <= soc <= 100:
        raise ValueError("Invalid price or battery readings")
    if not limiting(price, feedback.enabled):
        return Decision(None, None, Probe())
    if not feedback.enabled:
        probe = Probe()
    charge = max(0.0, -battery_w)
    allowance = min(5000.0, charge)
    if soc >= 98:
        probe = Probe()
        allowance = 0.0
    else:
        if probe.phase == "idle" or (probe.phase == "rest" and now - probe.since >= 300):
            probe = Probe("trial")
        if probe.phase == "trial":
            if probe.since is not None and now - probe.since >= 300:
                probe = Probe("wind_down")
            else:
                allowance = min(5000.0, charge + 250.0)
        allowance = min(allowance, 5000.0 * min(1.0, (98.0 - soc) / 3.0))
    if feedback.solar is not None and feedback.grid is not None:
        site_demand = feedback.solar + feedback.grid
        headroom = 100 + max(0.0, allowance - charge)
        if (battery_w > 0 and load_w is not None and isfinite(load_w)
                and feedback.grid >= -headroom):
            # The Powerwall can serve an appliance while the grid meter stays flat.
            # Cover only the part missing from net demand. A fresh export above
            # headroom takes precedence over the slower Powerwall measurements.
            site_demand += min(battery_w, max(0.0, load_w - site_demand))
        target = site_demand + headroom
    elif load_w is not None and isfinite(load_w):
        target = load_w + 100 + allowance
    else:
        raise ValueError("Waiting for power feedback")
    target = max(0.0, target)
    demand = target
    if feedback.enabled and feedback.limit is not None:
        demand = max(feedback.limit - 1000, min(feedback.limit + 1000, target))
    return Decision(round(demand), target, probe)
