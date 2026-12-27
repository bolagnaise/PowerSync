"""The yoziru/ha-tesla-ble integration as a Tesla charging route.

The fake car below copies that integration's contract: entities are keyed by
``<VIN>_<key>``, every entity is rewritten on any update, the time the car was
read lives in ``runtime_data.state_observed_at``, and a service call returns
before the car answers in ``last_command``.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import importlib
from pathlib import Path
import sys
import types
from types import SimpleNamespace

import pytest

from test_ev_ocpp_actions import (  # noqa: F401 - the fixtures apply by import
    _Hass, _State, _bind_actions_to_test_hass_registries,
    _reset_ev_action_module_state, actions,
)

if "power_sync.optimization" not in sys.modules:
    _optimization = types.ModuleType("power_sync.optimization")
    _optimization.__path__ = [str(Path(__file__).resolve().parent.parent
                                  / "custom_components" / "power_sync" / "optimization")]
    sys.modules["power_sync.optimization"] = _optimization

ble = importlib.import_module("power_sync.ha_tesla_ble")
commands = importlib.import_module("power_sync.automations.ha_tesla_ble_commands")
planner = importlib.import_module("power_sync.automations.ev_charging_planner")
recovery = importlib.import_module("power_sync.tesla_ev_recovery")
status = importlib.import_module("power_sync.ha_tesla_ble_status")

VIN = "5YJ3E1EA7NF0000A1"
OTHER = "5YJ3E1EA7NF0000B2"
SWITCH = "switch.tesla_0000a1_charging"
AMPS = "number.tesla_0000a1_charging_amps"
LIMIT = "number.tesla_0000a1_charge_limit"
WAKE = "button.tesla_0000a1_wake_up"
REFRESH = "button.tesla_0000a1_force_refresh_vehicle_data"
TRACKER = "device_tracker.tesla_0000a1_location"
CLOUD_SWITCH = "switch.car_charge"
KEYS = {
    SWITCH: "switch_charging", AMPS: "number_charge_amps", LIMIT: "number_charge_limit",
    WAKE: "button_wake", REFRESH: "button_force_update", TRACKER: "tracker",
    "sensor.tesla_0000a1_charging_state": "sensor_charging_state",
}


class Car:
    """One car behind ha-tesla-ble, answering commands like the integration."""

    def __init__(self, provider="ha_tesla_ble", **charge):
        now = datetime.now(timezone.utc)
        self.answer = "ok"
        self.applies = True
        self.answers_refresh = True
        self.manager = SimpleNamespace(
            vin=VIN, device_name="Tesla 0000A1", last_command=None,
            state_observed_at={"charge_state": now, "vehicle_status": now},
            vehicle_status={"asleep": False},
            charge_state={
                "charging_state": "Stopped", "battery_level": 55, "charge_limit_soc": 80,
                "charger_actual_current": 0, "charger_voltage": 240, "charger_phases": 1,
                "charger_power": 0, "charge_current_request": 16,
                "charge_current_request_max": 32, **charge},
        )
        entities = {
            entity_id: SimpleNamespace(
                entity_id=entity_id, domain=entity_id.split(".")[0], platform="tesla_ble",
                config_entry_id="ble-entry", device_id="ble-device",
                unique_id=f"{VIN}_{key}", disabled_by=None)
            for entity_id, key in KEYS.items()
        }
        self.hass = _Hass([
            _State(SWITCH, "off"), _State(AMPS, "16", {"min": 0, "max": 32}),
            _State(LIMIT, "80", {"min": 50, "max": 100}), _State(WAKE, "unknown"),
            _State(REFRESH, "unknown"), _State(TRACKER, "home"),
            _State("sensor.tesla_0000a1_charging_state", "Stopped", last_reported=now),
        ], entities)
        self.entry = SimpleNamespace(
            entry_id="entry-1", data={"ev_provider": provider}, options={})
        ble_entry = SimpleNamespace(entry_id="ble-entry", runtime_data=self.manager)
        self.hass.config_entries = SimpleNamespace(
            async_get_entry=lambda entry_id: ble_entry if entry_id == "ble-entry" else None,
            async_entries=lambda domain=None: [self.entry] if domain == "power_sync" else [])
        self.hass.data["power_sync"]["entry-1"].update(
            {"entry": self.entry, "setup_generation": 1, "runtime_generation": 1})
        self.hass.services.async_call = self._call
        self.calls = self.hass.services.calls

    def age(self, seconds, group="charge_state"):
        self.manager.state_observed_at[group] = (
            datetime.now(timezone.utc) - timedelta(seconds=seconds))

    def report(self):
        now = datetime.now(timezone.utc)
        self.manager.state_observed_at.update(charge_state=now, vehicle_status=now)

    async def _call(self, domain, service, data, blocking=True):
        self.calls.append((domain, service, data))
        entity_id = data["entity_id"]
        if entity_id == REFRESH:
            if self.answers_refresh:
                self.report()
            return
        if entity_id == WAKE:
            self.manager.vehicle_status["asleep"] = False
            self.report()
            return
        name = {
            (SWITCH, "turn_on"): "Start Charging", (SWITCH, "turn_off"): "Stop Charging",
            (AMPS, "set_value"): "Set Charging Amps", (LIMIT, "set_value"): "Set Charging Limit",
        }.get((entity_id, service))
        if name is None:
            return
        if isinstance(self.answer, Exception):
            raise self.answer
        self.manager.last_command = f"{name}: {self.answer}"
        if self.applies:
            charge = self.manager.charge_state
            if service == "turn_on":
                charge.update(charging_state="Charging", charger_actual_current=16)
            elif service == "turn_off":
                charge.update(charging_state="Stopped", charger_actual_current=0)
            elif entity_id == AMPS:
                charge["charge_current_request"] = data["value"]
            else:
                charge["charge_limit_soc"] = data["value"]

    def sent(self):
        return [(service, data.get("value")) for _, service, data in self.calls
                if data["entity_id"] in (SWITCH, AMPS, LIMIT)]

    def attempts(self):
        ledger = self.hass.data["power_sync"]["entry-1"].get(
            recovery.RECOVERY_KEY, {}).get("vehicles", {}).get(VIN, {})
        return [(item["operation"], item["outcome"], item["route"]["kind"])
                for item in ledger.get("attempts", {}).values()]


@pytest.fixture
def make_car(monkeypatch):
    async def allowed(*_args, **_kwargs):
        return True

    class Store:
        """An empty Home Assistant store, whatever stub another module installed."""

        def __init__(self, *_args, **_kwargs):
            pass

        async def async_load(self):
            return None

        async def async_save(self, _data):
            return None

    monkeypatch.setattr(sys.modules["homeassistant.helpers.storage"], "Store", Store)
    # Other test files reload these modules. Product code imports them when it
    # runs, so point those imports at the copies this file patches.
    for module in (actions, ble, commands, planner, recovery, status):
        monkeypatch.setitem(sys.modules, module.__name__, module)
        package, _, name = module.__name__.rpartition(".")
        monkeypatch.setattr(sys.modules[package], name, module, raising=False)
    monkeypatch.setattr(actions, "bind_vehicle", lambda *_args: None)
    monkeypatch.setattr(actions, "_tesla_transport_authority",
                        lambda *_args, **_kwargs: lambda: True)
    monkeypatch.setattr(actions, "prepare_ev_submission", allowed)
    monkeypatch.setattr(ble, "_POLL_SECONDS", 0.001)
    monkeypatch.setattr(ble, "COMMAND_RESULT_SECONDS", 0.02)
    monkeypatch.setattr(ble, "READBACK_SECONDS", 0.04)

    def build(*args, **kwargs):
        car = Car(*args, **kwargs)
        monkeypatch.setattr(recovery, "_registry", lambda _hass: car.hass.entity_registry)
        return car

    return build


async def _run(car, operation, value=None, **params):
    params = {"vehicle_vin": VIN, **params}
    result = await commands.async_run_command(
        car.hass, car.entry, params, operation, lambda: True, value)
    return result, params


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,value,service", [
    ("start", None, "turn_on"), ("stop", None, "turn_off"),
    ("rate", 10, "set_value"), ("limit", 90, "set_value"),
])
async def test_command_the_car_accepts_leaves_nothing_unresolved(
        make_car, operation, value, service):
    car = make_car()
    assert (await _run(car, operation, value))[0] == (True, True)
    assert car.sent() == [(service, value)]
    assert car.attempts() == []


@pytest.mark.asyncio
async def test_lost_answer_is_settled_by_the_cars_next_report(make_car):
    car = make_car()
    car.answer = "failed (timeout); outcome unknown"
    assert (await _run(car, "start"))[0] == (True, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["ha_tesla_ble", "both"])
async def test_unconfirmed_start_blocks_every_later_start_until_settled(make_car, provider):
    """A Start that may have reached the car must not be repeated on any route."""
    car = make_car(provider)
    car.answer, car.applies = "failed (timeout); outcome unknown", False
    assert (await _run(car, "start"))[0] == (True, None)
    assert car.attempts() == [("start", "sent_unknown", "ha_tesla_ble")]

    route = recovery.get_vehicle_route(car.hass, car.entry, VIN)
    assert route["kind"] == "blocked"
    assert (await _run(car, "start"))[0][1] is False
    assert car.sent() == [("turn_on", None)]
    # Stop is always allowed.
    car.answer, car.applies = "ok", True
    assert (await _run(car, "stop"))[0] == (True, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,value", [("start", None), ("rate", 10)])
async def test_stop_action_stays_local_while_a_command_is_unconfirmed(make_car, operation, value):
    """In Both, the Stop must not depend on a cloud route that may not exist."""
    car = make_car("both")
    car.answer, car.applies = "failed (timeout); outcome unknown", False
    assert (await _run(car, operation, value))[0][1] is None
    assert recovery.get_vehicle_route(car.hass, car.entry, VIN)["kind"] == "blocked"
    car.manager.charge_state.update(charging_state="Charging", charger_actual_current=16)
    car.answer, car.applies = "ok", True
    assert await actions._action_stop_ev_charging(
        car.hass, car.entry, {"vehicle_vin": VIN, "vehicle_id": VIN, "_user_initiated": True}) is True
    assert car.sent()[-1] == ("turn_off", None)


@pytest.mark.asyncio
async def test_unanswered_attempt_expires_only_on_a_newer_report(make_car, monkeypatch):
    car = make_car()
    car.answer, car.applies = "failed (timeout); outcome unknown", False
    await _run(car, "start")
    monkeypatch.setattr(recovery, "_sidecar_ready", lambda _runtime: True)
    ledger = car.hass.data["power_sync"]["entry-1"][recovery.RECOVERY_KEY]["vehicles"][VIN]
    attempt = next(iter(ledger["attempts"].values()))
    submitted = attempt["submitted_epoch"]

    settle = recovery.ha_tesla_ble_settle_at(car.hass, car.entry, VIN)
    assert settle == submitted + recovery.BLE_ATTEMPT_SETTLE_SECONDS
    assert recovery.ha_tesla_ble_report_settles(car.hass, car.entry, VIN, settle) is None
    car.manager.state_observed_at["charge_state"] = datetime.fromtimestamp(
        settle + 1, timezone.utc)
    report = recovery.ha_tesla_ble_report_settles(car.hass, car.entry, VIN, settle)
    assert report["charging_state"] == "stopped" and report["proven_stopped"] is True


@pytest.mark.asyncio
async def test_call_rejected_before_the_radio_is_not_a_pending_command(make_car):
    car = make_car()
    car.answer = RuntimeError("not allowed with this key")
    assert (await _run(car, "start"))[0] == (True, False)
    assert car.attempts() == []


@pytest.mark.asyncio
async def test_failed_start_moves_to_the_next_route_only_in_both(make_car):
    car = make_car("both")
    car.answer, car.applies = "failed (denied)", False
    assert (await _run(car, "start"))[0] == (False, False)
    assert (await _run(make_car(), "start"))[0] == (True, True)


@pytest.mark.asyncio
async def test_full_car_refusal_is_final_and_not_repeated(make_car):
    """Every route would get the same answer from a car that is already full."""
    car = make_car("both", charging_state="Complete")
    car.answer, car.applies = "failed (complete)", False
    (handled, result), params = await _run(car, "start")
    assert (handled, result) == (True, False)
    assert params["_tesla_ble_car_refusal"] == "car refused Start: Complete"
    assert (await _run(car, "start"))[0] == (True, False)
    assert len(car.sent()) == 1
    # The user pressing Start again asks the car again.
    await _run(car, "start", _user_initiated=True)
    assert len(car.sent()) == 2


@pytest.mark.asyncio
async def test_refused_because_already_charging_counts_as_started(make_car):
    car = make_car(charging_state="Charging", charger_actual_current=16)
    car.answer, car.applies = "failed (is_charging)", False
    assert (await _run(car, "start"))[0] == (True, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,refreshes,result", [
    ("failed (Infotainment action failed: not_charging (reason: 0))", False, True),
    ("failed (denied)", True, True),
    ("failed (denied)", False, False),
])
async def test_refused_stop_needs_proof_from_after_the_command(make_car, answer, refreshes, result):
    """The last report may be older than a charge that has started since."""
    car = make_car("both")
    car.answer, car.applies = answer, False
    if not refreshes:
        car.hass.states.get(REFRESH).state = "unavailable"
    assert (await _run(car, "stop"))[0][1] is result


@pytest.mark.asyncio
async def test_charger_without_power_is_the_cars_own_refusal(make_car):
    car = make_car("both", charging_state="NoPower")
    car.answer, car.applies = "failed (denied)", False
    (handled, result), params = await _run(car, "start")
    assert (handled, result) == (True, False)
    assert params["_tesla_ble_car_refusal"] == "car refused Start: NoPower"


@pytest.mark.parametrize("bridge,local", [("off", False), ("unavailable", True), (None, True)])
def test_local_report_serves_a_car_whose_mapped_bridge_is_down(make_car, bridge, local):
    from power_sync import native_rate_telemetry

    car = make_car("both")
    car.entry.data.update(
        tesla_ble_entity_prefix="bridge", tesla_ble_vehicle_mapping=f"{VIN}=bridge")
    if bridge:
        car.hass.states._states["switch.bridge_charger"] = _State("switch.bridge_charger", bridge)
    reading = native_rate_telemetry._ha_tesla_ble_reading(car.hass, car.entry, VIN)
    assert (reading is not None) is local


@pytest.mark.asyncio
async def test_plug_check_without_a_car_still_asks_the_backup_charger(make_car, monkeypatch):
    from power_sync import sigenergy_backup_stop

    async def charging(*_args):
        return True

    monkeypatch.setattr(sigenergy_backup_stop, "unreachable_car_charging", charging)
    monkeypatch.setitem(sys.modules, sigenergy_backup_stop.__name__, sigenergy_backup_stop)
    car = make_car(charging_state="Disconnected")
    assert await planner.is_ev_plugged_in(car.hass, car.entry) is True


@pytest.mark.asyncio
async def test_rate_is_kept_inside_the_cars_range_and_reported(make_car):
    car = make_car()
    _, params = await _run(car, "rate", 40)
    assert car.sent() == [("set_value", 32)]
    assert params["_tesla_entity_range_fallback_amps"] == 32
    assert actions._phase_applied_amps(params, 40) == 32


@pytest.mark.asyncio
async def test_refused_home_import_check_sends_nothing(make_car, monkeypatch):
    async def refused(*_args, **_kwargs):
        return False

    car = make_car()
    monkeypatch.setattr(actions, "prepare_ev_submission", refused)
    assert (await _run(car, "start"))[0] == (True, False)
    assert car.sent() == []


@pytest.mark.asyncio
async def test_unavailable_car_falls_through_in_both_and_fails_alone(make_car):
    for provider, handled in (("both", False), ("ha_tesla_ble", True)):
        car = make_car(provider)
        car.hass.states._states[SWITCH].state = "unavailable"
        assert (await _run(car, "start"))[0] == (handled, False)
        assert car.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("asleep,status_age", [(True, 0), (False, 600)])
async def test_passive_limit_sync_leaves_a_sleeping_car_alone(make_car, asleep, status_age):
    car = make_car("both")
    car.manager.vehicle_status["asleep"] = asleep
    car.age(status_age, "vehicle_status")
    assert (await _run(car, "limit", 90, _target_sync_current=80))[0] == (True, None)
    assert car.calls == []


@pytest.mark.asyncio
async def test_actions_use_the_route_end_to_end(make_car):
    car = make_car()
    params = {"vehicle_vin": VIN, "vehicle_id": VIN, "_user_initiated": True}
    assert await actions._action_set_ev_charging_amps(
        car.hass, car.entry, {**params, "amps": 10}) is True
    assert await actions._action_set_ev_charge_limit(
        car.hass, car.entry, {**params, "percent": 90}) is True
    assert await actions._action_start_ev_charging(car.hass, car.entry, dict(params)) is True
    assert await actions._action_stop_ev_charging(car.hass, car.entry, dict(params)) is True
    assert car.sent() == [
        ("set_value", 10), ("set_value", 90), ("turn_on", None), ("turn_off", None)]


@pytest.mark.asyncio
async def test_automatic_stop_is_skipped_for_a_car_proven_idle(make_car):
    car = make_car()
    car.manager.vehicle_status["asleep"] = True
    assert await actions._action_stop_ev_charging(
        car.hass, car.entry, {"vehicle_vin": VIN, "vehicle_id": VIN}) is True
    assert car.calls == []


def test_other_control_methods_never_use_the_integration(make_car):
    for provider in ("fleet_api", "tesla_ble", "teslemetry_bt"):
        car = make_car(provider)
        assert ble.configured_vins(car.hass, car.entry.data) == []
        assert ble.entry_reading(car.hass, car.entry, VIN) is None
        assert ble.domain_reading(car.hass, VIN) is None
        assert status.status_rows(car.hass, car.entry) == []


def test_entities_resolve_only_for_the_exact_vin(make_car):
    car = make_car()
    assert ble.resolve_vehicle(car.hass, VIN).command_entity("rate") == AMPS
    assert ble.resolve_vehicle(car.hass, OTHER) is None
    assert ble.configured_vehicle(car.hass, car.entry.data, None).vin == VIN
    assert ble.configured_vehicle(car.hass, {"ev_provider": "both"}, None) is None
    # The same VIN on two devices is ambiguous.
    car.hass.entity_registry.entities[LIMIT].device_id = "second"
    assert ble.resolve_vehicle(car.hass, VIN) is None


@pytest.mark.parametrize("charge_age,asleep", [(5, False), (60, True)])
def test_newer_charging_report_overrides_an_older_asleep_status(make_car, charge_age, asleep):
    car = make_car(charging_state="Charging", charger_actual_current=16, charger_power=4)
    car.manager.vehicle_status["asleep"] = True
    car.age(30, "vehicle_status")
    car.age(charge_age)
    reading = ble.entry_reading(car.hass, car.entry, VIN)
    assert (reading.asleep_now, reading.is_charging) == (asleep, not asleep)
    assert (ble.stop_report(reading) is not None) is asleep
    assert status.power_by_vin(car.hass, car.entry)[VIN][0] == (0.0 if asleep else 4.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("vehicle_id,age,amps", [(VIN, 5, 16.0), ("_default", 5, 16.0), (VIN, 3600, None)])
async def test_phase_limits_subtract_only_a_fresh_measured_current(make_car, vehicle_id, age, amps):
    car = make_car(charging_state="Charging", charger_actual_current=16, charger_power=4)
    car.age(age)
    assert await actions._observed_owned_charge_amps(
        car.hass, car.entry, vehicle_id, {"charger_type": "tesla"}) == amps


def test_old_report_is_not_made_fresh_by_a_rewritten_entity(make_car):
    """Home Assistant's timestamps move on every Bluetooth signal change."""
    car = make_car(charging_state="Charging", charger_actual_current=16, charger_power=4)
    car.age(3600)
    registration = car.hass.entity_registry.async_get(AMPS)
    at = ble.setting_observed_at(car.hass, registration)
    assert datetime.now(timezone.utc).timestamp() - at > 3500
    row, = status.status_rows(car.hass, car.entry)
    assert (row["is_charging"], row["ev_power_kw"], row["power_available"]) == (False, 0.0, False)
    assert ble.charging_now(car.hass, car.entry, VIN) is False
    car.manager.state_observed_at.clear()
    assert ble.setting_observed_at(car.hass, registration) == 0.0


@pytest.mark.asyncio
async def test_out_of_range_is_unknown_and_never_away(make_car):
    car = make_car()
    assert await planner.get_ev_location(car.hass, car.entry, VIN) == "home"
    car.hass.data["power_sync"].pop("_ev_location_cache", None)
    car.hass.states._states[TRACKER].state = "not_home"
    assert await planner.get_ev_location(car.hass, car.entry, VIN) == "unknown"


@pytest.mark.asyncio
async def test_planner_reads_the_car(make_car):
    car = make_car(charging_state="Charging", charger_actual_current=16, charger_power=4)
    assert await planner.get_ev_battery_level(car.hass, car.entry, VIN) == 55
    assert await planner.is_ev_plugged_in(car.hass, car.entry, VIN) is True
    assert await planner.is_ev_actively_charging(car.hass, car.entry, VIN) is True
    assert await actions._get_observed_ev_power_reading_kw(car.hass, VIN, {}) == (4.0, True)
    vehicle, = await planner.discover_all_tesla_vehicles(car.hass, car.entry)
    assert (vehicle["vin"], vehicle["source"]) == (VIN, "ha_tesla_ble")
    car.manager.charge_state["charging_state"] = "Disconnected"
    assert await planner.is_ev_plugged_in(car.hass, car.entry, VIN) is False


def test_sleeping_car_keeps_its_plug_and_battery_but_draws_nothing(make_car):
    car = make_car(charging_state="Charging", charger_actual_current=16, charger_power=4)
    car.age(7200)
    car.manager.vehicle_status["asleep"] = True
    assert ble.entry_reading(car.hass, car.entry, VIN).is_charging is False
    row, = status.status_rows(car.hass, car.entry, include_control_evidence=True)
    assert row["telemetry_state"] == "asleep"
    assert (row["is_connected"], row["is_charging"], row["ev_soc"]) == (True, False, 55)
    assert (row["ev_power_kw"], row["power_available"]) == (0.0, True)
    assert row["_boost_charging_state_evidence"]["known"] is False
    assert ble.stop_report(ble.entry_reading(car.hass, car.entry, VIN))[
        "charging_state"] == "asleep"


@pytest.mark.parametrize("state,amps,proven", [
    ("Stopped", 0, True), ("Complete", 0, True), ("Disconnected", None, True),
    ("Stopped", 12, False), ("Stopped", None, False), ("Charging", 0, False),
])
def test_stop_report_needs_a_stopped_state_and_no_draw(make_car, state, amps, proven):
    car = make_car(charging_state=state, charger_actual_current=amps,
                   charger_power=None if amps is None else 0)
    report = ble.stop_report(ble.entry_reading(car.hass, car.entry, VIN))
    assert (report is not None) is proven


@pytest.mark.parametrize("text,outcome", [
    ("Start Charging: ok", "accepted"), ("Start Charging: skipped", "not_sent"),
    ("Start Charging: failed (complete)", "refused"),
    ("Start Charging: failed (timeout); outcome unknown", "unknown"),
    ("Start Charging: pending", None), ("Stop Charging: ok", None), (None, None),
])
def test_command_result_text(text, outcome):
    result = ble.parse_last_command(text, "start")
    assert (result.outcome if result else None) == outcome


@pytest.mark.asyncio
async def test_wake_waits_until_the_car_is_awake(make_car):
    car = make_car()
    car.manager.vehicle_status["asleep"] = True
    vehicle = ble.resolve_vehicle(car.hass, VIN)
    assert await ble.async_wake(car.hass, vehicle, timeout=1) is True
    assert [call[2]["entity_id"] for call in car.calls] == [WAKE]
    assert await ble.async_wake(car.hass, vehicle, timeout=1) is True
    assert len(car.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("known", [True, False])
async def test_refresh_ends_as_soon_as_the_car_answers(make_car, known):
    car = make_car()
    if not known:
        car.manager.state_observed_at.pop("charge_state")
    vehicle = ble.resolve_vehicle(car.hass, VIN)
    # The timeout is far beyond what the test run allows, so only an answer ends it.
    assert await asyncio.wait_for(
        ble.async_refresh(car.hass, vehicle, max_age=0, timeout=60), 2) is True
    car.answers_refresh = False
    assert await ble.async_refresh(car.hass, vehicle, max_age=0, timeout=0.02) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,value", [("rate", 10), ("limit", 90)])
@pytest.mark.parametrize("request_id", [{}, {"vehicle_id": "_default"}])
async def test_request_without_a_car_reaches_the_only_car(
        make_car, operation, value, request_id):
    car = make_car()
    params = dict(request_id)
    assert await commands.async_run_command(
        car.hass, car.entry, params, operation, lambda: True, value) == (True, True)
    assert car.sent() == [("set_value", value)]
    assert params["vehicle_vin"] == VIN


@pytest.mark.parametrize("amps,proven", [(12, False), (0, True)])
def test_settling_a_lost_command_proves_a_stop_only_without_draw(make_car, amps, proven):
    car = make_car(charger_actual_current=amps, charger_power=3 if amps else 0)
    settle_at = datetime.now(timezone.utc).timestamp() - 30
    report = recovery.ha_tesla_ble_report_settles(car.hass, car.entry, VIN, settle_at)
    assert (report["charging_state"], report["proven_stopped"]) == ("stopped", proven)


@pytest.mark.parametrize("asleep,age,charging", [
    (False, 5, True), (True, 5, False), (False, 3600, False)])
def test_physical_snapshot_ignores_a_retained_charging_report(make_car, asleep, age, charging):
    car = make_car(charging_state="Charging", charger_actual_current=16, charger_power=4)
    car.hass.states._states.pop("sensor.tesla_0000a1_charging_state")
    car.age(age)
    car.manager.vehicle_status["asleep"] = asleep
    snapshot = actions._tesla_physical_charging_snapshot(
        car.hass, car.entry, VIN, {"vehicle_vin": VIN})
    assert snapshot["charging"] is charging
    assert bool(snapshot["measurements"]) is charging


@pytest.mark.asyncio
async def test_no_wake_refresh_needs_a_recent_awake_report(make_car):
    """An old "awake" may be from before the car fell asleep."""
    car = make_car()
    vehicle = ble.resolve_vehicle(car.hass, VIN)
    car.age(600, "vehicle_status")
    assert await ble.async_refresh(car.hass, vehicle, max_age=0, timeout=1, wake=False) is False
    assert car.calls == []
    car.age(30, "vehicle_status")
    assert await ble.async_refresh(car.hass, vehicle, max_age=0, timeout=1, wake=False) is True


@pytest.mark.asyncio
async def test_managed_charging_uses_the_chargers_real_limit(make_car):
    car = make_car()
    limit = await actions._resolve_tesla_active_charger_capability(
        car.hass, car.entry, VIN, configured_max_amps=32)
    assert (limit["max_charge_amps"], limit["capability_known"]) == (32, True)
    assert (limit["voltage"], limit["phases"]) == (240, 1)

    car.manager.charge_state["charge_current_request_max"] = 10
    limit = await actions._resolve_tesla_active_charger_capability(
        car.hass, car.entry, VIN, configured_max_amps=32)
    assert limit["max_charge_amps"] == 10

    car.manager.charge_state["charging_state"] = "Disconnected"
    limit = await actions._resolve_tesla_active_charger_capability(
        car.hass, car.entry, VIN, configured_max_amps=32)
    assert (limit["max_charge_amps"], limit["max_charge_amps_source"]) == (5, "safe_unplugged")


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["failed (timeout); outcome unknown", "failed (denied)"])
async def test_stop_is_not_confirmed_while_the_car_still_draws(make_car, answer):
    """A Stopped state with 12 A and 3 kW contradicts itself."""
    car = make_car(charging_state="Stopped", charger_actual_current=12, charger_power=3)
    car.answer, car.applies = answer, False
    (_, result), _ = await _run(car, "stop")
    assert result is not True
    if "unknown" in answer:
        assert car.attempts() == [("stop", "sent_unknown", "ha_tesla_ble")]


@pytest.mark.asyncio
async def test_stopped_state_does_not_hide_a_measured_draw(make_car):
    car = make_car(charging_state="Stopped", charger_actual_current=12, charger_power=3)
    row, = status.status_rows(car.hass, car.entry, include_control_evidence=True)
    assert (row["ev_power_kw"], row["power_available"]) == (3.0, True)
    assert row["_boost_charging_state_evidence"]["known"] is False
    assert await actions._get_observed_ev_power_reading_kw(car.hass, VIN, {}) == (3.0, True)


def test_app_list_adds_or_merges_the_car(make_car):
    car = make_car("both")
    vehicles, merged = [], []
    status.merge_app_vehicles(car.hass, car.entry, vehicles, lambda *_args: merged.append(1))
    assert [(row["id"], row["charging_state"], row["is_plugged_in"]) for row in vehicles] == [
        (VIN, "Stopped", True)]
    status.merge_app_vehicles(
        car.hass, car.entry, vehicles, lambda old, new: merged.append((old["vin"], new["vin"])))
    assert len(vehicles) == 1 and merged == [(VIN, VIN)]


def test_automation_trigger_does_not_read_out_of_range_as_away(make_car):
    car = make_car(charging_state="Charging", charger_actual_current=16)
    car.hass.states._states[TRACKER].state = "not_home"
    state = status.trigger_state(
        car.hass, car.entry, "sensor.tesla_0000a1_charging_state")
    assert (state["location"], state["is_charging"]) == ("unknown", True)
    assert status.trigger_state(car.hass, car.entry, "sensor.other_charging_state") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["ha_tesla_ble", "both"])
async def test_charger_backup_stop_waits_until_the_car_is_out_of_range(make_car, provider):
    """The Sigenergy charger is stopped only when no route reaches the car."""
    from power_sync.sigenergy_backup_stop import car_unreachable

    car = make_car(provider)
    assert await car_unreachable(car.hass, car.entry, VIN) is False
    for entity_id in (SWITCH, AMPS, LIMIT, WAKE, REFRESH):
        car.hass.states.get(entity_id).state = "unavailable"
    assert await car_unreachable(car.hass, car.entry, VIN) is True


@pytest.mark.asyncio
async def test_start_undoes_a_charger_backup_stop_first(make_car, monkeypatch):
    """A charger PowerSync stopped would otherwise give the started car no power."""
    from power_sync import sigenergy_backup_stop

    car = make_car()
    released = []

    async def release(_hass, entry):
        released.append((entry, list(car.sent())))

    monkeypatch.setattr(sigenergy_backup_stop, "async_release_backup_stop", release)
    monkeypatch.setitem(sys.modules, sigenergy_backup_stop.__name__, sigenergy_backup_stop)
    assert await actions._action_start_ev_charging(
        car.hass, car.entry, {"vehicle_vin": VIN, "vehicle_id": VIN, "_user_initiated": True}) is True
    assert released == [(car.entry, [])]
    assert car.sent() == [("turn_on", None)]
