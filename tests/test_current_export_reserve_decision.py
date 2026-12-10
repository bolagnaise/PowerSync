"""Current controller reserve decisions must describe existing execution only."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from test_battery_export_allowed_slots import (
    _api_action,
    _execution_coordinator,
    _observe_previous_grid_charge,
    _FakeBattery,
    opt_module as _opt_module_fixture,
)

opt_module = _opt_module_fixture
NOW = datetime(2026, 10, 9, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def clock(opt_module, monkeypatch):
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: clock.now)
    monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: clock.now)
    return clock


def _controller(opt_module, *, soc=0.30, projected=0.18, active=False, targetless=False, battery=None, slots=1):
    battery = battery or _FakeBattery(self_consumption_result=True, restore_normal_result=True)
    coordinator = _execution_coordinator(opt_module, battery, soc=soc)
    coordinator.battery_system = "tesla" if targetless else "goodwe"
    coordinator._enabled = True
    coordinator._last_update_time = NOW
    coordinator._last_executed_action = "export"
    coordinator._optimizer = SimpleNamespace(efficiency=0.92)
    coordinator._config.backup_reserve = 0.20
    actions = [
        _api_action(NOW + timedelta(minutes=5 * idx), "export", 5000, projected)
        for idx in range(slots)
    ]
    coordinator._current_schedule = SimpleNamespace(
        actions=actions,
        to_api_response=lambda: {
            "timestamps": [action.timestamp.isoformat() for action in actions],
            "soc": [action.soc for action in actions],
            "actions": [action.action for action in actions],
        },
    )
    reads = []

    async def _battery_state():
        reads.append(True)
        return soc, 13500

    coordinator._get_battery_state = _battery_state
    if active:
        coordinator._set_optimizer_force_state("discharge", slots * 5, 5000)
    return coordinator, battery, actions, reads


def _decision(coordinator, **overrides):
    args = {
        "is_stale": False,
        "monitoring_mode": False,
        "force_state": coordinator._get_active_force_state(),
        "plan_snapshot_id": "current-plan",
    }
    args.update(overrides)
    return coordinator._current_export_reserve_decision(coordinator._get_current_action(), **args)


def _run(coordinator, action):
    asyncio.run(coordinator._execute_optimizer_action(action))


def test_solplanet_live_power_changes_do_not_replace_optimizer_schedule(
    opt_module, clock,
):
    energy = SimpleNamespace(data={"solar_power": 4.0, "battery_power": 5.5})
    battery = _FakeBattery(force_discharge_result=True)
    coordinator, _, actions, _ = _controller(
        opt_module, soc=0.9, projected=0.8, battery=battery, slots=6,
    )
    coordinator.battery_system = "solplanet"
    coordinator.energy_coordinator = energy
    coordinator._config.max_discharge_w = 10000
    coordinator._supports_target_export_power = lambda: True
    coordinator._force_discharge_hardware_needs_refresh = lambda _power: False
    for action in actions:
        action.power_w = 10000
        action.battery_discharge_w = 10000
    coordinator._set_optimizer_force_state("discharge", 30, 10000)

    _run(coordinator, actions[0])
    assert battery.force_discharge_calls == []

    energy.data["solar_power"] = 2.0
    _run(coordinator, actions[0])
    energy.data["solar_power"] = 5.0
    _run(coordinator, actions[0])
    assert battery.force_discharge_calls == []


def test_solplanet_optimizer_uses_total_battery_discharge_for_command(opt_module, clock):
    battery = _FakeBattery(force_discharge_result=True)
    coordinator, _, actions, _ = _controller(
        opt_module, soc=0.9, projected=0.8, battery=battery, slots=6,
    )
    coordinator.battery_system = "solplanet"
    coordinator._config.max_discharge_w = 10000
    coordinator._supports_target_export_power = lambda: True
    actions[0].power_w = 4000
    actions[0].battery_discharge_w = 5500
    assert coordinator._export_command_power_w(actions[0]) == 5500
    _run(coordinator, actions[0])
    assert battery.force_discharge_calls[0][1] == 5500


def test_solplanet_extension_uses_total_battery_discharge(opt_module, clock):
    battery = _FakeBattery(force_discharge_result=True)
    coordinator, _, actions, _ = _controller(
        opt_module, soc=0.9, projected=0.8, battery=battery, slots=6, active=True,
    )
    coordinator.battery_system = "solplanet"
    coordinator._config.max_discharge_w = 10000
    coordinator._supports_target_export_power = lambda: True
    coordinator._force_discharge_hardware_needs_refresh = lambda _power: False
    for action in actions:
        action.power_w = 4000
        action.battery_discharge_w = 5500
    _run(coordinator, actions[0])
    assert battery.force_discharge_calls[0][1] == 5500


@pytest.mark.parametrize(
    ("battery_limit", "grid_limit", "expected"),
    [(5000, None, 5000), (10000, 4500, 4500), (10000, 0, 0)],
)
def test_solplanet_optimizer_battery_and_grid_caps(
    opt_module, battery_limit, grid_limit, expected,
):
    coordinator, _, actions, _ = _controller(opt_module)
    coordinator.battery_system = "solplanet"
    coordinator._supports_target_export_power = lambda: True
    coordinator._config.max_discharge_w = battery_limit
    coordinator._config.max_grid_export_w = grid_limit
    actions[0].power_w = 4000
    actions[0].battery_discharge_w = 5500
    assert coordinator._export_command_power_w(actions[0]) == expected


@pytest.mark.parametrize("target", [0, None, -1, float("nan"), float("inf")])
def test_solplanet_invalid_or_zero_discharge_never_defaults_to_maximum(opt_module, target):
    coordinator, _, actions, _ = _controller(opt_module)
    coordinator.battery_system = "solplanet"
    coordinator._supports_target_export_power = lambda: True
    actions[0].battery_discharge_w = target
    assert coordinator._export_command_power_w(actions[0]) == 0


@pytest.mark.parametrize("active", [False, True])
def test_live_soc_above_floor_can_be_blocked_by_planned_projection(opt_module, clock, active):
    coordinator, battery, actions, reads = _controller(opt_module, active=active)

    _run(coordinator, actions[0])
    decision = _decision(coordinator)

    assert decision["status"] == "blocked"
    assert decision["reason"] == "projected_below_floor"
    assert decision["current_soc_percent"] == 30.0
    assert decision["projected_soc_percent"] == 18.0
    assert decision["software_floor_percent"] == 20.0
    assert decision["projection_basis"] == "planned_slot"
    assert decision["requested_minutes"] == 5
    assert decision["allowed_minutes"] == 0
    assert decision["control_outcome"] == "self_consumption_accepted"
    assert decision["evaluated_at"] == NOW.isoformat()
    assert decision["slot_start"] == NOW.isoformat()
    assert decision["slot_end"] == (NOW + timedelta(minutes=5)).isoformat()
    assert decision["plan_generated_at"] == NOW.isoformat()
    assert decision["plan_snapshot_id"] == "current-plan"
    assert battery.force_discharge_calls == []
    assert battery.restore_normal_calls == int(active)
    assert battery.self_consumption_calls == int(not active)
    assert battery.backup_reserve_calls == []
    assert reads == [True]


@pytest.mark.parametrize("active", [False, True])
def test_export_finishing_exactly_at_floor_has_no_block_claim(opt_module, clock, active):
    coordinator, battery, actions, reads = _controller(opt_module, projected=0.20, active=active)

    _run(coordinator, actions[0])

    assert _decision(coordinator) is None
    assert battery.self_consumption_calls == 0
    assert battery.restore_normal_calls == 0
    assert reads == [True]
    if not active:
        assert battery.force_discharge_calls == [(5, 5000, False, None)]


def test_live_soc_at_floor_is_reported_as_decision_time_soc(opt_module, clock):
    coordinator, battery, actions, _ = _controller(opt_module, soc=0.20, projected=0.20)

    _run(coordinator, actions[0])

    assert _decision(coordinator)["reason"] == "at_floor"
    assert _decision(coordinator)["current_soc_percent"] == 20.0
    assert battery.force_discharge_calls == []


def _targetless_controller(opt_module, *, active=False, soc=0.832, slots=6, battery=None):
    coordinator, battery, actions, reads = _controller(
        opt_module, soc=soc, projected=0.66, active=False, targetless=True, slots=slots, battery=battery,
    )
    coordinator._config.backup_reserve = 0.66
    coordinator._config.battery_capacity_wh = 27000
    coordinator._config.max_discharge_w = 10000
    for idx, action in enumerate(actions):
        action.power_w = 10000 if idx < 5 else 1281.7
        action.soc = 0.832 - min(idx + 1, 5) * (10000 * (5 / 60) / 0.92 / 27000)
    if slots == 1:
        actions[0].power_w = 1281.7
        actions[0].soc = 0.66
    else:
        actions[-1].soc = 0.66
    if active:
        state = {
            "active": True, "type": "discharge", "source": "optimizer",
            "expires_at": NOW + timedelta(minutes=30),
            "hardware_expires_at": NOW + timedelta(minutes=30),
        }
        coordinator.hass.data = {"power_sync": {"entry-1": {"force_discharge_state": state}}}
        coordinator._force_state_getter = lambda: state
    return coordinator, battery, actions, reads


@pytest.mark.parametrize("active", [False, True])
def test_targetless_partial_interval_is_rejected_before_window_duration(opt_module, clock, active):
    coordinator, battery, actions, _ = _targetless_controller(opt_module, active=active, soc=0.6643, slots=1)

    _run(coordinator, actions[0])
    decision = _decision(coordinator)

    assert decision["status"] == "blocked"
    assert decision["reason"] == "insufficient_safe_duration"
    assert decision["projection_basis"] == "full_power_duration"
    assert decision["current_soc_percent"] > 66.0
    assert decision["projected_soc_percent"] < 66.0
    assert decision["requested_minutes"] == 5
    assert decision["allowed_minutes"] == 0
    assert battery.force_discharge_calls == []
    assert battery.restore_normal_calls == int(active)
    assert battery.self_consumption_calls == int(not active)


@pytest.mark.parametrize("active", [False, True])
def test_targetless_window_is_shortened_without_changing_force_arguments(opt_module, clock, active):
    coordinator, battery, actions, reads = _targetless_controller(opt_module, active=active)

    _run(coordinator, actions[0])
    decision = _decision(coordinator)

    assert decision["status"] == "limited"
    assert decision["reason"] == "insufficient_safe_duration"
    assert decision["projection_basis"] == "full_power_duration"
    assert decision["requested_minutes"] == 30
    assert decision["allowed_minutes"] == 25
    assert decision["projected_soc_percent"] < decision["software_floor_percent"]
    assert decision["control_outcome"] == "export_accepted"
    assert battery.force_discharge_calls == [(25, 10000, active, None)]
    assert battery.self_consumption_calls == battery.restore_normal_calls == 0
    assert reads == [True]


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("invalid_input", ["soc", "capacity", "efficiency"])
def test_missing_safety_inputs_are_unknown_not_floor_proof(opt_module, clock, active, invalid_input):
    coordinator, battery, actions, _ = _targetless_controller(
        opt_module, active=active, soc=None if invalid_input == "soc" else 0.832,
    )
    if invalid_input == "capacity":
        coordinator._config.battery_capacity_wh = 0
    if invalid_input == "efficiency":
        coordinator._optimizer.efficiency = "invalid"

    _run(coordinator, actions[0])
    decision = _decision(coordinator)

    assert decision["status"] == "unknown"
    assert decision["reason"] == "safe_duration_unverified"
    assert decision["projected_soc_percent"] is None
    assert decision["projection_basis"] is None
    assert decision["allowed_minutes"] == 0
    assert battery.force_discharge_calls == []


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("restore_result", [True, False])
def test_window_safety_becoming_unavailable_keeps_existing_restore_path(opt_module, clock, active, restore_result):
    battery = _FakeBattery(self_consumption_result=restore_result, restore_normal_result=restore_result)
    coordinator, battery, actions, _ = _targetless_controller(opt_module, active=active, battery=battery)
    original = coordinator._targetless_export_safe_duration
    evaluations = []

    def _changing_capacity(*args):
        result = original(*args)
        evaluations.append(True)
        coordinator._config.battery_capacity_wh = 0
        return result

    coordinator._targetless_export_safe_duration = _changing_capacity

    _run(coordinator, actions[0])
    decision = _decision(coordinator)

    assert decision["status"] == "unknown"
    assert decision["reason"] == "safe_duration_unverified"
    assert decision["requested_minutes"] == 30
    assert decision["allowed_minutes"] == 0
    assert decision["projection_basis"] is None
    assert decision["control_outcome"] == (
        "self_consumption_accepted" if restore_result else "restore_unconfirmed"
    )
    assert evaluations == [True, True]
    assert battery.force_discharge_calls == []
    assert battery.backup_reserve_calls == []
    assert battery.restore_normal_calls == int(active)
    assert battery.self_consumption_calls == int(not active)


@pytest.mark.parametrize("projected", [None, float("nan")])
def test_at_floor_with_unknown_projection_has_no_projection_basis(opt_module, clock, projected):
    coordinator, battery, actions, _ = _controller(opt_module, soc=0.20, projected=projected)

    _run(coordinator, actions[0])

    assert _decision(coordinator)["reason"] == "at_floor"
    assert _decision(coordinator)["projected_soc_percent"] is None
    assert _decision(coordinator)["projection_basis"] is None
    assert battery.force_discharge_calls == []


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("command_result", [False, None])
def test_restore_returns_do_not_claim_confirmed_physical_stop(opt_module, clock, active, command_result):
    battery = _FakeBattery(self_consumption_result=command_result, restore_normal_result=command_result)
    coordinator, battery, actions, _ = _controller(opt_module, active=active, battery=battery)

    _run(coordinator, actions[0])

    assert _decision(coordinator)["control_outcome"] == "restore_unconfirmed"
    assert coordinator._last_executed_action == ("export" if command_result is False else "self_consumption")
    assert battery.force_discharge_calls == []
    assert battery.restore_normal_calls == int(active)
    assert battery.self_consumption_calls == int(not active)
    if active and command_result is False:
        assert coordinator._optimizer_force_state["active"] is True


@pytest.mark.parametrize("active", [False, True])
def test_failed_shortened_export_command_remains_unconfirmed(opt_module, clock, active):
    coordinator, battery, actions, _ = _targetless_controller(
        opt_module, active=active, battery=_FakeBattery(force_discharge_result=False),
    )

    _run(coordinator, actions[0])

    assert _decision(coordinator)["control_outcome"] == "command_unconfirmed"
    assert battery.force_discharge_calls == [(25, 10000, active, None)]


@pytest.mark.parametrize("restore_result", [True, False, None])
def test_tesla_stale_grid_charge_restore_reports_existing_return_value(opt_module, clock, restore_result):
    battery = _FakeBattery(hardware_mode="self_consumption", backup_reserve=20, restore_normal_result=restore_result)
    coordinator, battery, actions, reads = _controller(
        opt_module, soc=0.80, projected=0.49, targetless=True, battery=battery,
    )
    coordinator._config.backup_reserve = 0.50
    coordinator._last_executed_action = "self_consumption"
    coordinator._get_energy_data = lambda: {
        "battery_power": -3.34, "grid_power": 3.96,
        "battery_level": 80.0, "grid_services_active": False,
        "last_update": opt_module.dt_util.utcnow(),
    }
    _observe_previous_grid_charge(coordinator, coordinator._get_energy_data())

    _run(coordinator, actions[0])

    assert _decision(coordinator)["control_outcome"] == (
        "self_consumption_accepted" if restore_result is True else "restore_unconfirmed"
    )
    assert battery.restore_normal_calls == 1
    assert battery.restore_normal_force_flags == [True]
    assert battery.self_consumption_calls == 0
    assert battery.backup_reserve_calls == [20]
    assert battery.force_discharge_calls == []
    assert reads == [True, True]


@pytest.mark.parametrize("active", [False, True])
def test_restore_exception_does_not_claim_success(opt_module, clock, active):
    class _RaisingBattery(_FakeBattery):
        async def restore_normal(self, **kwargs):
            self.restore_normal_calls += 1
            raise RuntimeError("restore unavailable")

        async def set_self_consumption_mode(self):
            self.self_consumption_calls += 1
            raise RuntimeError("mode unavailable")

    coordinator, battery, actions, _ = _controller(opt_module, active=active, battery=_RaisingBattery())

    _run(coordinator, actions[0])

    assert _decision(coordinator)["control_outcome"] == "restore_unconfirmed"
    assert battery.force_discharge_calls == ([(5, 5000, True, None)] if active else [])


def test_replan_during_live_soc_read_cannot_attach_decision_to_new_plan(opt_module, clock):
    coordinator, battery, actions, _ = _controller(opt_module)
    old_schedule = coordinator._current_schedule

    async def _replanning_read():
        coordinator._current_schedule = SimpleNamespace(actions=actions)
        return 0.30, 13500

    coordinator._get_battery_state = _replanning_read

    _run(coordinator, actions[0])

    assert coordinator._export_reserve_decision["schedule"] is old_schedule
    assert _decision(coordinator) is None
    assert battery.force_discharge_calls == []


@pytest.mark.parametrize("invalidated_by", ["new_plan", "same_slot_action", "next_slot", "slot_end", "manual", "monitoring", "disabled", "stale", "restart", "generation"])
def test_summary_is_filtered_when_no_longer_applicable(opt_module, clock, invalidated_by):
    coordinator, battery, actions, reads = _controller(opt_module, slots=2)
    _run(coordinator, actions[0])
    stored = coordinator._export_reserve_decision
    overrides = {}
    if invalidated_by == "new_plan":
        coordinator._current_schedule = SimpleNamespace(actions=actions)
    elif invalidated_by == "same_slot_action":
        coordinator._current_schedule.actions[0] = _api_action(NOW, "export", 5000, 0.18)
    elif invalidated_by in {"next_slot", "slot_end"}:
        clock.now += timedelta(minutes=5 if invalidated_by == "next_slot" else 10)
    elif invalidated_by == "manual":
        overrides["force_state"] = {"active": True, "type": "discharge", "source": "user"}
    elif invalidated_by == "monitoring":
        overrides["monitoring_mode"] = True
    elif invalidated_by == "disabled":
        coordinator._enabled = False
    elif invalidated_by == "stale":
        overrides["is_stale"] = True
    elif invalidated_by == "restart":
        coordinator._export_reserve_decision = None
    elif invalidated_by == "generation":
        coordinator._last_update_time += timedelta(seconds=1)

    assert _decision(coordinator, **overrides) is None
    if invalidated_by != "restart":
        assert coordinator._export_reserve_decision is stored
    assert battery.force_discharge_calls == []
    assert reads == [True]


def test_new_allowed_decision_clears_old_block_and_projection_is_read_only(opt_module, clock):
    coordinator, battery, actions, reads = _controller(opt_module)
    _run(coordinator, actions[0])
    projected = _decision(coordinator)
    projected["status"] = "altered"
    assert _decision(coordinator)["status"] == "blocked"
    actions[0].soc = 0.20

    _run(coordinator, actions[0])

    assert _decision(coordinator) is None
    assert len(reads) == 2
    assert battery.force_discharge_calls == [(5, 5000, False, None)]


def _prepare_api(opt_module, coordinator):
    values = {
        "_cost_function": opt_module.CostFunction("cost"), "_last_optimizer_result": None,
        "_battery_specs_source": "config", "_battery_specs_source_by_field": {},
        "_planned_ev_load_entity_id": None, "_ev_integration_enabled": False,
        "_ev_configs": [], "_ev_coordinator": None, "_last_planned_ev_load_forecast_w": [],
        "_last_import_prices": None, "_last_display_import_prices": None, "_last_display_export_prices": None,
        "_actual_cost_today": 0.0, "_actual_baseline_today": 0.0, "_actual_import_cost_today": 0.0,
        "_actual_export_earnings_today": 0.0, "_actual_import_kwh_today": 0.0, "_actual_export_kwh_today": 0.0,
        "_actual_charge_kwh_today": 0.0, "_actual_discharge_kwh_today": 0.0,
    }
    for key, value in values.items():
        setattr(coordinator, key, value)
    coordinator._get_actual_battery_power_w = lambda: 0
    coordinator._get_daily_cost = lambda: 0.0
    coordinator._get_daily_savings = lambda: 0.0
    coordinator._get_predicted_cost_to_midnight = lambda: (0.0, 0.0)
    coordinator._get_warnings = lambda: []
    coordinator._summarise_load_forecast = lambda: None
    coordinator._zerohero_cost_breakdown = lambda: {}
    coordinator._get_demand_window_config = lambda: None
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._should_spread_import_schedule = lambda: False


def test_api_includes_filtered_decision_and_preserves_accepted_current_action(opt_module, clock):
    coordinator, battery, actions, reads = _controller(
        opt_module, active=True, battery=_FakeBattery(restore_normal_result=False),
    )
    _prepare_api(opt_module, coordinator)
    _run(coordinator, actions[0])
    stored = coordinator._export_reserve_decision

    data = coordinator.get_api_data()

    assert data["planned_current_action"] == "export"
    assert data["current_action"] == "discharge"
    assert data["export_reserve_decision"]["control_outcome"] == "restore_unconfirmed"
    assert data["export_reserve_decision"]["plan_snapshot_id"] == data["schedule"]["plan_snapshot_id"]
    assert coordinator._export_reserve_decision is stored
    assert battery.restore_normal_calls == 1
    assert reads == [True]
    coordinator._entry.options["monitoring_mode"] = True
    assert coordinator.get_api_data()["export_reserve_decision"] is None
    coordinator._entry.options["monitoring_mode"] = False
    coordinator._last_update_time = NOW - timedelta(minutes=16)
    assert coordinator.get_api_data()["export_reserve_decision"] is None


@pytest.mark.parametrize('direction',['charge','export'])
def test_larger_powerwall_plan_keeps_full_rate_safety_math_and_sends_tariff_sentinel(opt_module,clock,direction):
    coordinator,battery,actions,_=_controller(opt_module,soc=.5,targetless=True)
    coordinator.energy_coordinator=SimpleNamespace(_site_info_cache={'nameplate_power':20000},
        _site_info_last_fetch=__import__('time').monotonic())
    coordinator._config.max_charge_w=20000;coordinator._config.max_discharge_w=20000
    coordinator._powerwall_plan_native_tariff=True
    coordinator._entry=SimpleNamespace(data={'powerwall_local_paired':True,'powerwall_local_ip':'gateway.local'},options={})
    action=_api_action(NOW,direction,5000,.5)
    coordinator._current_schedule.actions=[action]
    coordinator._last_executed_action='self_consumption'
    _run(coordinator,action)
    calls=battery.force_charge_calls if direction=='charge' else battery.force_discharge_calls
    assert calls and calls[0][0]>0 and calls[0][1]==0


def test_capacity_change_between_solve_and_execution_requests_a_fresh_plan(opt_module,clock):
    coordinator,battery,actions,_=_controller(opt_module,soc=.8,targetless=True)
    coordinator.energy_coordinator=SimpleNamespace(_site_info_cache={'nameplate_power':20000},
        _site_info_last_fetch=__import__('time').monotonic())
    coordinator._powerwall_plan_native_tariff=False
    coordinator._powerwall_plan_routes={'charge':'local','discharge':'local'}
    coordinator._powerwall_plan_method='local'
    replans=[];coordinator._schedule_settings_reoptimization=lambda:replans.append(True)
    _run(coordinator,actions[0])
    assert replans==[True] and not battery.force_discharge_calls


def test_crossing_usable_soc_threshold_rejects_old_local_plan_before_command(opt_module, clock):
    coordinator, battery, actions, _ = _controller(opt_module, soc=.1994, targetless=True)
    coordinator._entry = SimpleNamespace(data={'tesla_control_method': 'local',
        'powerwall_local_paired': True, 'powerwall_local_ip': 'gateway.local'}, options={})
    coordinator._powerwall_plan_routes = {'charge': 'local', 'discharge': 'local'}
    coordinator._powerwall_plan_method = 'local'
    runtime = coordinator.hass.data.setdefault('power_sync', {}).setdefault(coordinator.entry_id, {})
    runtime['powerwall_local'] = {'coordinator': SimpleNamespace(
        data=SimpleNamespace(soc=19.94), last_success_monotonic=__import__('time').monotonic())}
    replans = []
    coordinator._schedule_settings_reoptimization = lambda: replans.append(True)
    _run(coordinator, actions[0])
    assert replans == [True]
    assert not battery.force_discharge_calls


@pytest.mark.parametrize('direction',['charge','discharge'])
def test_native_tariff_safety_uses_reported_rating_above_planning_rate(opt_module,clock,direction):
    coordinator,battery,actions,_=_controller(opt_module,soc=.717,targetless=True)
    coordinator._powerwall_plan_native_tariff=True
    coordinator._entry=SimpleNamespace(data={'powerwall_local_paired':True,'powerwall_local_ip':'gateway.local'},options={})
    coordinator.energy_coordinator=SimpleNamespace(_site_info_cache={'nameplate_power':21040},
        _site_info_last_fetch=__import__('time').monotonic())
    coordinator._config.max_discharge_w=21000;coordinator._config.max_charge_w=14700
    coordinator._config.battery_capacity_wh=54000
    action=_api_action(NOW,direction,8900,.66)
    if direction=='discharge':
        assert coordinator._export_command_power_w(action)==21040
        duration,_=coordinator._targetless_export_safe_duration(action,.717,.66,105)
        assert duration==8
    else:
        duration,_=coordinator._targetless_charge_safe_duration(action,.8,.9,30)
        assert duration==12  # Planned energy is the tighter bound than SOC headroom.


@pytest.mark.asyncio
@pytest.mark.parametrize("restored", [True, False])
async def test_control_method_change_retires_only_confirmed_optimizer_force(opt_module, clock, restored):
    """A cancelled local export must not remain an active software commitment."""
    from unittest.mock import Mock
    from test_powerwall_battery_dispatch import load_routing

    coordinator, _, _, _ = _controller(opt_module, active=True, targetless=True)
    _prepare_api(opt_module, coordinator)
    coordinator._last_executed_planned_action = "export"
    coordinator._is_in_demand_window_at = lambda timestamp: False
    coordinator._boundary_execution = {"action": "export", "slot_start": NOW}
    refresh = Mock()
    coordinator._schedule_settings_reoptimization = refresh
    assert coordinator.get_api_data()["current_action"] == "discharge"

    namespace, local, client, _ = load_routing()
    entry = namespace["entry"]
    namespace["hass"].config_entries = SimpleNamespace(
        async_get_entry=lambda key: entry,
        async_update_entry=lambda current, **values: setattr(current, "options", values["options"]),
    )
    namespace["async_dispatcher_send"] = Mock()
    namespace["_local_powerwall_runtime"]["optimization_coordinator"] = coordinator
    await local.start("discharge", 2000, 120)
    client.resume_battery_operation.return_value = restored
    try:
        if restored:
            await namespace["_set_tesla_control_method"]("tariff")
            assert coordinator._get_active_force_state()["active"] is False
            assert coordinator._last_executed_action == "self_consumption"
            assert coordinator._last_executed_planned_action is None
            assert coordinator._boundary_execution is None
            data = coordinator.get_api_data()
            assert data["current_action"] == "self_consumption"
            assert data["planned_current_action"] == "export"
            refresh.assert_called_once()
        else:
            with pytest.raises(Exception, match="resume unconfirmed"):
                await namespace["_set_tesla_control_method"]("tariff")
            assert coordinator._get_active_force_state()["active"] is True
            assert coordinator.get_api_data()["current_action"] == "discharge"
            assert coordinator._boundary_execution["action"] == "export"
            refresh.assert_not_called()
        # Changing preference cleans up; it never replays a hardware command.
        assert client.dispatch_battery_power.await_count == 1
    finally:
        client.resume_battery_operation.return_value = True
        await local.stop()


def test_solplanet_optimizer_force_renews_at_the_real_slot_end(opt_module, clock):
    coordinator, *_ = _controller(opt_module, soc=0.9, projected=0.8, slots=6)
    coordinator.battery_system = "solplanet"
    # 12:00 local: the longest slot ends at 16:00, before a 5-hour block.
    coordinator._set_optimizer_force_state("discharge", 300, 5000)
    state = coordinator._optimizer_force_state
    assert state["expires_at"] == NOW + timedelta(minutes=300)
    assert state["hardware_expires_at"] == NOW + timedelta(hours=4)

    coordinator._set_optimizer_force_state("discharge", 30, 5000)
    assert coordinator._optimizer_force_state["hardware_expires_at"] == NOW + timedelta(minutes=30)


def test_solplanet_ev_preserve_hold_is_renewed_before_its_slot_ends(opt_module, clock):
    coordinator, *_ = _controller(opt_module, soc=0.9, projected=0.8)
    coordinator.battery_system = "solplanet"
    holds = []

    async def set_backup_mode():
        holds.append(clock.now)
        return True

    coordinator.energy_coordinator = SimpleNamespace(set_backup_mode=set_backup_mode)
    coordinator._hold_powerwall_for_ev_preserve = lambda _reason: asyncio.sleep(0)
    coordinator._scheduled_ev_no_discharge_active = False

    assert asyncio.run(coordinator._set_scheduled_ev_no_discharge_mode(None, "ev")) is True
    assert len(holds) == 1
    coordinator._last_executed_action = "no_discharge"

    # Still hours left on the 12:00-16:00 slot: no rewrite.
    clock.now = NOW + timedelta(hours=1)
    assert asyncio.run(coordinator._set_scheduled_ev_no_discharge_mode(None, "ev")) is True
    assert len(holds) == 1

    # Close to the slot end, the hold is written again.
    clock.now = NOW + timedelta(hours=3, minutes=55)
    assert asyncio.run(coordinator._set_scheduled_ev_no_discharge_mode(None, "ev")) is True
    assert len(holds) == 2
