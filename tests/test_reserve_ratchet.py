"""Regression: PowerSync must not adopt its own pulse/restore writes as the
hardware backup reserve (the 1%-at-a-time "ratchet").

Tesla's reserve readback lags a write, so after discharge (0%) -> final reserve
pulse (target+1) -> restore (target) the readback shows the pulse value. That
stale value used to be adopted as the user's hardware reserve.
"""

from __future__ import annotations

import asyncio

import pytest

from test_battery_export_allowed_slots import opt_module as _opt_module_fixture
from test_reserve_source_of_truth import (
    _bc_module,
    _execute_coordinator,
    _FakeBatteryWithTrust,
    _self_consumption_action,
)

opt_module = _opt_module_fixture

TARGET = 5


class _LaggingBattery(_FakeBatteryWithTrust):
    """Reports a configurable (stale) value and accepts reserve writes."""

    def __init__(self, percent, trust):
        super().__init__(percent, trust)
        self.writes = []

    async def set_backup_reserve(self, percent, **_kwargs):
        self.writes.append(percent)
        return True


def _coordinator(opt_module, battery):
    coordinator = _execute_coordinator(opt_module, battery)
    coordinator._startup_backup_reserve = TARGET
    coordinator._startup_backup_reserve_source = "hardware backup reserve setting"
    coordinator._manual_backup_reserve = TARGET / 100
    coordinator._auto_apply_reserve_enabled = False
    return coordinator


def _run(coordinator):
    asyncio.run(coordinator._execute_optimizer_action(_self_consumption_action()))


def _simulate_return_cycle(coordinator, battery, bc, lagged_readback):
    """One discharge -> pulse -> restore sequence as PowerSync writes it."""
    for value in (0, TARGET + 1, TARGET):
        bc.record_reserve_write(coordinator.hass, value)
    battery.percent = lagged_readback  # cloud still reports the pulse value
    coordinator._last_executed_action = "self_consumption"
    _run(coordinator)


def test_lagging_pulse_readback_never_ratchets_hardware_reserve(opt_module):
    bc = _bc_module()
    battery = _LaggingBattery(TARGET, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)

    for _ in range(30):  # ~30 export/self-consumption returns on 14 Dec
        _simulate_return_cycle(coordinator, battery, bc, TARGET + 1)
        assert coordinator._startup_backup_reserve == TARGET
        assert coordinator._startup_backup_reserve_source == "hardware backup reserve setting"


def test_ratchet_reproduces_without_write_tracking(opt_module, monkeypatch):
    """Guards the test above: with the write check disabled the value drifts."""
    bc = _bc_module()
    monkeypatch.setattr(opt_module, "was_reserve_recently_written", lambda *_: False)
    battery = _LaggingBattery(TARGET, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)

    _simulate_return_cycle(coordinator, battery, bc, TARGET + 1)

    assert coordinator._startup_backup_reserve == TARGET + 1
    assert coordinator._startup_backup_reserve_source == "trusted battery backup reserve"


def test_user_raised_reserve_is_still_adopted_after_our_own_writes(opt_module):
    bc = _bc_module()
    battery = _LaggingBattery(TARGET, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    _simulate_return_cycle(coordinator, battery, bc, TARGET)

    battery.percent = 30  # user sets 30% in the Tesla app; PowerSync never wrote 30
    _run(coordinator)

    assert coordinator._startup_backup_reserve == 30
    assert coordinator._startup_backup_reserve_source == "trusted battery backup reserve"


def test_own_write_is_adoptable_again_after_window_expires(opt_module, monkeypatch):
    bc = _bc_module()
    battery = _LaggingBattery(TARGET + 1, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    bc.record_reserve_write(coordinator.hass, TARGET + 1)

    _run(coordinator)
    assert coordinator._startup_backup_reserve == TARGET  # recent own write

    real_monotonic = bc.time.monotonic
    monkeypatch.setattr(
        bc.time,
        "monotonic",
        lambda: real_monotonic() + bc.RECENT_RESERVE_WRITE_WINDOW_SECONDS + 1,
    )
    _run(coordinator)  # same reading now persists beyond the window: user's choice
    assert coordinator._startup_backup_reserve == TARGET + 1


def test_tesla_cloud_reserve_write_records_the_value(opt_module):
    """Every Tesla reserve write (pulse, restore, discharge 0%) goes through
    _tesla_force_set_backup_reserve_cloud; it must record what it wrote."""
    import ast
    import logging
    from pathlib import Path
    from types import SimpleNamespace as NS

    bc = _bc_module()
    source = (
        Path(__file__).resolve().parents[1] / "custom_components/power_sync/__init__.py"
    ).read_text(encoding="utf-8")
    node = next(
        n for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_tesla_force_set_backup_reserve_cloud"
    )

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self):
            return {"response": {"backup_reserve_percent": 6}}

    class Session:
        def post(self, url, **kwargs):
            return Response()

        def get(self, url, **kwargs):
            return Response()

    hass = NS(data={})
    env = {
        "__name__": "power_sync",
        "__package__": "power_sync",
        "hass": hass,
        "entry": NS(entry_id="entry", data={}),
        "CONF_FLEET_API_BASE_URL": "base",
        "get_tesla_api_base_url": lambda *args: "https://example.invalid",
        "aiohttp": NS(ClientTimeout=lambda **kw: None, ClientError=RuntimeError),
        "_LOGGER": logging.getLogger(__name__),
    }

    async def _confirm(*args, **kwargs):
        return True

    env["_tesla_force_confirm_backup_reserve"] = _confirm
    module = ast.Module(body=[node], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<reserve cloud write>", "exec"), env)

    assert asyncio.run(
        env["_tesla_force_set_backup_reserve_cloud"](
            Session(), "site", "token", "fleet", TARGET + 1, reason="final reserve pulse"
        )
    )
    assert bc.was_reserve_recently_written(hass, TARGET + 1)
    assert not bc.was_reserve_recently_written(hass, 30)


@pytest.mark.parametrize(
    "hold_attr, hold_value",
    [("_idle_hold_reserve", 40), ("_pre_idle_backup_reserve", TARGET)],
)
def test_idle_hold_reserve_is_not_adopted(opt_module, hold_attr, hold_value):
    bc = _bc_module()
    battery = _LaggingBattery(40, bc.ReserveTrust.CLOUD_FRESH)  # reserve held at SOC
    coordinator = _coordinator(opt_module, battery)
    setattr(coordinator, hold_attr, hold_value)

    _run(coordinator)

    assert coordinator._startup_backup_reserve == TARGET


def _expire_write_window(bc, monkeypatch):
    real_monotonic = bc.time.monotonic
    monkeypatch.setattr(
        bc.time,
        "monotonic",
        lambda: real_monotonic() + bc.RECENT_RESERVE_WRITE_WINDOW_SECONDS + 1,
    )


def _pulse_restore(coordinator, bc, target):
    """Record a force-charge restore as PowerSync performs it: pulse, then exact."""
    bc.record_reserve_write(coordinator.hass, target + 1)
    bc.record_reserve_write(coordinator.hass, target)
    bc.record_reserve_pulse(coordinator.hass, coordinator.entry_id, target + 1, target)


def test_persistent_pulse_echo_never_ratchets_after_window(opt_module, monkeypatch):
    """Ticket 480: PowerSync restored 6%, the Tesla app shows 6%, but Tesla
    site_info kept reporting the 7% pulse for hours. That echo must neither
    become the restore target (7 -> 8 -> ...) nor trigger repeated rewrites."""
    bc = _bc_module()
    battery = _LaggingBattery(TARGET + 1, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    _pulse_restore(coordinator, bc, TARGET)
    _expire_write_window(bc, monkeypatch)

    for _ in range(5):
        _run(coordinator)

    assert coordinator._startup_backup_reserve == TARGET
    assert coordinator._startup_backup_reserve_source == "hardware backup reserve setting"
    assert battery.writes == []


def test_pulse_echo_reproduces_ratchet_without_marker(opt_module, monkeypatch):
    """Guards the test above: without the pulse marker the echo is adopted."""
    bc = _bc_module()
    monkeypatch.setattr(opt_module, "is_reserve_pulse_echo", lambda *_: False)
    battery = _LaggingBattery(TARGET + 1, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    _pulse_restore(coordinator, bc, TARGET)
    _expire_write_window(bc, monkeypatch)

    _run(coordinator)

    assert coordinator._startup_backup_reserve == TARGET + 1


def test_user_change_to_pulse_value_is_adopted_after_reading_changed(
    opt_module, monkeypatch
):
    bc = _bc_module()
    battery = _LaggingBattery(TARGET, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    _pulse_restore(coordinator, bc, TARGET)
    _expire_write_window(bc, monkeypatch)

    _run(coordinator)  # site_info caught up to the target: the echo has ended
    battery.percent = TARGET + 1  # later, user sets target+1 in the Tesla app
    _run(coordinator)

    assert coordinator._startup_backup_reserve == TARGET + 1


def test_other_entry_reading_does_not_clear_this_entrys_pulse_echo(opt_module):
    bc = _bc_module()
    hass = type("H", (), {"data": {}})()
    bc.record_reserve_pulse(hass, "entry-a", TARGET + 1, TARGET)
    bc.record_reserve_pulse(hass, "entry-b", 21, 20)

    assert not bc.is_reserve_pulse_echo(hass, "entry-b", 20, 20)  # B caught up
    assert bc.is_reserve_pulse_echo(hass, "entry-a", TARGET + 1, TARGET)
    assert not bc.is_reserve_pulse_echo(hass, "entry-c", TARGET + 1, TARGET)


def test_reserve_stuck_at_full_pulse_is_still_reapplied(opt_module):
    """An 80% target pulses to 100%. A failed exact restore leaves 100%, which
    blocks discharge, so it must never be treated as a harmless echo."""
    bc = _bc_module()
    battery = _LaggingBattery(100, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    coordinator._startup_backup_reserve = 80
    bc.record_reserve_pulse(coordinator.hass, coordinator.entry_id, 100, 80)

    assert not bc.is_reserve_pulse_echo(coordinator.hass, coordinator.entry_id, 100, 80)
    _run(coordinator)

    assert coordinator._startup_backup_reserve == 80


class _HoldBattery(_LaggingBattery):
    """Tesla battery whose optimizer hold raises the reserve."""

    async def set_tesla_idle_hold(self, reserve):
        self.percent = reserve
        return True


def _hold_then_release(coordinator, battery, bc, monkeypatch, soc=0.33):
    """Hold at the battery level for longer than the write window, then end it."""

    async def _battery_state():
        return soc, 13500

    coordinator._get_battery_state = _battery_state
    assert asyncio.run(coordinator._set_idle_hold_mode(battery)) is True
    assert battery.percent == int(soc * 100)
    _expire_write_window(bc, monkeypatch)
    assert asyncio.run(coordinator._restore_pre_idle_backup_reserve(battery)) is True
    assert battery.writes == [TARGET]
    assert coordinator._idle_hold_reserve is None


def test_ended_hold_reserve_is_never_adopted(opt_module, monkeypatch):
    """Ticket 206: a 33% hold was still reported after it ended, so 33% replaced
    the user's 5% as the restore target for two days."""
    bc = _bc_module()
    battery = _HoldBattery(TARGET, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    _hold_then_release(coordinator, battery, bc, monkeypatch)
    _expire_write_window(bc, monkeypatch)  # long after the release as well

    battery.writes.clear()
    _run(coordinator)

    assert coordinator._startup_backup_reserve == TARGET
    assert coordinator._startup_backup_reserve_source == "hardware backup reserve setting"
    assert battery.writes == [TARGET]  # a hold really left behind is put back


def test_ended_hold_reproduces_adoption_without_hold_tracking(opt_module, monkeypatch):
    """Guards the test above: without the hold record 33% is adopted."""
    bc = _bc_module()
    monkeypatch.setattr(opt_module, "is_reserve_hold_leftover", lambda *_: False)
    battery = _HoldBattery(TARGET, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    _hold_then_release(coordinator, battery, bc, monkeypatch)
    _expire_write_window(bc, monkeypatch)

    _run(coordinator)

    assert coordinator._startup_backup_reserve == 33


def test_hold_value_returning_soon_after_release_is_not_adopted(opt_module, monkeypatch):
    """Tesla can report the target once and then the held value again."""
    bc = _bc_module()
    battery = _HoldBattery(TARGET, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    _hold_then_release(coordinator, battery, bc, monkeypatch)

    battery.percent = TARGET
    _run(coordinator)
    battery.percent = 33
    _run(coordinator)

    assert coordinator._startup_backup_reserve == TARGET


def test_user_change_to_an_old_hold_value_is_adopted(opt_module, monkeypatch):
    bc = _bc_module()
    battery = _HoldBattery(TARGET, bc.ReserveTrust.CLOUD_FRESH)
    coordinator = _coordinator(opt_module, battery)
    _hold_then_release(coordinator, battery, bc, monkeypatch)

    battery.percent = TARGET
    _run(coordinator)  # the hold is seen to be gone
    _expire_write_window(bc, monkeypatch)
    battery.percent = 33  # later, the user sets 33% in the Tesla app
    _run(coordinator)

    assert coordinator._startup_backup_reserve == 33


def test_hold_record_is_kept_per_entry(opt_module):
    bc = _bc_module()
    hass = _execute_coordinator(opt_module, None).hass
    bc.record_reserve_hold(hass, "entry-1", 33)

    assert not bc.is_reserve_hold_leftover(hass, "entry-2", 33)
    assert bc.is_reserve_hold_leftover(hass, "entry-1", 33)
