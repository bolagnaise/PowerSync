"""A Tesla's battery size comes from its integration, without user input."""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace

import pytest

from conftest import load_power_sync_submodule

PKG = "tesla_vehicle_capacity_pkg"
detect = load_power_sync_submodule("tesla_vehicle_capacity", package=PKG)
capacity = load_power_sync_submodule("automations.ev_vehicle_capacity", package=PKG)

VIN = "5YJTEST0000000001"


class _Hass:
    def __init__(self, reports=(), profiles=None):
        self.saved = 0
        entries = {}
        for domain, data in reports:
            name = "data_coordinator" if domain == "tessie" else "coordinator"
            vehicle = SimpleNamespace(vin=VIN, **{name: SimpleNamespace(data=data)})
            entries.setdefault(domain, []).append(
                SimpleNamespace(runtime_data=SimpleNamespace(vehicles=[vehicle]))
            )
        self.config_entries = SimpleNamespace(async_entries=lambda d: entries.get(d, []))

        async def save():
            self.saved += 1

        store = SimpleNamespace(_data={"vehicle_charging_configs": profiles}, async_save=save)
        self.data = {"power_sync": {"e": {"automation_store": store}}}


FLEET = {"vehicle_config_car_type": "modely", "vehicle_config_trim_badging": "74d",
         "charge_state_battery_level": 62}
TESSIE = {**FLEET, "charge_state_energy_remaining": 48.2}
NESTED = {"vehicle_config": {"car_type": "model3", "trim_badging": "P74D"}}


@pytest.mark.parametrize("domain", ["tesla_fleet", "teslemetry"])
def test_badge_is_read_from_the_integration(domain):
    assert detect.detected_identity(_Hass([(domain, FLEET)]), VIN.lower()) == {
        "vehicle_model": "Model Y", "vehicle_trim": "74d"}


@pytest.mark.parametrize(("package", "trim"), [
    ("MY2025CNPlus", "74d L"), ("MY2021", "74d"), ("", "74d"),
])
def test_model_y_l_is_told_apart_from_other_model_ys(package, trim):
    data = {**FLEET, "vehicle_config_efficiency_package": package}
    found = detect.detected_identity(_Hass([("tesla_fleet", data)]), VIN)
    assert found == {"vehicle_model": "Model Y", "vehicle_trim": trim}
    profile = {"vehicle_id": VIN, "vehicle_model": "Model Y", "vehicle_trim": "74d"}
    assert detect.update_profile(profile, found) is (trim != "74d")


def test_tessie_measures_the_pack_and_nested_reports_work():
    assert detect.detected_identity(_Hass([("tessie", TESSIE)]), VIN)[
        "provider_battery_capacity_kwh"] == 77.7
    assert detect.detected_identity(_Hass([("tesla_fleet", NESTED)]), VIN)["vehicle_model"] == "Model 3"


def _teslemetry(monkeypatch, *, energy="48.2", unit="kWh", level="62", energy_age=3600, level_age=3600):
    """Teslemetry's streamed sensors, each unchanged for the given seconds."""
    now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)

    def state(value, age, unit=None):
        return SimpleNamespace(state=value, last_changed=now - timedelta(seconds=age),
                               attributes={"unit_of_measurement": unit})

    states = {"sensor.energy": state(energy, energy_age, unit), "sensor.level": state(level, level_age, "%")}
    ids = {f"{VIN}-energy_remaining": "sensor.energy", f"{VIN}-charge_state_battery_level": "sensor.level"}
    registry = SimpleNamespace(async_get_entity_id=lambda domain, platform, uid:
                               ids.get(uid) if (domain, platform) == ("sensor", "teslemetry") else None)
    for name, attribute, module in (
        ("homeassistant.helpers", "entity_registry", SimpleNamespace(async_get=lambda _hass: registry)),
        ("homeassistant.util", "dt", SimpleNamespace(utcnow=lambda: now)),
    ):
        monkeypatch.setitem(sys.modules, f"{name}.{attribute}", module)
        parent = sys.modules.get(name) or ModuleType(name)
        monkeypatch.setitem(sys.modules, name, parent)
        monkeypatch.setattr(parent, attribute, module, raising=False)
    hass = _Hass([("teslemetry", FLEET)])
    hass.states = SimpleNamespace(get=states.get)
    return hass, states


@pytest.mark.parametrize("readings", [{}, {"energy": "48200", "unit": "Wh"}])
def test_teslemetry_energy_sensor_measures_the_pack(monkeypatch, readings):
    hass, _states = _teslemetry(monkeypatch, **readings)
    assert detect.detected_identity(hass, VIN) == {
        "vehicle_model": "Model Y", "vehicle_trim": "74d", "provider_battery_capacity_kwh": 77.7}


@pytest.mark.parametrize("readings", [
    {"energy_age": 60}, {"level_age": 60}, {"energy": "unknown"}, {"level": "unavailable"},
    {"unit": "GJ"}, {"level": "20"},
])
def test_unsettled_or_unusable_teslemetry_readings_keep_the_badge(monkeypatch, readings):
    hass, _states = _teslemetry(monkeypatch, **readings)
    assert detect.detected_identity(hass, VIN) == {"vehicle_model": "Model Y", "vehicle_trim": "74d"}


def test_a_measured_size_is_kept_while_the_car_charges(monkeypatch):
    hass, states = _teslemetry(monkeypatch)
    measured = detect.detected_identity(hass, VIN)
    states["sensor.energy"].last_changed += timedelta(seconds=3590)
    assert detect.detected_identity(hass, VIN) == measured


def test_a_turned_off_teslemetry_sensor_keeps_the_badge(monkeypatch):
    hass, states = _teslemetry(monkeypatch)
    del states["sensor.energy"]
    assert detect.detected_identity(hass, VIN) == {"vehicle_model": "Model Y", "vehicle_trim": "74d"}


@pytest.mark.parametrize("data", [
    None, {}, {"vehicle_config_car_type": "cybertruck", "vehicle_config_trim_badging": "74d"},
    {"vehicle_config_car_type": "modely"},
])
def test_unknown_cars_are_not_guessed(data):
    assert detect.detected_identity(_Hass([("tesla_fleet", data)]), VIN) == {}


@pytest.mark.parametrize("vehicle_id", [None, "", "ble_tesla", "generic_ev", "byd_x"])
def test_only_real_vins_are_looked_up(vehicle_id):
    assert detect.detected_identity(_Hass([("tesla_fleet", FLEET)]), vehicle_id) == {}
    assert detect.with_detected_identity(None, VIN, {"a": 1}) == {"a": 1}


@pytest.mark.parametrize("charge", [
    {"energy_remaining": 15, "battery_level": 20}, {"energy_remaining": 0, "battery_level": 80},
    {"energy_remaining": "x", "battery_level": 80}, {"energy_remaining": 48}, {"energy_remaining": 48, "battery_level": 0},
])
def test_poor_readings_are_ignored(charge):
    assert detect.measured_capacity_kwh(charge) is None


@pytest.mark.parametrize(("model", "trim", "kwh"), [
    ("Model Y", "74d", 78), ("Tesla Model 3", "P74D", 78), ("Model 3", "50", 60),
    ("Model S", "100d", 100), ("Model Y", "99d", None), ("Model Y", None, None),
    ("Model 3", "Long Range", 82), ("Model Y", "74d L", 86), ("Model 3", "74d L", None),
])
def test_badge_sizes(model, trim, kwh):
    assert capacity.known_model_capacity_kwh(model, trim) == kwh


def test_saved_values_win_and_gaps_are_filled():
    hass = _Hass([("tessie", TESSIE)])
    merged = detect.with_detected_identity(
        hass, VIN, {"battery_capacity_kwh": 70, "provider_battery_capacity_kwh": 80, "vehicle_trim": None})
    assert merged["provider_battery_capacity_kwh"] == 80
    assert merged["vehicle_trim"] == "74d"
    assert capacity.resolve_ev_battery_capacity(
        manual_capacity_kwh=merged["battery_capacity_kwh"]).battery_capacity_source == "manual"


def test_profiles_are_remembered_once_and_noise_does_not_rewrite_them():
    profiles = [{"vehicle_id": VIN}, {"vehicle_id": "generic_ev"}, "junk"]
    hass = _Hass([("tessie", TESSIE)], profiles)
    entry = SimpleNamespace(entry_id="e")
    assert asyncio.run(detect.async_refresh(hass, entry)) == 1
    assert profiles[0]["provider_battery_capacity_kwh"] == 77.7
    assert profiles[1] == {"vehicle_id": "generic_ev"}
    assert asyncio.run(detect.async_refresh(hass, entry)) == 0
    assert hass.saved == 1
    assert not detect.update_profile(profiles[0], {"provider_battery_capacity_kwh": 78.5})
    assert detect.update_profile(profiles[0], {"provider_battery_capacity_kwh": 80})


def test_another_capacity_sensor_is_left_alone():
    profile = {"vehicle_id": VIN, "provider_battery_capacity_kwh": 70}
    assert not detect.update_profile(profile, {"provider_battery_capacity_kwh": 80})


def test_missing_store_is_harmless():
    hass = _Hass()
    hass.data = {}
    assert asyncio.run(detect.async_refresh(hass, SimpleNamespace(entry_id="e"))) == 0
