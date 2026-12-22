"""Tesla Electric Dynamic Plan: rates, settings and price coordinator."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components/power_sync"
AEST = timezone(timedelta(hours=10))

_spec = importlib.util.spec_from_file_location(
    "tesla_electric_under_test", COMPONENT / "tesla_electric.py"
)
te = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = te
_spec.loader.exec_module(te)


def settings(network="ausgrid", **overrides):
    preset = te.NETWORKS[network]
    return {
        te.CONF_NETWORK: network,
        te.CONF_PEAK_RATE: preset.peak_rate,
        te.CONF_OFFPEAK_RATE: preset.offpeak_rate,
        te.CONF_MIDDAY_RATE: preset.midday_rate,
        te.CONF_PEAK_WINDOWS: preset.peak_windows,
        te.CONF_MIDDAY_WINDOWS: preset.midday_windows,
        te.CONF_EXPORT_PERCENT: te.DEFAULT_EXPORT_PERCENT,
        **overrides,
    }


def namespace_of(filename, names, **extra):
    """Run only the named definitions of a module that needs Home Assistant."""
    tree = ast.parse((COMPONENT / filename).read_text())
    nodes = [node for node in tree.body if getattr(node, "name", None) in names]
    assert {node.name for node in nodes} == set(names)
    future = ast.ImportFrom(
        module="__future__", names=[ast.alias(name="annotations")], level=0
    )
    namespace = {"__name__": "tesla_electric_extract", "Any": Any, **extra}
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    exec(compile(module, filename, "exec"), namespace)
    return namespace


@pytest.mark.parametrize("network", [key for key in te.NETWORKS if key != "energex"])
def test_every_published_network_is_ready_to_use(network):
    assert te.validate_plan(settings(network)) == {}
    plan = te.TeslaElectricPlan.from_config(settings(network))
    assert plan.midday_rate < plan.offpeak_rate < plan.peak_rate


def test_network_without_a_published_sheet_asks_for_rates():
    errors = te.validate_plan(settings("energex"))
    assert {te.CONF_PEAK_RATE, te.CONF_OFFPEAK_RATE, te.CONF_PEAK_WINDOWS} <= errors.keys()


@pytest.mark.parametrize("month", [1, 7])  # daylight saving and standard time
def test_ausgrid_rates_change_at_the_advertised_local_times(month):
    plan = te.TeslaElectricPlan.from_config(settings())
    sydney = ZoneInfo("Australia/Sydney")
    expected = {
        (0, 0): 19.60, (9, 59): 19.60, (10, 0): 12.40, (13, 59): 12.40,
        (14, 0): 19.60, (14, 59): 19.60, (15, 0): 60.20, (20, 59): 60.20,
        (21, 0): 19.60,
    }
    for (hour, minute), rate in expected.items():
        local = datetime(2027, month, 15, hour, minute, tzinfo=sydney)
        assert plan.import_rate(local.astimezone(timezone.utc)) == rate


def test_split_peaks_and_other_timezones():
    essential = te.TeslaElectricPlan.from_config(settings("essential"))
    sydney = ZoneInfo("Australia/Sydney")
    rates = [
        essential.import_rate(datetime(2027, 7, 1, hour, tzinfo=sydney))
        for hour in (6, 7, 10, 14, 15, 22)
    ]
    assert rates == [21.50, 39.30, 13.70, 21.50, 39.30, 21.50]

    # 17:00 in Adelaide is 17:30 AEST outside daylight saving.
    sapn = te.TeslaElectricPlan.from_config(settings("sapn"))
    assert sapn.import_rate(datetime(2027, 7, 1, 17, 29, tzinfo=AEST)) == 39.03
    assert sapn.import_rate(datetime(2027, 7, 1, 17, 30, tzinfo=AEST)) == 65.33


def test_window_parsing():
    assert te.parse_windows("7:00-10:00, 15:00-22:30") == ((420, 600), (900, 1350))
    assert te.parse_windows("22:00-06:00") == ((1320, 1440), (0, 360))
    assert te.parse_windows("21:00-24:00") == te.parse_windows("21:00-00:00") == ((1260, 1440),)
    assert te.parse_windows("") == te.parse_windows(None) == ()
    for bad in ("3pm-9pm", "15:00", "15:15-21:00", "25:00-26:00", "10:00-10:00", "10:00-24:30"):
        with pytest.raises(ValueError):
            te.parse_windows(bad)


def test_bad_settings_are_reported_against_their_field():
    assert te.validate_plan(settings(**{te.CONF_MIDDAY_WINDOWS: "14:00-16:00"})) == {
        te.CONF_MIDDAY_WINDOWS: "tesla_electric_overlap"
    }
    for bad in (None, "", -1, 201, float("nan"), True):
        assert te.validate_plan(settings(**{te.CONF_PEAK_RATE: bad})) == {
            te.CONF_PEAK_RATE: "tesla_electric_rate"
        }
    assert te.validate_plan(settings(**{te.CONF_EXPORT_PERCENT: 101})) == {
        te.CONF_EXPORT_PERCENT: "tesla_electric_rate"
    }
    with pytest.raises(ValueError, match="tesla_electric_network"):
        te.TeslaElectricPlan.from_config({})


def test_plan_without_a_midday_rate_uses_off_peak():
    plan = te.TeslaElectricPlan.from_config(
        settings(**{te.CONF_MIDDAY_WINDOWS: "", te.CONF_MIDDAY_RATE: None})
    )
    assert plan.import_rate(datetime(2027, 1, 1, 12, tzinfo=ZoneInfo("Australia/Sydney"))) == 19.60


def wholesale(*rows):
    result = []
    for end, price in rows:
        for channel, sign in (("general", 1), ("feedIn", -1)):
            result.append({
                "nemTime": end.isoformat(), "duration": 30,
                "channelType": channel, "perKwh": sign * price,
            })
    return result


@pytest.fixture
def coordinator():
    class FakeCoordinator:
        def __init__(self, hass, logger, **kwargs):
            self.data = None

    class UpdateFailed(Exception):
        pass

    clock = SimpleNamespace(utcnow=lambda: datetime(2027, 1, 14, 5, 6, tzinfo=timezone.utc))
    names = {"AEMOPriceCoordinator", "TeslaElectricPriceCoordinator"}
    namespace = namespace_of(
        "coordinator.py", names,
        DataUpdateCoordinator=FakeCoordinator, UpdateFailed=UpdateFailed,
        datetime=datetime, timedelta=timedelta, timezone=timezone,
        dt_util=clock, DOMAIN="power_sync", _LOGGER=logging.getLogger(__name__),
        SIGNAL_AEMO_NEW_DISPATCH="signal_{}",
        async_dispatcher_send=lambda *args: None,
    )
    cls = namespace["TeslaElectricPriceCoordinator"]
    instance = cls.__new__(cls)
    instance.plan = te.TeslaElectricPlan.from_config(settings())
    instance.region = instance.plan.region
    instance.hass = SimpleNamespace()
    instance.data = None
    instance._wholesale_forecast = None
    instance._adjust_poll_interval = lambda: True
    instance._next_boundary = None
    instance._polling_mode = "active"
    instance.name = "test"
    return instance


def test_coordinator_publishes_retail_prices_and_reuses_the_raw_forecast(coordinator):
    first = datetime(2027, 1, 14, 15, 30, tzinfo=AEST)
    forecast = wholesale((first, 20.0), (first + timedelta(minutes=30), -4.0))
    rows, outlook = coordinator._retail_prices(
        [], forecast, {"price": 300.0, "timestamp": "2027/01/14 15:05:00"}
    )

    general, feed_in = rows
    # 15:05 AEST is 16:05 in Sydney: peak import, and 90% of 30c for exports.
    assert general["perKwh"] == 60.20
    assert feed_in["perKwh"] == pytest.approx(-27.0)
    assert general["nemTime"] == "2027-01-14T15:05:00+10:00"
    assert general["duration"] == 5

    imports = [row for row in outlook if row["channelType"] == "general"]
    exports = [row for row in outlook if row["channelType"] == "feedIn"]
    # The running half hour begins where the settled interval ends.
    assert [(row["startTime"], row["nemTime"], row["duration"]) for row in imports] == [
        ("2027-01-14T15:05:00+10:00", "2027-01-14T15:30:00+10:00", 25),
        ("2027-01-14T15:30:00+10:00", "2027-01-14T16:00:00+10:00", 30),
    ]
    # A negative market price earns nothing and is never a charge.
    assert [row["perKwh"] for row in exports] == pytest.approx([-18.0, 0.0])
    # Applying the plan leaves the wholesale rows alone, so they can be reused.
    assert forecast[0]["perKwh"] == 20.0

    _, again = coordinator._retail_prices([], forecast, None)
    assert [row["duration"] for row in again] == [30, 30, 30, 30]
    assert again[1]["perKwh"] == pytest.approx(-18.0)


def test_update_applies_the_plan_once_when_the_forecast_is_reused(coordinator):
    end = datetime(2027, 1, 14, 15, 30, tzinfo=AEST)
    dispatches = iter([
        ({"NSW1": {"price": 100.0, "timestamp": "2027/01/14 15:05:00"}}, True, "a.zip"),
        ({"NSW1": {"price": 500.0, "timestamp": "2027/01/14 15:10:00"}}, False, "b.zip"),
    ])

    async def dispatch():
        return next(dispatches)

    async def outlook(region, periods):
        return wholesale((end, 20.0))

    coordinator._client = SimpleNamespace(
        get_current_prices_with_file=dispatch, get_price_forecast=outlook
    )

    for current_credit, minutes in ((9.0, 25), (45.0, 20)):
        coordinator.data = asyncio.run(coordinator._async_update_data())
        assert coordinator.data["current"][0]["perKwh"] == 60.20
        assert coordinator.data["current"][1]["perKwh"] == pytest.approx(-current_credit)
        running = coordinator.data["forecast"][1]
        assert running["duration"] == minutes
        assert running["perKwh"] == pytest.approx(-18.0)


FLOW_NAMES = {
    "tesla_electric": te,
    "CONF_ELECTRICITY_PROVIDER": "electricity_provider",
    "CONF_DAILY_SUPPLY_CHARGE": "daily_supply_charge",
    "CONF_AEMO_REGION": "aemo_region",
    "CONF_AEMO_SPIKE_ENABLED": "aemo_spike_enabled",
    "CONF_AUTO_SYNC_ENABLED": "auto_sync_enabled",
    "CONF_MONITORING_MODE": "monitoring_mode",
}


def test_control_and_tariff_upload_start_off():
    build = namespace_of(
        "config_flow.py", {"_tesla_electric_settings", "_tesla_electric_plan_defaults"},
        **FLOW_NAMES,
    )
    form = build["_tesla_electric_plan_defaults"]("citipower")
    saved = build["_tesla_electric_settings"]("citipower", form)
    assert te.validate_plan(saved) == {}
    assert saved["electricity_provider"] == "tesla_electric"
    assert saved["aemo_region"] == "VIC1"
    assert saved["daily_supply_charge"] == 1.01
    assert saved["monitoring_mode"] is True
    assert saved["auto_sync_enabled"] is False

    form[te.CONF_ALLOW_CONTROL] = True
    assert build["_tesla_electric_settings"]("citipower", form)["monitoring_mode"] is False


def options_flow(options):
    """The real options steps, recording the battery handoff and entry updates."""
    events = []
    names = {"async_step_tesla_electric_options", "async_step_tesla_electric_plan_options"}
    tree = ast.parse((COMPONENT / "config_flow.py").read_text())
    owner = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "PowerSyncOptionsFlow"
    )
    steps = [node for node in owner.body if getattr(node, "name", None) in names]

    async def handoff(hass, entry):
        events.append("handoff")

    async def demand_charges():
        return {"type": "next"}

    namespace = namespace_of(
        "config_flow.py", {"_tesla_electric_settings", "_tesla_electric_plan_defaults"},
        **FLOW_NAMES,
        async_prepare_monitoring_handoff=handoff,
        finish_monitoring_handoff=lambda *args: events.append("finished"),
        _tesla_electric_network_schema=lambda current: current,
        _tesla_electric_plan_schema=lambda values, *units: values,
    )
    module = ast.fix_missing_locations(ast.Module(body=[
        ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
        ast.ClassDef(name="Flow", bases=[], keywords=[], body=steps, decorator_list=[], type_params=[]),
    ], type_ignores=[]))
    exec(compile(module, "config_flow.py", "exec"), namespace)
    flow = namespace["Flow"]()
    flow.config_entry = SimpleNamespace(options=dict(options))
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(
        async_update_entry=lambda entry, options: events.append(options["monitoring_mode"])
    ))
    flow._get_option = lambda key, default=None: options.get(key, default)
    flow._selector_unit = lambda kind=None: kind
    flow.async_show_form = lambda **form: form
    flow.async_step_demand_charge_options = demand_charges
    return flow, events


def submit(flow, network, **changes):
    async def run():
        form = await flow.async_step_tesla_electric_options({te.CONF_NETWORK: network})
        shown = form["data_schema"]
        return shown, await flow.async_step_tesla_electric_plan_options({**shown, **changes})

    return asyncio.run(run())


def test_switching_to_the_plan_releases_the_battery_unless_control_is_accepted():
    amber = {"electricity_provider": "amber", "auto_sync_enabled": True, "monitoring_mode": False}
    flow, events = options_flow(amber)
    shown, result = submit(flow, "ausgrid")
    assert shown[te.CONF_ALLOW_CONTROL] is False
    assert result == {"type": "next"}
    assert events == ["handoff", True, "finished"]
    assert flow._amber_options["monitoring_mode"] is True
    assert flow._amber_options["auto_sync_enabled"] is False

    flow, events = options_flow(amber)
    submit(flow, "ausgrid", **{te.CONF_ALLOW_CONTROL: True})
    assert events == []
    assert flow._amber_options["monitoring_mode"] is False


def test_editing_the_plan_keeps_the_owners_rates_and_choices():
    saved = settings(
        electricity_provider="tesla_electric", daily_supply_charge=1.5,
        auto_sync_enabled=True, monitoring_mode=False,
        **{te.CONF_PEAK_RATE: 61.0, te.CONF_ALLOW_CONTROL: True},
    )
    flow, events = options_flow(saved)
    shown, _ = submit(flow, "ausgrid")
    assert shown[te.CONF_PEAK_RATE] == 61.0
    assert shown["daily_supply_charge"] == 1.5
    assert events == []
    assert flow._amber_options["auto_sync_enabled"] is True
    assert flow._amber_options["monitoring_mode"] is False

    # A different network starts from its own published rates.
    shown, _ = submit(flow, "endeavour")
    assert shown[te.CONF_PEAK_RATE] == 38.90

    _, form = submit(flow, "ausgrid", **{te.CONF_PEAK_WINDOWS: "3pm-9pm"})
    assert form["errors"] == {te.CONF_PEAK_WINDOWS: "tesla_electric_windows"}


@pytest.mark.parametrize("filename", ["strings.json", "translations/en.json"])
def test_owner_is_warned_before_allowing_control(filename):
    strings = json.loads((COMPONENT / filename).read_text())
    for scope, step in (("config", "tesla_electric_plan"), ("options", "tesla_electric_plan_options")):
        text = strings[scope]["step"][step]
        assert "other optimisation programs" in text["description"]
        assert "warranty" in text["description"]
        fields = set(text["data"])
        assert fields == {*te.PLAN_KEYS, "daily_supply_charge", te.CONF_ALLOW_CONTROL} - {te.CONF_NETWORK}
        assert {
            "tesla_electric_network", "tesla_electric_windows",
            "tesla_electric_overlap", "tesla_electric_rate",
        } <= strings[scope]["error"].keys()
