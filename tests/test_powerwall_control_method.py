"""Tesla preference defaults and per-direction pre-plan actuator routing."""
import importlib
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).parents[1] / "custom_components/power_sync"
PREFIX = "tesla_method_probe"
for name, path in [(PREFIX, ROOT), (PREFIX + ".powerwall_local", ROOT / "powerwall_local")]:
    package = ModuleType(name); package.__path__ = [str(path)]; sys.modules[name] = package
policy = importlib.import_module(PREFIX + ".powerwall_local.control_method")


def config(**extra):
    return {"tesla_control_method": "auto", "powerwall_local_paired": True,
        "powerwall_local_ip": "192.168.1.2", "optimization_max_charge_w": 15000,
        "optimization_max_discharge_w": 15000, "optimization_max_grid_export_w": 5000,
        "optimization_max_grid_import_w": 15000, **extra}


def snapshot(load=2000, solar=0, battery=0):
    return SimpleNamespace(load_w=load, solar_w=solar, battery_w=battery,
        grid_w=load-solar-battery, grid_status="SystemGridConnected",
        raw={"config": {"site_info": {"min_site_meter_power_ac": -5, "max_site_meter_power_ac": 15}}})


def test_missing_or_legacy_invalid_value_defaults_to_tariff():
    for raw in ({}, {"tesla_control_method": "old"}, {"tesla_control_method": None}):
        assert policy.control_method(raw) == "tariff"
    for raw in (None, "unknown", True, [], {}):
        with pytest.raises(ValueError): policy.validate_method(raw)


@pytest.mark.parametrize("method", ["tariff", "local"])
def test_explicit_method_does_not_depend_on_inverter_nameplate(method):
    assert policy.select_route(config(tesla_control_method=method), "discharge") == method


def test_three_powerwall_site_can_use_local_export_and_native_charge():
    state=snapshot()
    assert policy.select_route(config(), "discharge", state, local_available=True) == "local"
    assert policy.select_route(config(), "charge", state, local_available=True) == "tariff"


@pytest.mark.parametrize("load,solar,expected", [(4999,0,"local"),(5000,0,"local"),(5001,0,"tariff"),
    (8000,0,"tariff"),(2000,12000,"tariff")])
def test_auto_checks_full_inverter_envelope(load,solar,expected):
    assert policy.select_route(config(),"discharge",snapshot(load,solar),local_available=True)==expected


def test_auto_export_uses_full_rate_tariff_when_planning_rate_would_eat_into_export():
    # Ticket #439: two Powerwalls, 5 kW planning rate, 5 kW gateway export
    # limit and 450 W of home load at night. Local watts at 5 kW left only
    # 4.55 kW for the grid; Tariff exported 5 kW plus the home load.
    settings = config(optimization_max_discharge_w=5000, optimization_max_grid_export_w=None)
    night = snapshot(load=450)
    assert policy.select_route(settings, "discharge", night, local_available=True) == "tariff"
    # Raising the planning rate to cover the load keeps local watts.
    assert policy.select_route({**settings, "optimization_max_discharge_w": 7000},
                               "discharge", night, local_available=True) == "local"
    # Solar covering the home leaves the export within the planning rate.
    assert policy.select_route(settings, "discharge", snapshot(load=450, solar=600),
                               local_available=True) == "local"
    # The choice applies to Automatic only.
    for method in ("local", "tariff"):
        assert policy.select_route({**settings, "tesla_control_method": method}, "discharge",
                                   night, local_available=True) == method


def test_auto_keeps_local_watts_when_tariff_cannot_hold_the_export_bound():
    night = snapshot(load=450)
    no_native = SimpleNamespace(**{**vars(night), "raw": {"config": {"site_info": {}}}})
    # A software-only export cap can only be held by local watts.
    assert policy.select_route(config(optimization_max_discharge_w=5000), "discharge",
                               no_native, local_available=True) == "local"
    # So can a software cap below the gateway limit.
    assert policy.select_route(config(optimization_max_discharge_w=5000,
                                      optimization_max_grid_export_w=4000),
                               "discharge", night, local_available=True) == "local"


def test_auto_honors_a_lower_directional_gateway_limit():
    assert policy.select_route(config(), "discharge", snapshot(), local_available=True, local_limit_w=6000)=="tariff"


def test_auto_missing_stale_or_unbalanced_evidence_uses_tariff():
    assert policy.select_route(config(), "discharge", snapshot(), local_available=False)=="tariff"
    state=snapshot();state.grid_w=99999
    assert policy.select_route(config(), "discharge", state, local_available=True)=="tariff"
    runtime={"powerwall_local": {"coordinator": SimpleNamespace(data=snapshot(),last_success_monotonic=time.monotonic()-91)}}
    assert policy.runtime_route(runtime,config(),"discharge")=="tariff"


def _ticket_480_reading(battery, grid, load):
    state = snapshot(load=load); state.battery_w = battery; state.grid_w = grid
    state.raw = {"config": {"site_info": {}}}
    return state


@pytest.mark.parametrize("before,torn", [
    ((-8771, 12096, 3327), (-5202, 12029, 3144)),   # 31 Dec 01:54:57 and 01:54:59
    ((-8671, 12070, 3402), (-995, 1180, 2914)),     # 31 Dec 02:44:57 and 02:44:59
])
def test_one_reading_that_does_not_add_up_keeps_the_automatic_route(monkeypatch, before, torn):
    """Ticket 480: one mixed poll moved a running local charge to Tariff."""
    cfg = config(optimization_max_charge_w=10000, optimization_max_discharge_w=10000,
                 optimization_max_grid_import_w=12100, optimization_max_grid_export_w=None)
    clock = [1000.0]
    monkeypatch.setattr(policy.time, "monotonic", lambda: clock[0])
    polled = SimpleNamespace(data=_ticket_480_reading(*torn), last_success_monotonic=clock[0])
    runtime = {"powerwall_local": {"coordinator": polled}}
    directions = ("charge", "discharge")
    # Nothing to hold yet, so an unusable reading still selects tariff.
    assert [policy.runtime_route(runtime, cfg, d) for d in directions] == ["tariff"] * 2
    polled.data = _ticket_480_reading(*before)
    assert [policy.runtime_route(runtime, cfg, d) for d in directions] == ["local"] * 2
    polled.data = _ticket_480_reading(*torn)
    clock[0] += 301; polled.last_success_monotonic = clock[0]
    assert [policy.runtime_route(runtime, cfg, d) for d in directions] == ["local"] * 2
    # Other limits, a lost grid, stale telemetry and a gateway fault are not held.
    assert policy.runtime_route(runtime, {**cfg, "optimization_max_grid_import_w": 15000}, "charge") == "tariff"
    polled.data.grid_status = "SystemIslandedActive"
    assert policy.runtime_route(runtime, cfg, "charge") == "tariff"
    polled.data.grid_status = "SystemGridConnected"
    polled.last_success_monotonic = clock[0] - 91
    assert policy.runtime_route(runtime, cfg, "charge") == "tariff"
    polled.last_success_monotonic = clock[0]
    policy.record_gateway_fault(runtime)
    assert policy.runtime_route(runtime, cfg, "charge") == "tariff"
    runtime.pop(policy.GATEWAY_FAULT_KEY)
    # Readings that keep failing to add up stop being held.
    clock[0] += 300; polled.last_success_monotonic = clock[0]
    assert policy.runtime_route(runtime, cfg, "charge") == "tariff"


def test_a_balanced_reading_still_changes_the_automatic_route():
    polled = SimpleNamespace(data=snapshot(load=4999), last_success_monotonic=time.monotonic())
    runtime = {"powerwall_local": {"coordinator": polled}}
    assert policy.runtime_route(runtime, config(), "discharge") == "local"
    polled.data = snapshot(load=8000)
    assert policy.runtime_route(runtime, config(), "discharge") == "tariff"
    polled.data.grid_w = 99999
    assert policy.runtime_route(runtime, config(), "discharge") == "tariff"


def test_auto_keeps_a_native_episode_stable_until_it_finishes():
    runtime={"force_discharge_state": {"active": True,"native_tariff_force": True},
        "powerwall_local": {"coordinator": SimpleNamespace(data=snapshot(),last_success_monotonic=time.monotonic())}}
    assert policy.runtime_route(runtime,config(),"discharge")=="tariff"
    runtime["force_discharge_state"]["active"]=False
    assert policy.runtime_route(runtime,config(),"discharge")=="local"


@pytest.mark.parametrize('method,expected', [('auto', 'tariff'), ('local', 'local'), ('tariff', 'tariff')])
def test_gateway_fault_holds_automatic_on_tariff_for_an_hour(method, expected):
    """Ticket 21 (Dec 10): the gateway failed during a V1R export and Automatic
    went straight back to Local V1R once a single read succeeded."""
    runtime={"powerwall_local": {"coordinator": SimpleNamespace(data=snapshot(),last_success_monotonic=time.monotonic())}}
    before="local" if method=="auto" else method
    assert policy.runtime_route(runtime,config(tesla_control_method=method),"discharge")==before
    policy.record_gateway_fault(runtime)
    for direction in ("discharge", "charge"):
        assert policy.runtime_route(runtime,config(tesla_control_method=method),direction,optimizer=True)==expected
    # Explicit Local V1R keeps its promise never to fall back to Tariff.
    later=time.monotonic()+policy.GATEWAY_FAULT_TARIFF_SECONDS+1
    assert not policy.gateway_fault_active(runtime, now=later)
    policy.record_gateway_fault(runtime, now=time.monotonic()-policy.GATEWAY_FAULT_TARIFF_SECONDS-1)
    assert policy.runtime_route(runtime,config(tesla_control_method=method),"discharge")==before


def test_idle_lease_waits_fifteen_minutes_not_the_tariff_hour():
    """Ticket-480: only the 0 W hold, which Tariff cannot replace, returns early."""
    now = time.monotonic()
    healthy = SimpleNamespace(data=SimpleNamespace(soc=98.5), last_success_monotonic=now)
    runtime = {"powerwall_local": {"coordinator": healthy}}
    policy.record_gateway_fault(runtime, now=now - policy.LOCAL_FAULT_RETRY_SECONDS + 5)
    assert policy.idle_lease_held(runtime, "auto", now) and policy.idle_lease_held(runtime, "local", now)
    policy.record_gateway_fault(runtime, now=now - policy.LOCAL_FAULT_RETRY_SECONDS)
    assert not policy.idle_lease_held(runtime, "auto", now)
    assert policy.gateway_fault_active(runtime, now)
    healthy.data.soc = None
    assert policy.idle_lease_held(runtime, "auto", now)
    assert not policy.idle_lease_held(runtime, "local", now)
    healthy.data.soc = 98.5
    policy.record_gateway_fault(runtime, now=now - 1800, refused=True)
    assert policy.idle_lease_held(runtime, "auto", now)
    assert not policy.idle_lease_held({}, "auto", now)


def test_gateway_fault_marker_ignores_invalid_values():
    for value in (None, "soon", float("nan"), float("inf") * -1):
        assert not policy.gateway_fault_active({policy.GATEWAY_FAULT_KEY: value})


@pytest.mark.parametrize('method', ['local', 'auto'])
@pytest.mark.parametrize('soc,expected', [(20.01, 'local'), (20, 'tariff'), (19.94, 'tariff')])
def test_optimizer_low_usable_soc_selects_tariff_without_changing_preference(method, soc, expected):
    sample = snapshot()
    sample.soc = soc
    runtime = {'powerwall_local': {'coordinator': SimpleNamespace(
        data=sample, last_success_monotonic=time.monotonic())}}
    cfg = config(tesla_control_method=method)
    assert policy.runtime_route(runtime, cfg, 'discharge', optimizer=True) == expected
    assert policy.runtime_route(runtime, cfg, 'discharge') == 'local'
    assert cfg['tesla_control_method'] == method


@pytest.mark.parametrize('soc', [None, True, float('nan'), -1, 101, '19.9'])
def test_unknown_usable_soc_does_not_authorize_optimizer_tariff_exception(soc):
    sample = snapshot()
    sample.soc = soc
    runtime = {'powerwall_local': {'coordinator': SimpleNamespace(
        data=sample, last_success_monotonic=time.monotonic())}}
    assert policy.runtime_route(runtime, config(tesla_control_method='local'),
                                'discharge', optimizer=True) == 'local'


def test_optimizer_tariff_episode_stays_selected_above_threshold_until_restored():
    sample = snapshot()
    sample.soc = 20.1
    runtime = {'force_discharge_state': {'active': True, 'source': 'optimizer',
                                        'native_tariff_force': True},
               'powerwall_local': {'coordinator': SimpleNamespace(
                   data=sample, last_success_monotonic=time.monotonic())}}
    cfg = config(tesla_control_method='local')
    assert policy.runtime_route(runtime, cfg, 'discharge', optimizer=True) == 'tariff'
    assert policy.runtime_route(runtime, cfg, 'charge', optimizer=True) == 'local'
    assert policy.runtime_route(runtime, cfg, 'discharge') == 'local'
    runtime['force_discharge_state']['active'] = False
    assert policy.runtime_route(runtime, cfg, 'discharge', optimizer=True) == 'local'


def test_optimizer_uses_latest_fresh_renewal_soc_and_rejects_expired_observations():
    sample = snapshot()
    sample.soc = 21
    runtime = {'powerwall_local': {'coordinator': SimpleNamespace(
        data=sample, last_success_monotonic=time.monotonic() - 10)},
               'powerwall_optimizer_export_observation': {'soc': 19.94, 'at': time.monotonic()}}
    cfg = config(tesla_control_method='local')
    assert policy.runtime_route(runtime, cfg, 'discharge', optimizer=True) == 'tariff'
    runtime['powerwall_local']['coordinator'].last_success_monotonic = time.monotonic()
    assert policy.runtime_route(runtime, cfg, 'discharge', optimizer=True) == 'local'
    runtime['powerwall_local']['coordinator'].last_success_monotonic -= 100
    runtime['powerwall_optimizer_export_observation']['at'] -= 100
    assert policy.runtime_route(runtime, cfg, 'discharge', optimizer=True) == 'local'


def test_slow_poll_completion_cannot_make_older_high_soc_newer_than_renewal():
    now = time.monotonic()
    sample = snapshot()
    sample.soc = 21
    sample.observed_monotonic = now - 10
    runtime = {'powerwall_local': {'coordinator': SimpleNamespace(
        data=sample, last_success_monotonic=now)},
        'powerwall_optimizer_export_observation': {'soc': 19.94, 'at': now - 5}}
    assert policy.runtime_route(runtime, config(tesla_control_method='local'),
                                'discharge', optimizer=True) == 'tariff'


@pytest.mark.asyncio
@pytest.mark.parametrize('soc', [20, 19.94])
async def test_low_soc_optimizer_export_reaches_tariff_session_with_local_preference(soc):
    from test_powerwall_battery_dispatch import load_routing, call
    ns, local, client, _ = load_routing(tesla_control_method='local', optimization_backup_reserve=0)
    client.get_snapshot.return_value.soc = soc
    client.get_snapshot.return_value.backup_reserve_percent = 0
    session = SimpleNamespace(pending=False, record=None,
        adapter=SimpleNamespace(guard=AsyncMock(return_value=True)),
        start=AsyncMock(return_value={'expires_at': 2000}))
    ns.update(_native_max_context={'call': None},
        _get_tesla_site_configs=lambda *_: [('site', 'token', 'provider')],
        _get_native_max_charge=AsyncMock(return_value=session),
        _create_discharge_tariff=lambda _: ({'code': 'temporary'}, None))
    result = await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 5, 0)
    assert result['control_path'] == 'powerwall_native_tariff'
    assert result['command_status'] == 'accepted' and result['physical_effect_confirmed'] is False
    assert result['control_route_reason'] == 'low_usable_soc_export'
    assert session.adapter.startup_kick is False
    assert session.adapter.planning_request and session.adapter.direction == 'discharge'
    session.start.assert_awaited_once()
    client.dispatch_battery_power.assert_not_awaited()
    assert not local.pending and ns['entry'].data['tesla_control_method'] == 'local'


@pytest.mark.asyncio
async def test_low_soc_numeric_optimizer_request_waits_for_replan_instead_of_becoming_tariff():
    from test_powerwall_battery_dispatch import load_routing, call
    ns, local, client, _ = load_routing(tesla_control_method='local', optimization_backup_reserve=0)
    client.get_snapshot.return_value.soc = 19.94
    client.get_snapshot.return_value.backup_reserve_percent = 0
    refresh = Mock()
    ns['_local_powerwall_runtime']['optimization_coordinator'] = SimpleNamespace(
        _schedule_settings_reoptimization=refresh)
    ns['_get_native_max_charge'] = AsyncMock()
    with pytest.raises(RuntimeError, match='fresh tariff plan'):
        await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=500), 5, 500)
    refresh.assert_called_once()
    ns['_get_native_max_charge'].assert_not_awaited()
    client.dispatch_battery_power.assert_not_awaited()
    assert not local.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('resume_ok', [True, False])
async def test_crossing_threshold_during_local_renewal_releases_before_tariff_replan(monkeypatch, resume_ok):
    from test_powerwall_battery_dispatch import load_routing, call, snapshot, module
    ns, local, client, _ = load_routing(tesla_control_method='local', optimization_backup_reserve=0)
    refresh = Mock()
    runtime = ns['_local_powerwall_runtime']
    runtime['optimization_coordinator'] = SimpleNamespace(_schedule_settings_reoptimization=refresh)
    await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=500), 5, 500)
    await local._cancel_task()
    client.get_snapshot.return_value = snapshot(soc=19.94, backup_reserve_percent=0)
    client.resume_battery_operation.return_value = resume_ok
    monkeypatch.setattr(module, 'RENEW_SECONDS', 0)
    await local._renew()
    assert client.dispatch_battery_power.await_count == 1
    assert client.resume_battery_operation.await_count == (1 if resume_ok else module.RELEASE_ATTEMPTS)
    assert local.pending is not resume_ok
    assert ns['force_discharge_state']['active'] is not resume_ok
    refresh.assert_called_once()
    # The regular two-second poll has not published the newer renewal sample.
    assert runtime['powerwall_local']['coordinator'].data.soc == 60
    assert policy.runtime_route(runtime, ns['entry'].data, 'discharge', optimizer=True) == 'tariff'
    if not resume_ok:
        assert ns['force_discharge_state']['command_status'] == 'restore_pending'
        session = SimpleNamespace(pending=False, record=None,
            adapter=SimpleNamespace(guard=AsyncMock(return_value=True)), start=AsyncMock())
        ns.update(_native_max_context={'call': None},
            _get_tesla_site_configs=lambda *_: [('site', 'token', 'provider')],
            _get_native_max_charge=AsyncMock(return_value=session))
        with pytest.raises(RuntimeError, match='cleanup remains pending'):
            await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 5, 0)
        session.start.assert_not_awaited()
        client.resume_battery_operation.return_value = True
        await local.stop()


@pytest.mark.asyncio
async def test_low_soc_manual_numeric_export_preserves_local_watts():
    from test_powerwall_battery_dispatch import load_routing, call
    ns, local, client, _ = load_routing(tesla_control_method='local', optimization_backup_reserve=0)
    client.get_snapshot.return_value.soc = 19.94
    client.get_snapshot.return_value.backup_reserve_percent = 0
    try:
        result = await ns['_try_local_powerwall_force']('discharge', call(source='user', power_w=500), 5, 500)
        assert result['control_path'] == 'powerwall_local_dispatch'
        client.dispatch_battery_power.assert_awaited_once()
    finally:
        await local.stop()


def admission(runtime=None, **changes):
    checks = dict(call_present=True, optimizer_call=False, targetless=True,
        generation_current=True, monitoring_blocked=False, demand_charge_protected=False,
        local_configured=True, license_allowed=True, direction='charge')
    checks.update(changes)
    return policy.native_control_policy({} if runtime is None else runtime, **checks)


@pytest.mark.parametrize('key,reason', [
    ('native_max_startup_pending', 'native_max_startup_pending'),
    ('powerwall_local_dispatch_stopping', 'native_max_dispatch_stopping'),
    ('tesla_control_method_changing', 'native_max_control_method_changing'),
    ('powerwall_local_recovery_pending', 'native_max_local_recovery_pending'),
    ('powerwall_settings_pending', 'native_max_settings_unresolved'),
    ('tesla_settings_pending', 'native_max_settings_unresolved'),
    ('optimizer_force_restart_restore_pending', 'native_max_restart_restore_pending'),
    ('pending_tesla_restore', 'native_max_restore_pending'),
    ('max_backup_end_ts', 'native_max_max_backup_active'),
])
def test_native_policy_retains_every_runtime_blocker_with_precise_reason(key, reason):
    result = admission({key: True})
    assert result.allowed is False and result.reason == reason
    assert not result


@pytest.mark.parametrize('changes,reason', [
    ({'call_present': False}, 'native_max_call_unavailable'),
    ({'optimizer_call': True, 'targetless': False}, 'native_max_explicit_target_requires_local_control'),
    ({'generation_current': False}, 'native_max_runtime_stale'),
    ({'monitoring_blocked': True}, 'native_max_monitoring_mode'),
    ({'demand_charge_protected': True}, 'native_max_demand_charge_protection'),
    ({'local_configured': False}, 'native_max_local_control_unconfigured'),
    ({'license_allowed': False}, 'native_max_license_denied'),
])
def test_native_policy_retains_current_external_admission_checks(changes, reason):
    result = admission(**changes)
    assert result.allowed is False and result.reason == reason


def test_cloud_handoff_does_not_authorize_native_local_signed_writes():
    incident = {'id': 'incident', 'resume_cloud': True}
    result = admission({'powerwall_settings_pending': incident,
                        'powerwall_settings_cloud_handoff': 'incident'})
    assert result.allowed is False
    assert result.reason == 'native_max_local_settings_suspended'


def test_native_policy_only_applies_directional_protections_to_their_direction():
    assert admission(direction='discharge', demand_charge_protected=True).allowed is True
    guard = SimpleNamespace(manager=SimpleNamespace(snapshot=SimpleNamespace(mode='active')))
    assert admission({'network_export_guard': guard}).allowed is True
    result = admission({'network_export_guard': guard}, direction='discharge')
    assert result.allowed is False and result.reason == 'native_max_network_export_guard_active'
    guard.manager.snapshot.mode = 'off'
    assert admission({'network_export_guard': guard}, direction='discharge').allowed is True


@pytest.mark.parametrize('key', ['call_present', 'optimizer_call', 'targetless',
    'generation_current', 'monitoring_blocked', 'demand_charge_protected',
    'local_configured', 'license_allowed'])
@pytest.mark.parametrize('unknown', [None, 1, 'true', {}])
def test_native_policy_unknown_check_results_fail_closed(key, unknown):
    result = admission(**{key: unknown})
    assert result.allowed is False and result.reason == 'native_max_policy_evidence_unavailable'


def test_native_policy_unknown_runtime_direction_or_guard_fail_closed():
    assert policy.native_control_policy(None, call_present=True, optimizer_call=False,
        targetless=True, generation_current=True, monitoring_blocked=False,
        demand_charge_protected=False, local_configured=True, license_allowed=True,
        direction='charge').reason == 'native_max_policy_evidence_unavailable'
    assert admission(direction='unknown').allowed is False
    assert admission({'network_export_guard': object()}, direction='discharge').allowed is False
    assert admission().allowed is True


@pytest.mark.parametrize('kind', list(policy.ControlTargetKind))
def test_typed_route_preserves_target_kind_and_precise_watt_semantics(kind):
    plan = policy.plan_route(config(tesla_control_method='tariff'), 'discharge',
                             target_kind=kind)
    assert plan.target_kind is kind
    assert plan.route == ('tariff' if kind is policy.ControlTargetKind.NATIVE_MAX else 'local')
    runtime_plan = policy.runtime_route_plan({}, config(tesla_control_method='tariff'),
                                            'discharge', target_kind=kind)
    assert runtime_plan == plan


def test_typed_native_route_matches_legacy_selection_and_rejects_unknown_kind():
    settings, state = config(), snapshot()
    assert policy.plan_route(settings, 'discharge', state, local_available=True).route == (
        policy.select_route(settings, 'discharge', state, local_available=True))
    for invalid in ('native_max', None, True, 'unknown'):
        with pytest.raises(ValueError, match='target kind'):
            policy.plan_route(settings, 'discharge', target_kind=invalid)


@pytest.mark.asyncio
async def test_preference_change_stops_local_action_before_persistence_and_does_not_replay():
    from test_powerwall_battery_dispatch import load_routing
    from unittest.mock import Mock
    ns,local,client,_=load_routing()
    entry=ns['entry'];events=[]
    ns['hass'].config_entries=SimpleNamespace(async_get_entry=lambda key:entry,
        async_update_entry=lambda current,**values:(events.append('persist'),setattr(current,'options',values['options'])))
    ns['async_dispatcher_send']=Mock()
    await local.start('discharge',2000,120)
    assert local.pending
    await ns['_set_tesla_control_method']('tariff')
    assert entry.options['tesla_control_method']=='tariff'
    assert not local.pending
    client.resume_battery_operation.assert_awaited()
    assert client.dispatch_battery_power.await_count==1
    assert events==['persist']


@pytest.mark.asyncio
async def test_failed_cleanup_keeps_previous_preference_and_retains_owner():
    from test_powerwall_battery_dispatch import load_routing
    from unittest.mock import Mock
    ns,local,client,_=load_routing()
    entry=ns['entry'];save=Mock()
    ns['hass'].config_entries=SimpleNamespace(async_get_entry=lambda key:entry,async_update_entry=save)
    await local.start('discharge',2000,120)
    client.resume_battery_operation.return_value=False
    with pytest.raises(Exception,match='resume unconfirmed'):
        await ns['_set_tesla_control_method']('tariff')
    save.assert_not_called()
    assert policy.control_method({**entry.data,**entry.options})=='auto'
    assert local.pending
    assert not ns['_local_powerwall_runtime'].get('tesla_control_method_changing')
    client.resume_battery_operation.return_value=True
    await local.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('confirmed', [True, False])
async def test_tariff_change_recovers_unknown_local_permission_through_confirmed_cloud(confirmed):
    from test_powerwall_battery_dispatch import load_routing, install_grid_permission, call
    from unittest.mock import AsyncMock, Mock
    ns, local, client, saved = load_routing(optimization_allow_grid_charge=True)
    snap, events = install_grid_permission(client)
    entry = ns['entry']
    entry.data.update(tesla_control_method='local', tesla_energy_site_id='site', powerwall_local_din='gateway')
    update = Mock(side_effect=lambda current, **kw: setattr(current, 'options', kw['options']))
    ns['hass'].config_entries = SimpleNamespace(async_get_entry=lambda _: entry, async_update_entry=update)
    ns['_get_tesla_site_configs'] = lambda *_: [('site', 'token', 'fleet')]
    async def cloud(*args, **kw):
        assert local._resume_confirmed and local.pending and local.grid_charge_restore
        assert kw['gateway_din'] == 'gateway' and kw['is_current']()
        assert not update.called
        events.append(('cloud_restore', None))
        return confirmed
    ns['async_restore_tesla_grid_charging_confirmed'] = AsyncMock(side_effect=cloud)
    ns['async_get_clientsession'] = lambda _: object()
    client._transport.read_config.side_effect = lambda _: None
    try:
        with pytest.raises(RuntimeError):
            await ns['handle_force_charge'](call(source='optimizer', power_w=1000, duration=1))
        client.dispatch_battery_power.assert_not_awaited()
        if confirmed:
            await ns['_set_tesla_control_method']('tariff')
            assert entry.options['tesla_control_method'] == 'tariff'
            assert not local.pending and saved['force_mode_state'] is None
            assert [e[0] for e in events] == ['grid', 'resume', 'cloud_restore']
        else:
            with pytest.raises(RuntimeError, match='cleanup remains pending'):
                await ns['_set_tesla_control_method']('tariff')
            update.assert_not_called()
            assert local.pending and saved['force_mode_state']['local_grid_charge_restore']
        ns['async_restore_tesla_grid_charging_confirmed'].assert_awaited_once()
        client.dispatch_battery_power.assert_not_awaited()
    finally:
        client._transport.read_config.side_effect = lambda _: snap.raw['config']
        await local.stop()


@pytest.mark.asyncio
async def test_tariff_change_keeps_successful_local_restore_independent_of_cloud():
    from test_powerwall_battery_dispatch import load_routing, install_grid_permission, call
    from unittest.mock import AsyncMock, Mock
    ns, local, client, saved = load_routing(optimization_allow_grid_charge=True)
    snap, events = install_grid_permission(client)
    entry = ns['entry']
    entry.data['tesla_control_method'] = 'local'
    ns['hass'].config_entries = SimpleNamespace(async_get_entry=lambda _: entry,
        async_update_entry=lambda current, **kw: setattr(current, 'options', kw['options']))
    cloud = ns['_restore_local_grid_charging_via_cloud'] = AsyncMock(side_effect=AssertionError('cloud not required'))
    await ns['handle_force_charge'](call(source='optimizer', power_w=1000, duration=1))
    await ns['_set_tesla_control_method']('tariff')
    assert entry.options['tesla_control_method'] == 'tariff' and not local.pending
    assert snap.grid_charging_enabled is False and saved['force_mode_state'] is None
    assert [e[0] for e in events] == ['grid', 'watts', 'resume', 'grid']
    cloud.assert_not_awaited()


@pytest.mark.asyncio
async def test_tariff_change_recovers_existing_v1519_journal_after_restart(monkeypatch):
    from test_powerwall_battery_dispatch import load_routing, install_grid_permission
    from test_tesla_grid_control import tesla_grid_control, _Session, _Response, _Clock, _recovery_info
    from functools import partial
    ns, local, client, saved = load_routing(optimization_allow_grid_charge=True)
    snap, _ = install_grid_permission(client, disabled=False)
    entry = ns['entry']
    entry.data.update(tesla_control_method='local', tesla_energy_site_id='site', powerwall_local_din='gateway')
    ns['hass'].config_entries = SimpleNamespace(async_get_entry=lambda _: entry,
        async_update_entry=lambda current, **kw: setattr(current, 'options', kw['options']))
    ns['_get_tesla_site_configs'] = lambda *_: [('site', 'token', 'fleet')]
    clock = _Clock()
    original = tesla_grid_control.async_set_tesla_grid_charging_confirmed
    monkeypatch.setattr(tesla_grid_control, 'async_set_tesla_grid_charging_confirmed',
                        partial(original, sleep=clock.sleep, monotonic=clock.monotonic))
    session = _Session(posts=[_Response(200, {'response': {'result': True}})],
                       gets=[_recovery_info(None), _recovery_info(True)])
    ns['async_get_clientsession'] = lambda _: session
    ns['async_restore_tesla_grid_charging_confirmed'] = tesla_grid_control.async_restore_tesla_grid_charging_confirmed
    ns['persisted_force_state'] = {'mode': 'charge', 'powerwall_local_dispatch': True,
        'local_grid_charge_restore': {'owner': 'v1519-owner', 'din': 'gateway',
                                     'original': True, 'phase': 'restoring', 'acceptance_until': 0}}
    client._transport.read_config.side_effect = lambda _: None
    with pytest.raises(RuntimeError, match='restoration unconfirmed'):
        await ns['restore_force_mode_from_persistence']()
    assert not session.get_calls and not session.post_calls
    assert local.pending and saved['force_mode_state']['local_grid_charge_restore']['owner'] == 'v1519-owner'
    await ns['_set_tesla_control_method']('tariff')
    assert entry.options['tesla_control_method'] == 'tariff' and not local.pending
    assert saved['force_mode_state'] is None
    client.dispatch_battery_power.assert_not_awaited()
    assert len(session.post_calls) == 1
    assert session.post_calls[0]['json'] == {'disallow_charge_from_grid_with_solar_installed': True}


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['site', 'din', 'setup', 'command'])
async def test_cloud_recovery_does_not_clear_owner_after_identity_changes(change):
    from test_powerwall_battery_dispatch import load_routing, install_grid_permission, call
    from unittest.mock import Mock
    ns, local, client, saved = load_routing(optimization_allow_grid_charge=True)
    snap, _ = install_grid_permission(client)
    entry = ns['entry']
    entry.data.update(tesla_control_method='local', tesla_energy_site_id='site', powerwall_local_din='gateway')
    update = Mock()
    ns['hass'].config_entries = SimpleNamespace(async_get_entry=lambda _: entry, async_update_entry=update)
    ns['_get_tesla_site_configs'] = lambda *_: [('site', 'token', 'fleet')]
    ns['async_get_clientsession'] = lambda _: object()
    async def cloud(*args, **kw):
        assert kw['is_current']()
        if change == 'site': entry.data['tesla_energy_site_id'] = 'another-site'
        elif change == 'din': entry.data['powerwall_local_din'] = 'another-gateway'
        elif change == 'setup': ns['hass'].data['power_sync']['entry'] = {}
        else: ns['_command_generation'][0] += 1
        assert not kw['is_current']()
        return True
    ns['async_restore_tesla_grid_charging_confirmed'] = cloud
    client._transport.read_config.side_effect = lambda _: None
    try:
        with pytest.raises(RuntimeError):
            await ns['handle_force_charge'](call(source='optimizer', power_w=1000, duration=1))
        with pytest.raises(RuntimeError, match='restoration unconfirmed'):
            await ns['_set_tesla_control_method']('tariff')
        update.assert_not_called()
        assert local.pending and local.grid_charge_restore
        client.dispatch_battery_power.assert_not_awaited()
    finally:
        ns['hass'].data['power_sync']['entry'] = ns['_local_powerwall_runtime']
        client._transport.read_config.side_effect = lambda _: snap.raw['config']
        await local.stop()


@pytest.mark.asyncio
async def test_local_preference_never_enables_a_tariff_fallback():
    from test_powerwall_battery_dispatch import load_routing,call
    ns,local,client,_=load_routing(tesla_control_method='local')
    client.dispatch_battery_power.return_value=False
    with pytest.raises(RuntimeError,match='tariff fallback is disabled'):
        await ns['_try_local_powerwall_force']('discharge',call(source='user',power_w=500),5,500)
    assert not local.pending
    assert not ns['_local_powerwall_runtime'].get('powerwall_dispatch_fallback_pending')


def view_fixture(entries,body=None,change=None):
    import ast
    from unittest.mock import AsyncMock
    class View:
        def json(self,payload,status_code=200):return status_code,payload
    source=ROOT/'powerwall_local/views.py'
    node=next(n for n in ast.parse(source.read_text()).body if isinstance(n,ast.ClassDef) and n.name=='PowerwallControlMethodView')
    class StripImports(ast.NodeTransformer):
        def visit_ImportFrom(self,node):return ast.copy_location(ast.Pass(),node)
    namespace=dict(HomeAssistantView=View,HomeAssistantError=RuntimeError,DOMAIN='power_sync',METHODS=policy.METHODS,
        control_method=policy.control_method,runtime_route=policy.runtime_route,validate_method=policy.validate_method,
        set_control_method=change or AsyncMock(),local_battery_dispatch_configured=lambda config:bool(config.get('powerwall_local_paired')))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[StripImports().visit(node)],type_ignores=[])),str(source),'exec'),namespace)
    hass=SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda domain:entries),data={})
    return namespace[node.name](hass),SimpleNamespace(query={},json=AsyncMock(return_value=body)),namespace['set_control_method']


@pytest.mark.asyncio
async def test_api_is_tesla_only_and_never_picks_the_wrong_entry():
    a=SimpleNamespace(entry_id='a',data={'battery_system':'tesla'},options={})
    b=SimpleNamespace(entry_id='b',data={'battery_system':'tesla'},options={})
    other=SimpleNamespace(entry_id='other',data={'battery_system':'goodwe'},options={})
    view,request,change=view_fixture([a,b,other])
    assert (await view.get(request))[0]==404
    request.query={'entry_id':'other'}
    assert (await view.get(request))[0]==404
    request.query={'entry_id':'b'}
    status,body=await view.get(request)
    assert status==200 and body['method']=='tariff'
    change.assert_not_awaited()


@pytest.mark.asyncio
async def test_api_only_returns_saved_value_after_successful_cleanup():
    from unittest.mock import AsyncMock
    entry=SimpleNamespace(entry_id='a',data={'battery_system':'tesla','powerwall_local_paired':True},options={'tesla_control_method':'local'})
    change=AsyncMock(side_effect=RuntimeError('cleanup pending'))
    view,request,_=view_fixture([entry],{'method':'tariff'},change)
    status,body=await view.post(request)
    assert status==409 and body['success'] is False
    assert entry.options['tesla_control_method']=='local'
    for value in (None,[],{'method':'unknown'},{'method':True}):
        request.json=AsyncMock(return_value=value)
        assert (await view.post(request))[0]==400
    assert change.await_count==1



def test_unpaired_tariff_plans_keep_the_existing_tariff_service_contract():
    import ast
    source=ROOT/'optimization/coordinator.py'
    cls=next(node for node in ast.parse(source.read_text()).body if isinstance(node,ast.ClassDef) and node.name=='OptimizationCoordinator')
    method=next(node for node in cls.body if isinstance(node,ast.FunctionDef) and node.name=='_powerwall_service_power')
    class StripImports(ast.NodeTransformer):
        def visit_ImportFrom(self,node):return ast.copy_location(ast.Pass(),node)
    from importlib import import_module
    host=import_module(PREFIX+'.powerwall_host')
    namespace={'local_battery_dispatch_configured':host.local_battery_dispatch_configured}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[StripImports().visit(method)],type_ignores=[])),str(source),'exec'),namespace)
    obj=SimpleNamespace(battery_system='tesla',_entry=SimpleNamespace(data={},options={}),_powerwall_plan_uses_tariff=lambda direction:True,
        _powerwall_auto_fast_window=lambda direction,watts:False)
    assert namespace['_powerwall_service_power'](obj,'discharge',15000)==15000
    obj._entry.data.update(powerwall_local_paired=True,powerwall_local_ip='gateway.local')
    assert namespace['_powerwall_service_power'](obj,'discharge',15000)==0
    # Automatic short window: local watts instead of a targetless tariff episode.
    obj._powerwall_auto_fast_window=lambda direction,watts:True
    assert namespace['_powerwall_service_power'](obj,'discharge',15000)==15000
    assert namespace['_powerwall_service_power'](obj,'charge',1,fast_window=False)==0


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
@pytest.mark.parametrize('source', ['user', 'optimizer'])
@pytest.mark.parametrize('preference', ['tariff', None])
async def test_tariff_control_reaches_cloud_without_reading_unreachable_gateway(direction, source, preference):
    from test_powerwall_battery_dispatch import load_routing, call
    from unittest.mock import AsyncMock
    ns, local, client, _ = load_routing(tesla_control_method='tariff')
    if preference is None:
        ns['entry'].data.pop('tesla_control_method')
    client.get_snapshot.side_effect = OSError('Powerwall LAN unreachable')
    native = SimpleNamespace(pending=False, adapter=SimpleNamespace(
        guard=AsyncMock(side_effect=OSError('Powerwall LAN unreachable'))))
    ns.update(_get_tesla_site_configs=lambda *_: [('site', 'token', 'provider')],
              _get_native_max_charge=AsyncMock(return_value=native), _native_max_context={})
    request = call(source=source, power_w=0)
    # None passes admission on to the existing confirmed cloud tariff path.
    if direction == 'charge':
        assert await ns['_try_native_max_charge'](request, 15, 9999999999) is None
    assert await ns['_try_local_powerwall_force'](direction, request, 15, 0) is None
    ns['_get_native_max_charge'].assert_not_awaited()
    client.get_snapshot.assert_not_awaited()
    client.dispatch_battery_power.assert_not_awaited()
    assert not local.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
@pytest.mark.parametrize('source', ['user', 'optimizer'])
async def test_legacy_resumed_tariff_control_keeps_cloud_route_and_incident(direction, source):
    from test_powerwall_battery_dispatch import load_routing, call
    from test_tesla_local_settings import recovery_context, resolve_recovery_backend
    from unittest.mock import Mock
    settings, runtime, saved = recovery_context()
    resolve_recovery_backend(settings)
    await settings['handle_resume_powerwall_settings'](SimpleNamespace(data={
        'entry_id': 'entry', 'site_id': 'site', 'incident_id': 'incident', 'acknowledge': True}))
    ns, local, client, _ = load_routing(tesla_control_method='tariff')
    settings['entry'].data['powerwall_local_ip'] = ns['entry'].data['powerwall_local_ip']
    ns['entry'] = settings['entry']
    ns['hass'] = settings['hass']
    ns['_local_powerwall_runtime'] = runtime
    ns['active_battery_system'] = settings['active_battery_system']
    ns['_get_tesla_site_configs'] = lambda *_: [('site', 'token', 'provider')]
    ns['_get_native_max_charge'] = AsyncMock(side_effect=AssertionError('must use cloud tariff'))
    # Isolate admission from the separate, retained restore owner in this fixture.
    runtime.pop('pending_tesla_restore', None)
    request = call(source=source, power_w=0)
    if direction == 'charge':
        assert await ns['_try_native_max_charge'](request, 15, 9999999999) is None
    assert await ns['_try_local_powerwall_force'](direction, request, 15, 0) is None
    assert ns['active_battery_system'] == 'tesla'
    ns['_get_native_max_charge'].assert_not_awaited()
    client.get_snapshot.assert_not_awaited()
    client.dispatch_battery_power.assert_not_awaited()
    settings['get_local_transport'] = Mock(side_effect=AssertionError('local settings stay suspended'))
    cloud = AsyncMock(return_value=True)
    assert await settings['dispatch_powerwall_setting'](
        ns['hass'], ns['entry'], site_id='site', updates={'default_real_mode': 'autonomous'},
        cloud_call=cloud, is_current=lambda: True, deadline=time.monotonic() + 1,
        label='legacy tariff prerequisite')
    cloud.assert_awaited_once()
    assert runtime['powerwall_settings_pending']['resume_cloud'] is True
    assert not saved['tesla_settings_pending'].get('terminal')
    assert not local.pending


@pytest.mark.parametrize('changes,expected', [
    ({}, True),
    ({'method': 'local'}, False),
    ({'power': 500}, False),
    ({'power': False}, False),
    ({'grid_target': 1000}, False),
    ({'pending_patch': {'resume_cloud': False}}, False),
    ({'pending_patch': {'resume_cloud': 1}}, False),
    ({'pending_patch': {'id': ''}}, False),
    ({'pending_patch': {'site_id': 'other'}}, False),
    ({'handoff': None}, False),
    ({'handoff': 'other'}, False),
    ({'site': None}, False),
    ({'stale_runtime': True}, False),
])
def test_auto_cloud_handoff_requires_current_exact_incident_and_targetless_request(changes, expected):
    from test_powerwall_battery_dispatch import load_routing, call
    ns, _, client, _ = load_routing(tesla_control_method=changes.get('method', 'auto'))
    runtime = ns['_local_powerwall_runtime']
    ns['entry'].data['tesla_energy_site_id'] = changes.get('site', 'site')
    pending = {'id': 'incident', 'site_id': 'site', 'resume_cloud': True,
               'restore_basis': {'saved_operation_mode': 'backup'}}
    pending.update(changes.get('pending_patch', {}))
    runtime['powerwall_settings_pending'] = pending
    runtime['powerwall_settings_cloud_handoff'] = changes.get('handoff', 'incident')
    before = {**pending, 'restore_basis': dict(pending['restore_basis'])}
    if changes.get('stale_runtime'):
        ns['hass'].data['power_sync']['entry'] = {}
    request = call(power_w=changes.get('power', 0))
    if 'grid_target' in changes:
        request.data['grid_import_target_w'] = changes['grid_target']
    assert ns['_cloud_tariff_control_requested'](request) is expected
    assert pending == before
    client.get_snapshot.assert_not_awaited()
    client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_tesla_can_change_control_method_after_cleanup():
    from test_powerwall_battery_dispatch import load_routing
    from test_tesla_local_settings import resolve_recovery_backend
    from unittest.mock import Mock
    ns, local, client, _ = load_routing(tesla_control_method='tariff')
    entry = ns['entry']
    entry.data.pop('battery_system')
    entry.data['tesla_energy_site_id'] = 'site'
    resolve_recovery_backend(ns)
    ns['hass'].config_entries = SimpleNamespace(async_get_entry=lambda _: entry,
        async_update_entry=Mock(side_effect=lambda current, **kw: setattr(current, 'options', kw['options'])))
    await ns['_set_tesla_control_method']('local')
    assert entry.options['tesla_control_method'] == 'local'
    client.dispatch_battery_power.assert_not_awaited()
    assert not local.pending


@pytest.mark.parametrize('data,options,expected', [
    ({'tesla_energy_site_id': 'site'}, {}, 'tesla'),
    ({}, {'tesla_energy_site_id': 'site'}, 'tesla'),
    ({}, {}, None),
    ({'tesla_energy_site_id': 'site', 'battery_system': 'goodwe'}, {}, 'goodwe'),
    ({'tesla_energy_site_id': 'site'}, {'battery_system': 'sungrow'}, 'sungrow'),
    ({'tesla_energy_site_id': 'site', 'goodwe_host': 'inverter'}, {}, 'goodwe'),
])
def test_legacy_tesla_inference_preserves_explicit_and_other_backend_precedence(data, options, expected):
    from test_tesla_local_settings import resolve_recovery_backend
    ns = {'entry': SimpleNamespace(entry_id='entry', data=data, options=options),
          'hass': SimpleNamespace(data={'power_sync': {'entry': {}}})}
    resolve_recovery_backend(ns)
    assert ns['active_battery_system'] == expected


@pytest.mark.asyncio
async def test_tariff_preference_keeps_an_explicit_watt_target_local():
    from test_powerwall_battery_dispatch import load_routing, call
    ns, local, client, _ = load_routing(tesla_control_method='tariff')
    result = await ns['_try_local_powerwall_force']('charge', call(power_w=500), 15, 500)
    assert result['control_path'] == 'powerwall_local_dispatch'
    client.dispatch_battery_power.assert_awaited_once()
    await local.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('preference', ['tariff', 'local', 'auto'])
async def test_all_preferences_keep_numeric_discharge_local_when_export_preference_is_omitted(preference):
    from test_powerwall_battery_dispatch import load_routing, call
    ns, local, client, _ = load_routing(tesla_control_method=preference)
    client.get_snapshot.return_value.raw['config']['site_info'].pop('customer_preferred_export_rule', None)
    try:
        result = await ns['_try_local_powerwall_force']('discharge', call(power_w=500), 15, 500)
        assert result['control_path'] == 'powerwall_local_dispatch'
        client.dispatch_battery_power.assert_awaited_once()
    finally:
        await local.stop()


@pytest.mark.asyncio
async def test_tariff_control_cannot_abandon_uncertain_local_cleanup():
    from test_powerwall_battery_dispatch import load_routing, call
    ns, local, client, _ = load_routing(tesla_control_method='tariff')
    await local.start('charge', 500, 120)
    client.resume_battery_operation.return_value = False
    with pytest.raises(RuntimeError, match='cleanup remains pending'):
        await ns['_try_local_powerwall_force']('charge', call(power_w=0), 15, 0)
    assert local.pending
    client.resume_battery_operation.return_value = True
    await local.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('reservation', ['armed', 'unobserved', 'managed', 'native_max'])
async def test_cloud_tariff_keeps_shared_ev_and_native_ownership_guards(reservation):
    from test_powerwall_battery_dispatch import load_routing, call
    ns, local, client, _ = load_routing(tesla_control_method='tariff')
    ns['site_identity'] = lambda entry: 'site'
    budget = importlib.import_module(PREFIX + ".native_rate_budget").SharedRateBudget(None)
    budget.loaded = True
    if reservation == 'armed':
        budget.armed_sites.add('site')
    elif reservation == 'unobserved':
        budget.unobserved_w = Mock(return_value=1000)
    elif reservation == 'managed':
        budget.managed['car'] = {'site': 'site', 'reserved_w': 0}
    else:
        budget.entries['entry'] = {'site': 'site', 'native_max': {'token': 'owner'}}
    ns['hass'].data['power_sync_native_rate_budget'] = budget
    with pytest.raises(RuntimeError, match='headroom|owns this site'):
        await ns['_try_local_powerwall_force']('charge', call(power_w=0), 15, 0)
    client.get_snapshot.assert_not_awaited()
    client.dispatch_battery_power.assert_not_awaited()
    assert not local.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('unlimited', [True, False])
async def test_cloud_tariff_charge_ignores_ev_reservation_without_site_import_limit(unlimited):
    """Ticket 240: a retained Solar Surplus reservation blocked every cloud
    grid charge although the site had no import limit to protect."""
    from test_powerwall_battery_dispatch import load_routing, call
    ns, local, client, _ = load_routing(tesla_control_method='tariff')
    ns['site_identity'] = lambda entry: 'site'
    seen = []
    def unlimited_site(entry, runtime):
        seen.append(runtime)
        return unlimited
    ns['tariff_charge_needs_no_ev_headroom'] = unlimited_site
    ns['RUNTIME_KEY'] = 'power_sync_native_rate_budget'
    budget = importlib.import_module(PREFIX + ".native_rate_budget").SharedRateBudget(None)
    budget.loaded = True
    budget.managed['car'] = {'site': 'site', 'reserved_w': 7360}
    ns['hass'].data['power_sync_native_rate_budget'] = budget
    if unlimited:
        await ns['_try_local_powerwall_force']('charge', call(power_w=0), 15, 0)
        assert not await ns['_cloud_tariff_charge_headroom_blocked'](0)
    else:
        with pytest.raises(RuntimeError, match='headroom'):
            await ns['_try_local_powerwall_force']('charge', call(power_w=0), 15, 0)
        assert await ns['_cloud_tariff_charge_headroom_blocked'](0)
    assert seen and all(runtime is ns['_local_powerwall_runtime'] for runtime in seen)
    # Discharge and the durable reservation itself are unchanged.
    assert 'car' in budget.managed
    client.dispatch_battery_power.assert_not_awaited()
    assert not local.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
async def test_tariff_waits_for_durable_native_ownership_before_falling_through(direction):
    from test_powerwall_battery_dispatch import load_routing, call
    from unittest.mock import AsyncMock
    ns, _, client, _ = load_routing(tesla_control_method='tariff')
    budget = SimpleNamespace(loaded=False)
    async def load():
        budget.loaded = True
    budget.load = AsyncMock(side_effect=load)
    budget.native_max_claim = lambda site: {'token': 'persisted-owner'} if budget.loaded else None
    ns['site_identity'] = lambda entry: 'site'
    ns['hass'].data['power_sync_native_rate_budget'] = budget
    with pytest.raises(RuntimeError, match='owns this site'):
        await ns['_try_local_powerwall_force'](direction, call(power_w=0), 15, 0)
    budget.load.assert_awaited_once()
    client.dispatch_battery_power.assert_not_awaited()


def _pending_restore_routing(*, paired=True, outcome="restored", force_active=True):
    """Tariff routing after a stop's restore write failed to verify (ticket 463).

    The failed stop handed the Powerwall to self-consumption, recorded a
    durable unfinished restore and scheduled one in-process retry.  A newer
    plan's export refresh can cancel that timer before it runs.
    """
    from test_powerwall_battery_dispatch import load_routing
    from unittest.mock import AsyncMock
    ns, _, client, _ = load_routing(paired=paired, tesla_control_method='tariff')
    runtime = ns['_local_powerwall_runtime']
    marker = {'reason': 'one or more Tesla restore writes failed',
              '_skip_backup_reserve_restore': True}
    runtime['pending_tesla_restore'] = marker
    discharge = ns['force_discharge_state']
    discharge.update(active=force_active, source='optimizer', scope='external',
                     commitment_eligible=False, saved_operation_mode='autonomous')

    async def restore(call):
        assert ns['_command_generation'] == [0]
        if outcome == 'restored':
            runtime['pending_tesla_restore'] = None
            discharge.update(active=False, saved_operation_mode=None)
            return {'success': True, 'error': None}
        return {'success': False, 'error': 'one or more Tesla restore writes failed'}

    ns['handle_restore_normal'] = AsyncMock(side_effect=restore)
    return ns, client, marker


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
@pytest.mark.parametrize('source', ['optimizer', 'user'])
async def test_tariff_force_finishes_unfinished_restore_before_new_plan(direction, source):
    from test_powerwall_battery_dispatch import call
    ns, client, marker = _pending_restore_routing()
    request = call(source=source, power_w=0, duration=30)

    assert await ns['_try_local_powerwall_force'](direction, request, 30, 0) is None

    ns['handle_restore_normal'].assert_awaited_once()
    restore = ns['handle_restore_normal'].await_args.args[0]
    assert restore.data == {
        'source': 'optimizer' if source == 'optimizer' else 'force_cleanup',
        '_confirm_restore': True,
        '_allow_monitoring_restore': True,
        '_skip_backup_reserve_restore': True,
    }
    assert ns['_local_powerwall_runtime']['pending_tesla_restore'] is None
    assert ns['force_discharge_state']['active'] is False
    # The force path itself has not superseded anything before the tariff route.
    assert ns['_command_generation'] == [0]
    client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('force_active', [True, False])
async def test_tariff_force_refuses_without_superseding_restore_that_cannot_finish(force_active):
    from test_powerwall_battery_dispatch import call
    ns, client, marker = _pending_restore_routing(outcome='pending', force_active=force_active)
    request = call(source='optimizer', power_w=0, duration=30)

    with pytest.raises(RuntimeError, match='restoration remains pending'):
        await ns['_try_local_powerwall_force']('discharge', request, 30, 0)

    ns['handle_restore_normal'].assert_awaited_once()
    assert ns['_local_powerwall_runtime']['pending_tesla_restore'] is marker
    assert ns['force_discharge_state']['active'] is force_active
    assert ns['_command_generation'] == [0]
    client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['restored', 'pending'])
async def test_unpaired_tariff_force_finishes_or_refuses_unfinished_restore(outcome):
    """Cloud-only sites send a positive power and skip the paired tariff gate."""
    from test_powerwall_battery_dispatch import call
    ns, client, marker = _pending_restore_routing(paired=False, outcome=outcome, force_active=False)
    request = call(source='optimizer', power_w=5000, duration=30)

    if outcome == 'restored':
        assert await ns['_try_local_powerwall_force']('discharge', request, 30, 5000) is None
        assert ns['_local_powerwall_runtime']['pending_tesla_restore'] is None
    else:
        with pytest.raises(RuntimeError, match='restoration remains pending'):
            await ns['_try_local_powerwall_force']('discharge', request, 30, 5000)
        assert ns['_local_powerwall_runtime']['pending_tesla_restore'] is marker
    ns['handle_restore_normal'].assert_awaited_once()
    assert ns['_command_generation'] == [0]


@pytest.mark.asyncio
async def test_local_watt_force_keeps_existing_cleanup_with_unfinished_tariff_restore():
    """Only Tariff control re-runs the restore; Local V1R watts are unchanged."""
    from test_powerwall_battery_dispatch import call
    ns, client, marker = _pending_restore_routing(force_active=False)
    local = ns['_local_powerwall_runtime']['powerwall_battery_dispatch']
    try:
        result = await ns['_try_local_powerwall_force']('charge', call(power_w=500), 15, 500)
        assert result['control_path'] == 'powerwall_local_dispatch'
    finally:
        await local.stop()
    ns['handle_restore_normal'].assert_not_awaited()
    assert ns['_local_powerwall_runtime']['pending_tesla_restore'] is marker


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', ['powerwall_local_recovery_pending',
                                   'optimizer_force_restart_restore_pending'])
async def test_tariff_force_leaves_other_restore_owners_to_their_recovery(owner):
    from test_powerwall_battery_dispatch import call
    ns, client, marker = _pending_restore_routing()
    ns['_local_powerwall_runtime'][owner] = True

    with pytest.raises(RuntimeError, match='pending'):
        await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 30, 0)

    ns['handle_restore_normal'].assert_not_awaited()
    assert ns['_local_powerwall_runtime']['pending_tesla_restore'] is marker


@pytest.mark.asyncio
async def test_tariff_cleanup_cannot_continue_from_a_replaced_setup():
    from test_powerwall_battery_dispatch import load_routing, call
    from unittest.mock import AsyncMock
    ns, _, client, _ = load_routing(tesla_control_method='tariff')
    async def replace():
        ns['hass'].data['power_sync']['entry'] = {}
    ns['_stop_local_powerwall_dispatch'] = AsyncMock(side_effect=replace)
    with pytest.raises(RuntimeError, match='authorization changed'):
        await ns['_try_local_powerwall_force']('charge', call(power_w=0), 15, 0)
    client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('setting', ['operation_mode', 'grid_charging'])
@pytest.mark.parametrize('accepted', [True, False])
async def test_tariff_unpaired_settings_keep_confirmed_cloud_fallback(setting, accepted):
    from test_tesla_local_settings import settings_context, load_function
    from test_tesla_grid_control import tesla_grid_control
    ns, _ = settings_context(paired=False)
    ns.update(_command_generation=[0], _tesla_charge_kick_generation=[0], _tesla_operation_generation=[0],
              _record_tesla_settings_submission=AsyncMock(),
              async_get_clientsession=lambda hass: object(),
              _tesla_force_set_operation_mode=AsyncMock(return_value=accepted),
              async_set_tesla_grid_charging_confirmed=AsyncMock(return_value=tesla_grid_control.TeslaGridWriteOutcome(
                  tesla_grid_control.TeslaGridWriteStatus.APPLIED if accepted else tesla_grid_control.TeslaGridWriteStatus.REJECTED)),
              TeslaGridWriteStatus=tesla_grid_control.TeslaGridWriteStatus,
              get_tesla_api_base_url=lambda *args: 'https://tesla.test',
              CONF_FLEET_API_BASE_URL='base', CONF_POWERWALL_LOCAL_DIN='powerwall_local_din')
    fn=load_function(ROOT/'__init__.py', '_tesla_force_apply_'+setting, ns, strip_imports=True)
    result=await fn([('site','token','fleet')], 'autonomous' if setting=='operation_mode' else True, reason='force charge')
    assert result['confirmed_sites'] == (['site'] if accepted else [])
    assert result['failed_sites'] == ([] if accepted else ['site'])
    (ns['_tesla_force_set_operation_mode'] if setting=='operation_mode' else ns['async_set_tesla_grid_charging_confirmed']).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('local_active', [False, True])
@pytest.mark.parametrize('restored', [False, True])
async def test_preference_change_finishes_pending_cloud_restore_after_local_stop(local_active, restored):
    """Ticket 409: local resume does not complete an older cloud restore."""
    from test_powerwall_battery_dispatch import load_routing
    from unittest.mock import AsyncMock, Mock
    ns, local, client, _ = load_routing(tesla_control_method='local')
    entry = ns['entry']
    runtime = ns['_local_powerwall_runtime']
    marker = {'reason': 'grid charging restore failed', '_skip_backup_reserve_restore': True}
    runtime['pending_tesla_restore'] = marker
    runtime['optimizer_force_restart_restore_pending'] = True
    save = Mock(side_effect=lambda current, **values: setattr(current, 'options', values['options']))
    ns['hass'].config_entries = SimpleNamespace(async_get_entry=lambda key: entry, async_update_entry=save)
    events = []
    async def restore(call):
        assert not local.pending
        assert call.data['_force_restore'] is True
        assert call.data['_confirm_restore'] is True
        assert call.data['_skip_backup_reserve_restore'] is True
        events.append('restore')
        if restored:
            runtime['pending_tesla_restore'] = None
            runtime['optimizer_force_restart_restore_pending'] = False
        # A normal service return alone does not prove completion.
    ns['handle_restore_normal'] = AsyncMock(side_effect=restore)
    if local_active:
        await local.start('discharge', 2000, 120)
    if restored:
        await ns['_set_tesla_control_method']('tariff')
        assert entry.options['tesla_control_method'] == 'tariff'
        save.assert_called_once()
        assert runtime['pending_tesla_restore'] is None
    else:
        with pytest.raises(RuntimeError, match='cleanup remains pending'):
            await ns['_set_tesla_control_method']('tariff')
        save.assert_not_called()
        assert policy.control_method({**entry.data, **entry.options}) == 'local'
        assert runtime['pending_tesla_restore'] == marker
    assert events == ['restore']
    assert not runtime.get('tesla_control_method_changing')
    if local_active:
        client.dispatch_battery_power.assert_awaited_once()
    else:
        client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.parametrize('method', ['auto', 'local'])
def test_permission_refusal_holds_local_control_for_a_day(method):
    """Firmware 27.2.0 refuses every local command ("operation 1770 not
    granted"). Hold local control for a day, not the transient-fault window."""
    runtime={"powerwall_local": {"coordinator": SimpleNamespace(data=snapshot(),last_success_monotonic=time.monotonic())}}
    now=time.monotonic()
    policy.record_gateway_fault(runtime, now=now, refused=True)
    after_transient=now+policy.GATEWAY_FAULT_TARIFF_SECONDS+1
    assert policy.gateway_fault_active(runtime, now=after_transient)
    assert policy.local_retry_held(runtime, now=after_transient)
    if method == "auto":
        assert policy.runtime_route(runtime,config(tesla_control_method=method),"charge")=="tariff"
    after_day=now+policy.LOCAL_REFUSED_SECONDS+1
    assert not policy.gateway_fault_active(runtime, now=after_day)
    assert not policy.local_retry_held(runtime, now=after_day)


def test_accepted_local_command_clears_the_refusal():
    runtime={}
    policy.record_gateway_fault(runtime, refused=True)
    assert policy.local_refusal_active(runtime)
    assert policy.clear_local_refusal(runtime)
    assert not policy.local_refusal_active(runtime)
    assert not policy.clear_local_refusal(runtime)


def test_transient_fault_does_not_hold_local_control_for_a_day():
    runtime={}
    now=time.monotonic()
    policy.record_gateway_fault(runtime, now=now)
    assert not policy.local_refusal_active(runtime, now=now)
    later=now+policy.GATEWAY_FAULT_TARIFF_SECONDS+1
    assert not policy.gateway_fault_active(runtime, now=later)


def test_permission_refusal_is_found_through_the_exception_chain():
    refused=RuntimeError("Gateway did not acknowledge local battery dispatch")
    refused.permission_refused=True
    try:
        try:
            raise refused
        except RuntimeError as inner:
            raise ValueError("cleanup failed") from inner
    except ValueError as outer:
        assert policy.is_permission_refusal(outer)
    assert not policy.is_permission_refusal(RuntimeError("timeout"))
    assert not policy.is_permission_refusal(None)


def test_parked_native_tariff_routes_only_local_v1r():
    """Ticket 244: a tariff Tesla will not confirm is never stacked with tariff forcing."""
    runtime = {"powerwall_native_max_charge": SimpleNamespace(parked=True),
               "force_discharge_state": {"active": True, "native_tariff_force": True}}
    for method in ("tariff", "local", "auto"):
        for optimizer in (False, True):
            assert policy.runtime_route(runtime, config(tesla_control_method=method), "discharge",
                                        optimizer=optimizer) == "local"
    runtime["powerwall_native_max_charge"] = SimpleNamespace(parked=False)
    assert policy.runtime_route(runtime, config(tesla_control_method="tariff"), "discharge") == "tariff"
