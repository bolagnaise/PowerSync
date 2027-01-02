"""Opt-in GoodWe import hold: negative import price with a full battery.

Runs the real policy, curtailment handler and both register controllers
against an inverter model that keeps its EMS mode and set point.
"""
from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace as NS

import pytest

from test_goodwe_curtailment_entity_profile import (
    _build_goodwe_curtailment_handler,
    _nested_function_source,
)
from test_goodwe_shared_control import env  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("mains_limit")

UNECONOMIC = 21.0
ECONOMIC = -5.0


class Site:
    def __init__(self, env, route, method, *, enabled=True):
        self.env, self.inverter = env, env.inverter
        self.saves = env.saves
        self.clock = 10_000.0
        self.price, self.demand = -14.2, False
        self.allowed = env.allowed
        if route == "shared":
            self.controller = env.make(method)
        else:
            module = importlib.import_module("power_sync.inverters.goodwe_battery")
            self.controller = module.GoodWeBatteryController("192.0.2.10", curtailment_method=method)
            self.controller._inverter = self.inverter

            async def connect():
                return True

            self.controller.connect = connect
            self.controller.set_restore_persistence(env.persist, None)
        self.telemetry = {
            "battery_level": 100, "grid_power": 0.0, "battery_power": 0.0,
            "rated_power_w": 9999, "last_update": datetime.now(timezone.utc),
        }
        self.handler, self.data, self.logger, _ = _build_goodwe_curtailment_handler(
            self.controller, feedin_price=UNECONOMIC,
            coordinator_data=self.telemetry, last_update_success=True,
        )
        self.data["solar_production_runtime"] = NS(
            price=lambda: self.price, request_current_price=lambda: None, demand_protected=lambda: self.demand,
            manager=NS(owns_control=False),
        )
        hold_module = importlib.import_module("power_sync.goodwe_import_hold")
        self.hold = hold_module.GoodWeImportHold(
            None, NS(options={"goodwe_negative_import_enabled": enabled}, data={}), self.data,
            allowed=lambda: self.allowed[0], monotonic=lambda: self.clock,
        )
        self.data["goodwe_import_hold"] = self.hold
        self.rechecks = 0

        async def recheck(_call):
            self.rechecks += 1

        namespace = self.handler.__globals__
        namespace["_goodwe_curtailment_write_allowed"] = lambda: self.allowed[0]
        namespace["handle_solar_curtailment_check"] = recheck
        exec(_nested_function_source("_supervise_goodwe_import_hold"), namespace)
        self.supervise = namespace["_supervise_goodwe_import_hold"]

    def check(self, feedin=UNECONOMIC):
        asyncio.run(self.handler(feedin, self.price))

    def watch(self):
        asyncio.run(self.supervise())

    @property
    def ems(self):
        return self.inverter.registers[47511], self.inverter.registers[47512]

    @property
    def export(self):
        return self.inverter.registers[47509], self.inverter.registers[47510]


@pytest.fixture(params=["direct", "shared"])
def route(request):
    return request.param


@pytest.fixture(params=["export_limit", "ems_load_following"])
def method(request):
    return request.param


def test_negative_import_holds_a_grid_target_and_restores_when_price_recovers(env, route, method):
    site = Site(env, route, method)
    site.check()
    assert site.ems == (9, 9999)
    assert site.export == (0, 5000)
    assert site.data["goodwe_curtailment_state"] == "curtailed"
    # The restore record was durable before the first register write.
    assert site.saves[0]["ems_target"] == 9999
    first_save = next(i for i, e in enumerate(env.inverter.events) if e[0] == "save")
    assert first_save < env.inverter.events.index(("write", 47511))

    site.price = 3.0
    site.watch()
    assert site.ems == (1, 321)
    assert site.data["goodwe_curtailment_state"] == "normal"
    assert site.saves[-1] is None
    assert site.rechecks == 1  # Ordinary curtailment may still be needed.


def test_disabled_option_keeps_ordinary_curtailment(env, route, method):
    site = Site(env, route, method, enabled=False)
    site.check()
    assert (site.ems if method == "ems_load_following" else site.export) == (
        (9, 0) if method == "ems_load_following" else (1, 0)
    )
    assert site.hold.owned_target_w == 0


def test_hold_replaces_active_curtailment_and_returns_to_it(env, route, method):
    site = Site(env, route, method)
    site.telemetry["battery_level"] = 90
    site.check()
    ordinary = (site.ems, site.export)
    assert site.hold.owned_target_w == 0
    site.telemetry["battery_level"] = 100
    site.check()
    assert site.ems == (9, 9999) and site.export == (0, 5000)
    site.telemetry["battery_level"] = 97
    site.check()
    assert site.ems == (9, 9999)
    site.telemetry["battery_level"] = 96.9
    site.check()
    assert (site.ems, site.export) == ordinary
    site.check(ECONOMIC)
    assert site.ems == (1, 321) and site.export == (0, 5000)


@pytest.mark.parametrize("change", ["price", "unknown", "demand", "battery", "stale", "permission"])
def test_lost_condition_releases_without_a_price_callback(env, route, change):
    site = Site(env, route, "export_limit")
    site.check()
    site.watch()
    assert site.ems == (9, 9999)
    if change == "price":
        site.price = 0.0
    elif change == "unknown":
        site.price = None
        site.watch()
        assert site.ems == (9, 9999)  # The next interval may still be coming.
        site.clock += 121
    elif change == "demand":
        site.demand = True
    elif change == "battery":
        site.telemetry["battery_level"] = 96
    elif change == "stale":
        site.telemetry["last_update"] -= timedelta(seconds=130)
    else:
        site.allowed[0] = False
    site.watch()
    assert site.ems == (1, 321)
    assert site.hold.owned_target_w == 0


def test_force_charge_takes_the_ems_and_falls_back(env, route):
    site = Site(env, route, "export_limit")
    site.check()
    site.handler.__globals__["_goodwe_force_charge_active"] = lambda _data: True
    site.check()
    assert site.ems == (1, 321)
    assert site.export == (1, 0)


@pytest.mark.parametrize("sign", [{"battery_power": 0.8}, {"grid_power": -0.4}])
def test_ineffective_hold_returns_to_curtailment_and_waits(env, route, sign):
    site = Site(env, route, "export_limit")
    site.check()
    site.telemetry.update(sign)
    site.watch()
    assert site.ems == (9, 9999)  # Still ramping.
    site.clock += 181
    site.watch()
    assert site.ems == (1, 321)
    site.telemetry.update(battery_power=0.0, grid_power=0.0)
    site.check()
    assert site.ems == (1, 321) and site.export == (1, 0)
    site.clock += 1801
    site.check()
    assert site.ems == (9, 9999)


def test_unconfirmed_write_still_stops_export(env, route):
    site = Site(env, route, "export_limit")
    site.inverter.registers[47505] = 2  # Fallback that PowerSync never accepts.
    site.check()
    assert site.ems == (1, 321) and site.export == (1, 0)
    assert site.data["goodwe_curtailment_state"] == "curtailed"


@pytest.fixture
def mains_limit(monkeypatch):
    """The real Home Power conversion without loading the whole optimizer."""
    import math
    import sys
    from collections.abc import Mapping
    from pathlib import Path
    from types import ModuleType
    from typing import Any

    from test_tesla_local_settings import load_function

    path = Path(__file__).resolve().parent.parent / "custom_components/power_sync/optimization/coordinator.py"
    module = ModuleType("power_sync.optimization.coordinator")
    module._home_power_site_import_limit_w = load_function(
        path, "_home_power_site_import_limit_w", {"math": math, "Mapping": Mapping, "Any": Any}
    )
    package = ModuleType("power_sync.optimization")
    package.coordinator = module
    monkeypatch.setitem(sys.modules, "power_sync.optimization", package)
    monkeypatch.setitem(sys.modules, "power_sync.optimization.coordinator", module)


def test_target_respects_import_limits_and_unknown_limits(env, mains_limit):
    site = Site(env, "direct", "export_limit")
    site.data["goodwe_curtail_export_uneconomic"] = True
    assert site.hold.target_w() == 9999
    # Saved limits apply with no optimizer loaded.
    site.data["automation_store"] = NS(_data={"home_power_settings": {
        "max_grid_import_amps": 20, "default_voltage": 240,
    }})
    assert site.hold.target_w() == 4800
    site.hold.entry.options["optimization_max_grid_import_w"] = 3000
    assert site.hold.target_w() == 3000
    limits = NS(_effective_charge_and_import_limits=lambda: (5000, 2000))
    site.data["optimization_coordinator"] = limits
    assert site.hold.target_w() == 2000
    limits._effective_charge_and_import_limits = lambda: (5000, 0)
    assert site.hold.target_w() == 0

    def unknown():
        raise RuntimeError("not ready")

    limits._effective_charge_and_import_limits = unknown
    assert site.hold.target_w() == 0


def test_failed_shutdown_restore_withholds_unload_and_keeps_retrying(env, route):
    site = Site(env, route, "export_limit")
    site.check()
    site.inverter.accept_writes = False
    assert asyncio.run(site.hold.shutdown()) is False
    assert site.hold.owned_target_w == 9999
    site.inverter.accept_writes = True
    site.clock += 61
    site.watch()
    assert site.ems == (1, 321)
    assert asyncio.run(site.hold.shutdown()) is True


def test_unload_checks_the_hold_before_any_teardown():
    import ast

    from test_goodwe_curtailment_entity_profile import INIT_PATH

    source = INIT_PATH.read_text()
    unload = next(
        ast.get_source_segment(source, node) for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_unload_entry"
    )
    guard = unload.index("if not await goodwe_import_hold.shutdown():")
    assert unload.index("return False", guard) < unload.index("powerwall_local_dispatch_stopping")


def test_restart_recovers_the_hold_and_shutdown_releases_it(env, route):
    site = Site(env, route, "export_limit")
    site.check()
    restarted = Site(env, route, "export_limit")
    assert restarted.controller.restore_grid_export_restore_state(env.saves[-1])
    assert restarted.hold.owned_target_w == 9999
    restarted.price = 12.0
    restarted.watch()
    assert restarted.ems == (1, 321)

    site = Site(env, route, "export_limit")
    site.check()
    assert site.ems == (9, 9999)
    assert asyncio.run(site.hold.shutdown()) is True
    assert site.ems == (1, 321)
    site.check()
    assert site.ems == (1, 321)  # Never restarted while stopping.


def test_failed_record_save_prevents_the_import_write(env, route):
    site = Site(env, route, "ems_load_following")

    async def broken(state):
        if state and state.get("ems_target"):
            raise OSError("disk full")

    site.controller.set_restore_persistence(broken, lambda: True)
    site.check()
    assert all(words != [9, 9999] for _offset, words in site.inverter.frames)
    assert site.hold.owned_target_w == 0


def test_external_ems_command_is_not_overwritten_on_release(env, route):
    site = Site(env, route, "export_limit")
    site.check()
    site.inverter.registers.update({47511: 12, 47512: 3000})
    site.price = 5.0
    site.watch()
    assert site.ems == (12, 3000)
    assert site.hold.owned_target_w == 0


def test_unconfirmed_release_keeps_ownership_and_retries(env, route):
    site = Site(env, route, "export_limit")
    site.check()
    site.price = 5.0
    site.inverter.accept_writes = False
    site.watch()
    assert site.hold.owned_target_w == 9999
    site.inverter.accept_writes = True
    site.watch()
    assert site.ems == (9, 9999)  # Retry is paced.
    site.clock += 61
    site.watch()
    assert site.ems == (1, 321)


class AmberFeed:
    """Real retail-price reader over an Amber feed with expiring intervals."""

    def __init__(self, site, monkeypatch, *, options=None):
        storage = ModuleType("homeassistant.helpers.storage")
        storage.Store = object
        monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", storage)
        module = importlib.import_module("power_sync.solar_production_runtime")
        feed, self.now, self.next_price, self.refreshes = self, datetime(2027, 1, 2, 2, 42, tzinfo=timezone.utc), -14.4, 0

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return feed.now

        monkeypatch.setattr(module, "datetime", Clock)
        self.site, self.tasks = site, []
        self.coordinator = NS(data={}, last_update_success=True, async_request_refresh=self.refresh)
        runtime = object.__new__(module.SolarProductionRuntime)
        runtime.hass = NS(async_create_task=self.tasks.append, states=NS(get=lambda _entity: None))
        runtime.entry = NS(options={"electricity_provider": "amber", **(options or {})}, data={})
        runtime.data = site.data
        runtime.coordinators = (self.coordinator, None, None, None)
        runtime.manager = NS(owns_control=False)
        runtime.demand_protected = lambda: site.demand
        site.data["solar_production_runtime"] = runtime
        self.runtime = runtime
        self.publish()

    def publish(self):
        start = self.now.replace(minute=self.now.minute - self.now.minute % 5, second=0)
        self.coordinator.data = {"current": [{
            "type": "CurrentInterval", "channelType": "general", "perKwh": self.next_price,
            "startTime": start.isoformat(), "endTime": (start + timedelta(minutes=5)).isoformat(),
        }]}

    async def refresh(self):
        self.refreshes += 1
        if self.next_price is not None:
            self.publish()

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.site.clock += seconds

    def tick(self):
        self.site.watch()
        while self.tasks:
            asyncio.run(self.tasks.pop())


def test_hold_survives_the_gap_between_two_negative_price_intervals(env, route, monkeypatch):
    site = Site(env, route, "export_limit")
    feed = AmberFeed(site, monkeypatch)
    site.check()
    writes = len([e for e in env.inverter.events if e[0] == "write"])
    for _ in range(60):  # 15 minutes of 15-second checks
        feed.advance(15)
        feed.tick()
        assert site.ems == (9, 9999)
    assert len([e for e in env.inverter.events if e[0] == "write"]) == writes
    assert feed.refreshes == 3  # Once per expired interval.


def test_hold_ends_when_the_next_interval_is_not_negative(env, route, monkeypatch):
    site = Site(env, route, "export_limit")
    feed = AmberFeed(site, monkeypatch)
    site.check()
    feed.next_price = 0.0
    feed.advance(175)
    feed.tick()
    feed.advance(15)
    feed.tick()  # The old interval has expired; the new price is fetched.
    assert site.ems == (9, 9999)
    feed.advance(15)
    feed.tick()
    assert site.ems == (1, 321)


def test_hold_ends_when_the_next_interval_never_arrives(env, route, monkeypatch):
    site = Site(env, route, "export_limit")
    feed = AmberFeed(site, monkeypatch)
    site.check()
    feed.next_price = None
    feed.advance(175)
    feed.tick()
    for _ in range(8):  # 120 seconds without a price
        feed.advance(15)
        feed.tick()
        assert site.ems == (9, 9999)
    feed.advance(15)
    feed.tick()
    assert site.ems == (1, 321)
    assert feed.refreshes <= 5
    site.check()
    assert site.ems == (1, 321)  # An unknown price never starts a hold.


def test_expired_price_is_refreshed_before_a_hold_can_start(env, route, monkeypatch):
    site = Site(env, route, "export_limit")
    feed = AmberFeed(site, monkeypatch)
    feed.advance(200)
    site.check()
    assert site.hold.owned_target_w == 0
    feed.tick()
    site.check()
    assert site.ems == (9, 9999)


def test_price_refresh_is_limited_to_an_amber_feed_and_a_waiting_hold(env, monkeypatch):
    site = Site(env, "direct", "export_limit")
    feed = AmberFeed(site, monkeypatch)
    site.data["goodwe_curtail_export_uneconomic"] = True
    site.hold.refresh_expired_price()
    assert feed.refreshes == 0  # Price is current.
    feed.advance(200)
    site.telemetry["battery_level"] = 90
    site.hold.refresh_expired_price()
    assert feed.refreshes == 0
    site.telemetry["battery_level"] = 100
    feed.runtime.entry.options["electricity_provider"] = "octopus"
    site.hold.refresh_expired_price()
    assert feed.refreshes == 0
