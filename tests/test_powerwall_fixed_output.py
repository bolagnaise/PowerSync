"""Fixed battery watts are distinct from legacy grid-export targets."""
import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_powerwall_battery_dispatch import module, snapshot, config


def fixed_snapshot(*, load=5000, solar=1000, imported=14.9, exported=10,
                   export_rule="battery_ok", **kwargs):
    return snapshot(load_w=load, solar_w=solar, grid_w=load - solar,
                    raw={"config": {"site_info": {
                        "max_site_meter_power_ac": imported,
                        "min_site_meter_power_ac": -exported,
                        "customer_preferred_export_rule": export_rule,
                    }}}, **kwargs)


def fixed_config(**kwargs):
    return config(optimization_max_discharge_w=10000,
                  optimization_max_charge_w=10000,
                  optimization_max_grid_import_w=14900, **kwargs)


@pytest.mark.parametrize("load,solar", [(5000, 1000), (7000, 1000), (3000, 0)])
def test_battery_output_keeps_requested_watts_as_home_and_solar_change(load, solar):
    sample = fixed_snapshot(load=load, solar=solar)
    assert module.battery_watts("discharge", 1800, sample, fixed_config(),
                                target_basis="battery_output") == 1800
    assert module.battery_watts("discharge", 1800, sample, fixed_config(),
                                target_basis="grid_export") == 1800 + load - solar


def test_battery_output_supplies_home_at_zero_native_and_software_export_caps():
    assert module.battery_watts("discharge", 1800, fixed_snapshot(exported=0),
                                fixed_config(optimization_max_grid_export_w=0),
                                target_basis="battery_output") == 1800


@pytest.mark.parametrize("rule", ["never", "pv_only", None])
def test_fixed_home_supply_does_not_enable_battery_export_permission(rule):
    assert module.battery_watts("discharge", 1800, fixed_snapshot(export_rule=rule),
                                fixed_config(), target_basis="battery_output") == 1800
    with pytest.raises(ValueError, match="export"):
        module.battery_watts("discharge", 5000, fixed_snapshot(export_rule=rule),
                             fixed_config(), target_basis="battery_output")


@pytest.mark.parametrize("mode,power,sample,options,reason", [
    ("discharge", 1800, {"load": 1000, "solar": 0, "exported": 0}, {}, "export"),
    ("discharge", 1800, {"imported": 2}, {}, "import"),
    ("discharge", 11000, {}, {}, "discharge"),
    ("charge", 11000, {}, {}, "charge"),
    ("charge", 3000, {"imported": 5}, {}, "import"),
    ("charge", 3000, {}, {"native_ev_unobserved_w": 8000}, "import"),
    ("discharge", 1800, {"soc": 20}, {}, "reserve"),
    ("charge", 1800, {"soc": 100}, {}, "ceiling"),
    ("discharge", 1800, {"grid_status": "SystemIslandedActive"}, {}, "grid"),
])
def test_infeasible_fixed_output_is_rejected_instead_of_retargeted(mode, power, sample, options, reason):
    with pytest.raises(ValueError, match=reason):
        module.battery_watts(mode, power, fixed_snapshot(**sample), fixed_config(**options),
                             target_basis="battery_output")


def test_charge_with_unknown_grid_permission_is_refused():
    with pytest.raises(ValueError, match="Grid charging permission is unavailable"):
        module.battery_watts("charge", 2000, fixed_snapshot(load=1000, solar=5000, grid_charging_enabled=None),
                             fixed_config(), target_basis="battery_output")


# Ticket-172: with grid charging off, a charge target uses spare solar only.
@pytest.mark.parametrize("load,solar,expected", [
    (1000, 5000, -2000),  # surplus above the request: charge at the request
    (1000, 2500, -1500),  # surplus below the request: charge from the surplus only
    (3000, 1000, 0),      # no surplus: hold idle, never import to charge
])
@pytest.mark.parametrize("permission", [False])
def test_charge_without_grid_permission_uses_spare_solar_only(load, solar, expected, permission):
    sample = fixed_snapshot(load=load, solar=solar, grid_charging_enabled=permission)
    watts = module.battery_watts("charge", 2000, sample, fixed_config(), target_basis="battery_output")
    assert watts == expected and math.copysign(1, watts) == (1 if expected == 0 else -1)
    # With permission the exact request is unchanged.
    assert module.battery_watts("charge", 2000, fixed_snapshot(load=load, solar=solar),
                                fixed_config(), target_basis="battery_output") == -2000


@pytest.mark.parametrize("permission", [True, False])
@pytest.mark.parametrize("rule", ["pv_only", "never", None])
def test_charging_is_not_refused_for_solar_export_beyond_the_charge(permission, rule):
    # 5 kW solar, 1 kW load, 1.8 kW charge: 2.2 kW of solar still exports.
    sample = snapshot(load_w=1000, solar_w=5000, grid_w=-2200, grid_charging_enabled=permission,
                      raw={"config": {"site_info": {"max_site_meter_power_ac": 14.9, "min_site_meter_power_ac": -1e9,
                                                     "customer_preferred_export_rule": rule}}})
    options = fixed_config(optimization_max_grid_export_w=0, optimization_allow_battery_export=False)
    assert module.battery_watts("charge", 1800, sample, options, target_basis="battery_output") == -1800
    # An explicit gateway export limit is still enforced.
    with pytest.raises(ValueError, match="export"):
        module.battery_watts("charge", 1800, fixed_snapshot(load=1000, solar=5000, exported=1),
                             fixed_config(), target_basis="battery_output")


@pytest.mark.asyncio
async def test_solar_only_charge_starts_and_follows_solar_without_changing_grid_permission():
    client = SimpleNamespace(
        get_snapshot=AsyncMock(return_value=fixed_snapshot(load=1000, solar=4000, grid_charging_enabled=False)),
        dispatch_battery_power=AsyncMock(return_value=True), resume_battery_operation=AsyncMock(return_value=True))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True, AsyncMock(), AsyncMock())
    try:
        result = await controller.start("charge", 2000, 600, target_basis="battery_output")
        assert result["battery_power_w"] == -2000
        client.get_snapshot.return_value = fixed_snapshot(load=1000, solar=1800, grid_charging_enabled=False)
        assert await controller._write() == -800
        assert controller.grid_charge_restore is None
        assert [call.args[0] for call in client.dispatch_battery_power.await_args_list] == [-2000, -800]
    finally:
        await controller.stop()


def test_fixed_charge_uses_battery_input_and_respects_solar():
    assert module.battery_watts("charge", 2000, fixed_snapshot(load=1000, solar=5000),
                                fixed_config(), target_basis="battery_output") == -2000


@pytest.mark.parametrize("mode", ["charge", "discharge"])
def test_fixed_output_accepts_signed_solar_standby_consumption(mode):
    assert module.battery_watts(mode, 1800, fixed_snapshot(solar=-3),
        fixed_config(), target_basis="battery_output") == (-1800 if mode == "charge" else 1800)


def test_signed_solar_standby_is_preserved_in_site_limit_checks():
    # Three watts of PV standby draw consumes three watts of import headroom.
    with pytest.raises(ValueError, match="import"):
        module.battery_watts("charge", 2000, fixed_snapshot(load=3000, solar=-3, imported=5),
            fixed_config(), target_basis="battery_output")
    assert module.battery_watts("discharge", 5000,
        fixed_snapshot(load=3000, solar=-3, exported=1.998), fixed_config(),
        target_basis="battery_output") == 5000


@pytest.mark.asyncio
async def test_fixed_output_renewal_survives_solar_entering_standby():
    client = SimpleNamespace(get_snapshot=AsyncMock(return_value=fixed_snapshot()),
        dispatch_battery_power=AsyncMock(return_value=True),
        resume_battery_operation=AsyncMock(return_value=True))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True,
        AsyncMock(), AsyncMock())

    async def guarded_write(write, _controlled_export, *, requested_export_w):
        return await write(requested_export_w)

    try:
        await controller.start("discharge", 1800, 600, target_basis="battery_output",
                               guarded_write=guarded_write)
        client.get_snapshot.return_value = fixed_snapshot(solar=-3)
        assert await controller._write() == 1800
        # The unchanged command keeps running without another write.
        assert client.dispatch_battery_power.await_count == 1
        client.get_snapshot.return_value = fixed_snapshot(load=-3)
        with pytest.raises(ValueError, match="coherent.*gateway Home Load: -3 W"):
            await controller._write()
        assert client.dispatch_battery_power.await_count == 1
    finally:
        await controller.stop()


@pytest.mark.parametrize("power", [True, False, None, "1800", float("nan"), float("inf"), -1])
def test_fixed_output_rejects_ambiguous_or_invalid_values(power):
    with pytest.raises((ValueError, TypeError)):
        module.battery_watts("discharge", power, fixed_snapshot(), fixed_config(),
                             target_basis="battery_output")


def test_explicit_zero_output_is_idle_while_legacy_zero_stays_invalid_here():
    assert module.battery_watts("charge", 0, fixed_snapshot(soc=100, grid_charging_enabled=False),
        fixed_config(optimization_allow_grid_charge=False), target_basis="battery_output") == 0
    with pytest.raises(ValueError, match="positive"):
        module.battery_watts("discharge", 0, fixed_snapshot(), fixed_config(), target_basis="grid_export")


@pytest.mark.asyncio
async def test_controller_preserves_basis_and_uses_short_existing_lease():
    client = SimpleNamespace(get_snapshot=AsyncMock(return_value=fixed_snapshot()),
                             dispatch_battery_power=AsyncMock(return_value=True),
                             resume_battery_operation=AsyncMock(return_value=True))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True,
                                              AsyncMock(), AsyncMock())
    try:
        result = await controller.start("discharge", 1800, 600, target_basis="battery_output")
        assert result["power_target_basis"] == "battery_output"
        assert result["requested_power_w"] == 1800
        assert result["battery_power_w"] == 1800
        assert client.dispatch_battery_power.await_args.args == (1800, module.LEASE_SECONDS)
        client.get_snapshot.return_value = fixed_snapshot(load=1000, solar=0, exported=0)
        with pytest.raises(ValueError, match="export"):
            await controller._write()
        assert client.dispatch_battery_power.await_count == 1
    finally:
        await controller.stop()
    client.resume_battery_operation.assert_awaited()


@pytest.mark.parametrize("metadata,sample,reason", [
    ({"native_site_import_cap_w": 0}, {}, "import"),
    ({"native_site_export_cap_w": 0}, {"load": 1000, "solar": 0}, "export"),
    ({"native_site_import_cap_w": 2000}, {}, "import"),
])
def test_fixed_output_respects_recorded_hard_limits_including_zero(metadata, sample, reason):
    with pytest.raises(ValueError, match=reason):
        module.battery_watts("discharge", 1800, fixed_snapshot(**sample), fixed_config(**metadata), target_basis="battery_output")


@pytest.mark.asyncio
async def test_fixed_output_cannot_send_a_lease_beyond_its_absolute_deadline(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    receipts, commands = [], []
    async def dispatch(watts, seconds, *, before_submit, before_write):
        await before_submit(1012)
        before_write()
        commands.append((watts, seconds))
        return True
    async def resume(*, before_submit, before_write):
        assert clock[0] >= 1013
        await before_submit(int(clock[0]) + 12)
        before_write()
        return True
    async def sleep(seconds):
        clock[0] += seconds
    # Only the cleanup awaits the fake clock; don't schedule a renewal task.
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    client = SimpleNamespace(get_snapshot=AsyncMock(return_value=fixed_snapshot()), dispatch_battery_power=dispatch,
        resume_battery_operation=resume)
    async def persist():
        receipts.append((controller.power_acceptance_until, controller.resume_acceptance_until))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True, persist, AsyncMock())
    controller._mode, controller._target_basis = "discharge", "battery_output"
    controller._target, controller._deadline, controller.pending = 1800, 1030, True
    assert await controller._write() == 1800
    assert commands == [(1800, 16)]
    assert commands[0][1] + controller.power_acceptance_until <= controller._deadline
    assert receipts[0] == (1013, 0)
    await controller.stop()
    assert clock[0] >= 1026
    assert receipts[-1] == (1013, 1026)
    assert controller.pending is False


@pytest.mark.asyncio
async def test_short_fixed_window_is_refused_without_a_power_command():
    client = SimpleNamespace(get_snapshot=AsyncMock(return_value=fixed_snapshot()),
        dispatch_battery_power=AsyncMock(return_value=True), resume_battery_operation=AsyncMock(return_value=True))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True, AsyncMock(), AsyncMock())
    with pytest.raises(ValueError, match="expired"):
        await controller.start("discharge", 1800, 1, target_basis="battery_output")
    client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.parametrize("mode", ["charge", "discharge"])
def test_zero_hold_tolerates_negative_gateway_home_load(mode):
    # Ticket-172: an idle hold commands 0 W whatever the home draws, so a
    # slightly negative gateway Home Load reading must not end the hold.
    sample = fixed_snapshot(load=-24.25, solar=0)
    assert module.battery_watts(mode, 0, sample, fixed_config(),
                                target_basis="battery_output") == 0
    if mode == "discharge":
        with pytest.raises(ValueError, match="coherent.*gateway Home Load: -24.25 W"):
            module.battery_watts(mode, 1800, sample, fixed_config(),
                                 target_basis="battery_output")


@pytest.mark.parametrize("permission,expected", [(True, -4000), (False, -4000)])
def test_fixed_charge_tolerates_slightly_negative_gateway_home_load(permission, expected):
    # Ticket-172: a 4000 W charge with over 6 kW PV was refused because the
    # gateway reported Home Load -19 W. Charging counts it as zero load, so
    # site import is overstated and spare solar understated, never the reverse.
    sample = fixed_snapshot(load=-19, solar=6000, grid_charging_enabled=permission)
    assert module.battery_watts("charge", 4000, sample, fixed_config(),
                                target_basis="battery_output") == expected
    # Without grid charging, spare solar excludes the negative reading.
    short = fixed_snapshot(load=-19, solar=3000, grid_charging_enabled=False)
    assert module.battery_watts("charge", 4000, short, fixed_config(),
                                target_basis="battery_output") == -3000
    # The import limit still uses zero load, not the negative reading.
    with pytest.raises(ValueError, match="site import limit"):
        module.battery_watts("charge", 4000, fixed_snapshot(load=-19, solar=0, grid_charging_enabled=True),
                             {**fixed_config(), "optimization_max_grid_import_w": 3990}, target_basis="battery_output")
    # The gateway export limit still sees the raw reading (export 2019 W > 2005 W).
    with pytest.raises(ValueError, match="site export limit"):
        module.battery_watts("charge", 4000, fixed_snapshot(load=-19, solar=6000, exported=2.005,
                             grid_charging_enabled=True), fixed_config(), target_basis="battery_output")
    assert module.battery_watts("charge", 4000, fixed_snapshot(load=-19, solar=6000, exported=2.02,
                                grid_charging_enabled=True), fixed_config(),
                                target_basis="battery_output") == -4000
    # Fixed discharge still refuses the reading: zero load would understate export.
    with pytest.raises(ValueError, match="coherent.*gateway Home Load: -19 W"):
        module.battery_watts("discharge", 1800, sample, fixed_config(),
                             target_basis="battery_output")


@pytest.mark.asyncio
async def test_zero_hold_renewal_survives_negative_gateway_home_load():
    client = SimpleNamespace(get_snapshot=AsyncMock(return_value=fixed_snapshot()),
        dispatch_battery_power=AsyncMock(return_value=True),
        resume_battery_operation=AsyncMock(return_value=True))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True,
        AsyncMock(), AsyncMock())

    async def guarded_write(write, _controlled_export, *, requested_export_w):
        return await write(requested_export_w)

    try:
        await controller.start("discharge", 0, 600, target_basis="battery_output",
                               guarded_write=guarded_write)
        client.get_snapshot.return_value = fixed_snapshot(load=-24.25, solar=0)
        assert await controller._write() == 0
        assert client.dispatch_battery_power.await_count == 1
    finally:
        await controller.stop()


# Ticket-172: "Discharge up to" caps discharge at the requested watts and
# covers only home demand after solar, so rising solar never becomes export.
@pytest.mark.parametrize("load,solar,expected", [
    (5000, 1000, 1800),   # demand above the cap: hold the cap
    (2000, 1000, 1000),   # demand below the cap: cover demand only
    (1000, 4000, 0),      # solar covers the home: battery idles
    (3000, 3000, 0),
])
def test_up_to_output_follows_home_demand_under_its_cap(load, solar, expected):
    sample = fixed_snapshot(load=load, solar=solar)
    assert module.battery_watts("discharge", 1800, sample, fixed_config(),
                                target_basis="battery_output", output_mode="up_to") == expected
    # Fixed power keeps its exact-watts contract unchanged.
    if solar <= load:
        assert module.battery_watts("discharge", 1800, sample, fixed_config(),
                                    target_basis="battery_output") == 1800


@pytest.mark.parametrize("rule", ["never", "pv_only", None])
def test_up_to_output_never_needs_battery_export_permission(rule):
    # Fixed 1800 W with 1000 W solar into a 1000 W home would export; up-to idles.
    sample = fixed_snapshot(load=1000, solar=1000, exported=0, export_rule=rule)
    with pytest.raises(ValueError, match="export"):
        module.battery_watts("discharge", 1800, sample, fixed_config(), target_basis="battery_output")
    assert module.battery_watts("discharge", 1800, sample, fixed_config(optimization_max_grid_export_w=0),
                                target_basis="battery_output", output_mode="up_to") == 0


@pytest.mark.parametrize("rule", ["never", "pv_only", "battery_ok"])
def test_up_to_output_idles_through_solar_surplus_without_export_permission(rule):
    # Solar above load exports on its own; the battery at 0 W adds none, so
    # an unset site limit, no battery-export permission and a zero export
    # setting must not end the operation exactly when it should idle.
    sample = snapshot(load_w=2000, solar_w=6000, grid_w=-4000, raw={"config": {"site_info": {
        "max_site_meter_power_ac": 14.9, "min_site_meter_power_ac": -1e9,
        "customer_preferred_export_rule": rule}}})
    options = fixed_config(optimization_max_grid_export_w=0, optimization_allow_battery_export=False)
    assert module.battery_watts("discharge", 1800, sample, options,
                                target_basis="battery_output", output_mode="up_to") == 0
    # Fixed discharge keeps its existing whole-site check.
    with pytest.raises(ValueError, match="export"):
        module.battery_watts("discharge", 1800, sample, options, target_basis="battery_output")


def test_up_to_output_still_enforces_an_explicit_gateway_export_limit():
    sample = fixed_snapshot(load=2000, solar=6000, exported=1)
    with pytest.raises(ValueError, match="export"):
        module.battery_watts("discharge", 1800, sample, fixed_config(),
                             target_basis="battery_output", output_mode="up_to")
    assert module.battery_watts("discharge", 1800, fixed_snapshot(load=2000, solar=2500, exported=1),
                                fixed_config(), target_basis="battery_output", output_mode="up_to") == 0


def test_up_to_output_treats_negative_gateway_home_load_as_no_demand():
    sample = fixed_snapshot(load=-24.25, solar=0)
    assert module.battery_watts("discharge", 1800, sample, fixed_config(),
                                target_basis="battery_output", output_mode="up_to") == 0


@pytest.mark.parametrize("sample,options,reason", [
    ({"soc": 20}, {}, "reserve"),
    ({}, {"optimization_max_discharge_w": 1000}, "discharge limit"),
    ({"grid_status": "SystemIslandedActive"}, {}, "grid connection"),
])
def test_up_to_output_keeps_fixed_output_safety_refusals(sample, options, reason):
    with pytest.raises(ValueError, match=reason):
        module.battery_watts("discharge", 1800, fixed_snapshot(**sample), {**fixed_config(), **options},
                             target_basis="battery_output", output_mode="up_to")


@pytest.mark.parametrize("mode,basis", [("charge", "battery_output"), ("discharge", "grid_export")])
def test_up_to_output_is_discharge_battery_output_only(mode, basis):
    with pytest.raises(ValueError, match="mode"):
        module.battery_watts(mode, 1800, fixed_snapshot(), fixed_config(),
                             target_basis=basis, output_mode="up_to")


@pytest.mark.asyncio
async def test_up_to_renewal_recomputes_watts_as_solar_changes():
    client = SimpleNamespace(get_snapshot=AsyncMock(return_value=fixed_snapshot(load=5000, solar=1000)),
        dispatch_battery_power=AsyncMock(return_value=True),
        resume_battery_operation=AsyncMock(return_value=True))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True,
        AsyncMock(), AsyncMock())
    exports = []

    async def guarded_write(write, _controlled_export, *, requested_export_w):
        exports.append(requested_export_w)
        return await write(requested_export_w)

    try:
        result = await controller.start("discharge", 1800, 600, target_basis="battery_output",
                                        guarded_write=guarded_write, output_mode="up_to")
        assert result["battery_power_w"] == 1800 and result["output_mode"] == "up_to"
        client.get_snapshot.return_value = fixed_snapshot(load=2000, solar=1500)
        assert await controller._write() == 500
        client.get_snapshot.return_value = fixed_snapshot(load=2000, solar=6000)
        assert await controller._write() == 0
        assert [call.args[0] for call in client.dispatch_battery_power.await_args_list] == [1800, 500, 0]
        assert exports == [0, 0, 0]
    finally:
        await controller.stop()


@pytest.mark.asyncio
async def test_up_to_start_rejects_charge_and_non_output_bases():
    client = SimpleNamespace(get_snapshot=AsyncMock(return_value=fixed_snapshot()),
        dispatch_battery_power=AsyncMock(return_value=True), resume_battery_operation=AsyncMock(return_value=True))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True, AsyncMock(), AsyncMock())
    for mode, basis in (("charge", "battery_output"), ("discharge", "grid_export")):
        with pytest.raises(ValueError, match="mode"):
            await controller.start(mode, 1800, 600, target_basis=basis, output_mode="up_to")
    client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.parametrize("gateway_import", [1e9, 2e9])
# Blank is "no PowerSync limit"; a saved 0 W now means no grid import.
@pytest.mark.parametrize("software_import", [None])
@pytest.mark.parametrize("mode", ["charge", "discharge"])
def test_zero_hold_runs_on_a_site_with_no_import_limit_anywhere(gateway_import, software_import, mode):
    # Ticket 488: many sites have no gateway or PowerSync import limit. A 0 W
    # hold adds no battery import, so there is no limit for it to breach and
    # the full-battery free-import hold must not be refused there.
    sample = fixed_snapshot(soc=100, imported=gateway_import, grid_charging_enabled=True)
    options = config(optimization_max_discharge_w=10000, optimization_max_charge_w=10000,
                     optimization_max_grid_import_w=software_import)
    assert module.battery_watts(mode, 0, sample, options, target_basis="battery_output") == 0


@pytest.mark.parametrize("mode,power", [("charge", 3000), ("discharge", 1800)])
def test_nonzero_fixed_output_still_needs_a_known_import_limit(mode, power):
    sample = fixed_snapshot(soc=50, imported=None, grid_charging_enabled=True)
    options = config(optimization_max_discharge_w=10000, optimization_max_charge_w=10000,
                     optimization_max_grid_import_w=None)
    with pytest.raises(ValueError, match="known site import limit"):
        module.battery_watts(mode, power, sample, options, target_basis="battery_output")


def test_zero_hold_still_respects_a_known_import_limit():
    with pytest.raises(ValueError, match="import"):
        module.battery_watts("charge", 0, fixed_snapshot(load=9000, solar=0, imported=5),
                             fixed_config(), target_basis="battery_output")


def test_zero_hold_without_import_limits_needs_a_readable_gateway_config():
    sample = fixed_snapshot(soc=100, imported=None)
    sample.raw["config"]["site_info"] = "unavailable"
    with pytest.raises(ValueError, match="site limits unavailable"):
        module.battery_watts("charge", 0, sample, config(), target_basis="battery_output")


@pytest.mark.parametrize("site_info", [{}, {"max_site_meter_power_ac": None}, None])
def test_zero_hold_treats_a_missing_gateway_import_field_as_unknown(site_info):
    sample = fixed_snapshot(soc=100)
    if site_info is None:
        del sample.raw["config"]["site_info"]
    else:
        sample.raw["config"]["site_info"] = site_info
    options = config(optimization_max_grid_import_w=None)
    with pytest.raises(ValueError, match="known site import limit"):
        module.battery_watts("charge", 0, sample, options, target_basis="battery_output")


@pytest.mark.parametrize("mode", ["charge", "discharge"])
@pytest.mark.parametrize("rule", ["never", "pv_only", "battery_ok", None])
def test_zero_hold_continues_through_solar_surplus_without_battery_export_permission(mode, rule):
    # Ticket 480: at 05:55 solar passed the home load, and the optimizer's idle
    # hold was refused for "export" although a 0 W battery exports nothing.
    sample = snapshot(load_w=700, solar_w=1500, grid_w=-800, raw={"config": {"site_info": {
        "max_site_meter_power_ac": 14.9, "min_site_meter_power_ac": -1e9,
        "customer_preferred_export_rule": rule}}})
    options = fixed_config(optimization_max_grid_export_w=0, optimization_allow_battery_export=False)
    assert module.battery_watts(mode, 0, sample, options, target_basis="battery_output") == 0


@pytest.mark.parametrize("mode", ["charge", "discharge"])
def test_zero_hold_still_enforces_an_explicit_gateway_export_limit(mode):
    with pytest.raises(ValueError, match="export"):
        module.battery_watts(mode, 0, fixed_snapshot(load=1000, solar=5000, exported=1),
                             fixed_config(), target_basis="battery_output")
    with pytest.raises(ValueError, match="export"):
        module.battery_watts(mode, 0, fixed_snapshot(load=1000, solar=5000),
                             fixed_config(native_site_export_cap_w=1000), target_basis="battery_output")


@pytest.mark.asyncio
async def test_zero_hold_starts_and_renews_as_solar_rises_above_home_load():
    client = SimpleNamespace(
        get_snapshot=AsyncMock(return_value=fixed_snapshot(load=1000, solar=500, export_rule="pv_only")),
        dispatch_battery_power=AsyncMock(return_value=True), resume_battery_operation=AsyncMock(return_value=True))
    controller = module.LocalBatteryDispatch(client, fixed_config, lambda mode: True, AsyncMock(), AsyncMock())
    try:
        await controller.start("charge", 0, 600, target_basis="battery_output")
        client.get_snapshot.return_value = fixed_snapshot(load=700, solar=1500, export_rule="pv_only")
        assert await controller._write() == 0
        assert {call.args[0] for call in client.dispatch_battery_power.await_args_list} == {0}
        client.resume_battery_operation.assert_not_awaited()
    finally:
        await controller.stop()
