"""The final managed Tesla boundary commits prospective draw before handoff."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import importlib
from pathlib import Path
import sys
import math
import time
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).parents[1] / 'custom_components/power_sync'
NOW = 1800000000.0
VIN = '5YJ3E1EA7KF000001'


class Store:
    def __init__(self): self.data = None; self.hook = None
    async def async_load(self): return deepcopy(self.data)
    async def async_save(self, data):
        if self.hook: self.hook()
        self.data = deepcopy(data)


@pytest.fixture
def admission(monkeypatch):
    package = 'managed_admission_probe'
    for name, path in [(package, ROOT), (package+'.optimization', ROOT/'optimization'),
                       (package+'.automations', ROOT/'automations'),
                       (package+'.powerwall_local', ROOT/'powerwall_local')]:
        module = ModuleType(name); module.__path__ = [str(path)]
        monkeypatch.setitem(sys.modules, name, module)
    m = importlib.import_module(package+'.native_rate_admission')
    b = importlib.import_module(package+'.native_rate_budget')
    monkeypatch.setattr(m.time, 'time', lambda: NOW)
    stamp = datetime.fromtimestamp(NOW, timezone.utc)
    state = SimpleNamespace(entity_id='number.car_charge_current', state='10',
                            attributes={'min': 0, 'max': 32}, last_reported=stamp)
    def registration(entity, unique):
        return SimpleNamespace(entity_id=entity, unique_id=unique, device_id='car',
                               platform='tesla_fleet', config_entry_id='provider', disabled_by=None)
    number = registration(state.entity_id, 'amps')
    switch = registration('switch.car_charge', 'charging')
    registry = SimpleNamespace(entities={number.entity_id: number, switch.entity_id: switch})
    registry.async_get = registry.entities.get
    er = ModuleType('homeassistant.helpers.entity_registry'); er.async_get = lambda _: registry
    dr = ModuleType('homeassistant.helpers.device_registry')
    dr.async_get = lambda hass: getattr(hass, 'device_registry', None)
    ha = ModuleType('homeassistant'); helpers = ModuleType('homeassistant.helpers')
    ha.__path__ = []; helpers.__path__ = []; ha.helpers = helpers
    helpers.entity_registry = er; helpers.device_registry = dr
    for name, module in [('homeassistant',ha), ('homeassistant.helpers',helpers),
                         ('homeassistant.helpers.entity_registry',er),
                         ('homeassistant.helpers.device_registry',dr)]:
        monkeypatch.setitem(sys.modules, name, module)
    charge = {'timestamp': NOW, 'charger_voltage': 230, 'charger_phases': 1,
              'charge_current_request': 10, 'charger_power': 2.3,
              'charger_actual_current': 10, 'charging_state': 'Charging'}
    provider = SimpleNamespace(entry_id='provider', runtime_data=SimpleNamespace(vehicles=[SimpleNamespace(vin=VIN,
        device=SimpleNamespace(id='car', identifiers={('tesla_fleet', VIN)}),
        coordinator=SimpleNamespace(last_update_success=True, data={'charge_state': charge}))]))
    snapshot = SimpleNamespace(grid_w=6000, load_w=5000, solar_w=0, battery_w=-1000,
        raw={'config': {'site_info': {'max_site_meter_power_ac': 15, 'min_site_meter_power_ac': -10}}})
    entry = SimpleNamespace(entry_id='one', data={'tesla_energy_site_id':'site'}, options={})
    local = SimpleNamespace(data=snapshot, last_success_ts=NOW, last_update_success=True)
    runtime = {'entry': entry, 'powerwall_local': {'coordinator': local}}
    store = Store(); budget = b.SharedRateBudget(store, clock=lambda: NOW)
    asyncio.run(budget.load())
    budget.armed_sites.add('site')
    hass = SimpleNamespace(data={b.RUNTIME_KEY: budget, 'power_sync': {'one': runtime}},
        states=SimpleNamespace(get=lambda entity: state if entity == state.entity_id else None),
        config_entries=SimpleNamespace(async_entries=lambda domain: [provider] if domain=='tesla_fleet' else []))
    context = {'entry':entry,'runtime':runtime,'vin':VIN,'params':{},'hass':hass}
    token = m._EV_SUBMISSION_CONTEXT.set(context)
    yield SimpleNamespace(m=m, b=b, hass=hass, entry=entry, runtime=runtime, state=state,
                          snapshot=snapshot, charge=charge, budget=budget, store=store,
                          provider=provider, local=local)
    m._EV_SUBMISSION_CONTEXT.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [0, 4000])
async def test_recorded_native_limit_applies_without_gateway_field(admission, limit):
    a = admission
    native = importlib.import_module(a.m.__package__ + '.powerwall_local.native_site_limits')
    a.snapshot.raw['config']['site_info'].pop('max_site_meter_power_ac')
    a.runtime['native_site_limits_state'] = {'identity': native.identity_for_entry(a.entry),
        'operational': {'import_limit_w': limit}}
    evidence = a.m._site_evidence(a.hass, a.entry, a.runtime, VIN, {})
    assert evidence['cap_w'] == limit
    with pytest.raises(a.m.SiteImportAdmissionDenied):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert not a.budget.managed


@pytest.mark.parametrize('case,expected', [
    ('gateway_unset', True),
    # Ticket 240 follow-up: the gateway holds its own limit (17 kW report).
    ('gateway_limit', True),
    ('powersync_limit', False), ('recorded_limit', False),
    ('powersync_limit_above_gateway', True), ('powersync_limit_below_gateway', False),
    ('powersync_limit_gateway_unset', False), ('powersync_limit_no_gateway', False),
    # Ben 2026-12-12: no limit set anywhere never blocks, even unread.
    ('gateway_field_missing', True), ('no_local_snapshot', True),
    ('config_read_failed', True), ('invalid_gateway_limit', True),
    ('home_power_mains_limit', False), ('home_power_unset', True),
    ('no_automation_store', True)])
def test_tariff_charge_needs_no_ev_headroom_only_without_a_powersync_held_limit(
        admission, case, expected):
    """Ticket 240: cloud tariff charging skips the EV-headroom refusal unless
    PowerSync itself must hold an import limit the gateway does not enforce."""
    a = admission
    info = a.snapshot.raw['config']['site_info']
    info['max_site_meter_power_ac'] = 1e9
    a.runtime['automation_store'] = SimpleNamespace(_data={})
    if case == 'home_power_mains_limit':
        a.runtime['automation_store']._data['home_power_settings'] = {'max_grid_import_amps': 63}
    elif case == 'home_power_unset':
        a.runtime['automation_store']._data['home_power_settings'] = {'max_grid_import_amps': 0}
    elif case == 'no_automation_store':
        del a.runtime['automation_store']
    if case in ('gateway_limit', 'powersync_limit_above_gateway', 'powersync_limit_below_gateway',
                'powersync_limit_no_gateway'):
        info['max_site_meter_power_ac'] = 17
    if case in ('powersync_limit', 'powersync_limit_gateway_unset'):
        a.entry.options = {'optimization_max_grid_import_w': 9000}
    elif case == 'powersync_limit_above_gateway':
        a.entry.options = {'optimization_max_grid_import_w': 20000}
    elif case == 'powersync_limit_below_gateway':
        a.entry.options = {'optimization_max_grid_import_w': 9000}
    elif case == 'powersync_limit_no_gateway':
        a.entry.options = {'optimization_max_grid_import_w': 20000}
        a.runtime['powerwall_local'] = {}
    elif case == 'recorded_limit':
        native = importlib.import_module(a.m.__package__ + '.powerwall_local.native_site_limits')
        a.runtime['native_site_limits_state'] = {'identity': native.identity_for_entry(a.entry),
            'operational': {'import_limit_w': 8000}}
    elif case == 'gateway_field_missing':
        info.pop('max_site_meter_power_ac')
    elif case == 'no_local_snapshot':
        a.runtime['powerwall_local'] = {}
    elif case == 'config_read_failed':
        a.snapshot.raw['config'] = None
    elif case == 'invalid_gateway_limit':
        info['max_site_meter_power_ac'] = -5
    assert a.m.tariff_charge_needs_no_ev_headroom(a.entry, a.runtime) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize('amps,increase', [(20, True), (5, False)])
async def test_cap_revision_fences_increases_but_keeps_reductions(admission, amps, increase):
    a = admission
    a.runtime['native_site_limits_revision'] = 1
    a.store.hook = lambda: a.runtime.update(native_site_limits_revision=2)
    if increase:
        with pytest.raises(a.m.SiteImportAdmissionDenied):
            await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=amps)
        assert not a.budget.managed
    else:
        assert await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=amps)


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['tesla_fleet', 'teslemetry'])
async def test_native_start_uses_charge_acquisition_time_not_equal_ha_number(admission, platform):
    a = admission
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = platform
    a.provider.runtime_data.vehicles[0].device.identifiers = {(platform, VIN)}
    a.hass.config_entries.async_entries = lambda domain: [a.provider] if domain == platform else []
    a.state.last_reported = datetime.fromtimestamp(NOW - 300, timezone.utc)
    a.charge.update(charger_actual_current=0, charger_power=0, charging_state='Stopped')

    assert await a.m.prepare_ev_submission(a.hass, 'switch.car_charge', operation='start')
    assert a.budget.managed[VIN]['target_amps'] == 10
    assert a.state.last_reported.timestamp() == NOW - 300


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['tesla_fleet', 'teslemetry'])
async def test_native_stopped_reconciliation_uses_two_fresh_charge_documents(admission, monkeypatch, platform):
    a = admission
    now = [NOW]
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    a.budget.clock = lambda: now[0]
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = platform
    a.provider.runtime_data.vehicles[0].device.identifiers = {(platform, VIN)}
    a.hass.config_entries.async_entries = lambda domain: [a.provider] if domain == platform else []
    a.state.last_reported = datetime.fromtimestamp(NOW - 300, timezone.utc)
    a.budget.armed_sites.clear()
    await a.budget.admit_managed(VIN, {
        'entry_id': 'one', 'site': 'site', 'identity': f'{platform}:provider:car:amps',
        'entity_id': a.state.entity_id, 'setting_entity_id': a.state.entity_id,
        'target_amps': 5, 'target_w': 4500, 'reserved_w': 28800,
        'submitted_at': NOW - 100, 'operation': 'rate', 'uncertain': True,
    }, {}, lambda: True)
    a.charge.update(charger_actual_current=0, charger_power=0, charging_state='Stopped',
                    charge_current_request=15)
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert a.budget.managed[VIN]['reserved_w'] == 28800
    now[0] += 4
    a.charge['timestamp'] = now[0]
    a.local.last_success_ts = now[0]
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN not in a.budget.managed
    assert a.state.last_reported.timestamp() == NOW - 300


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['tesla_fleet', 'teslemetry'])
async def test_passive_settlement_cannot_commit_after_lifecycle_revocation(
    admission, monkeypatch, platform,
):
    a = admission
    now, active = [NOW], [True]
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    a.budget.clock = lambda: now[0]
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = platform
    a.provider.runtime_data.vehicles[0].device.identifiers = {(platform, VIN)}
    a.hass.config_entries.async_entries = lambda domain: [a.provider] if domain == platform else []
    a.budget.armed_sites.clear()
    assert await a.budget.admit_managed(VIN, {
        'entry_id': 'one', 'site': 'site', 'identity': f'{platform}:provider:car:amps',
        'entity_id': a.state.entity_id, 'setting_entity_id': a.state.entity_id,
        'target_amps': 32, 'target_w': 28800, 'reserved_w': 28800,
        'submitted_at': NOW - 100, 'operation': 'rate', 'uncertain': True,
    }, {}, lambda: True)
    a.charge.update(charger_actual_current=0, charger_power=0, charging_state='Disconnected')
    await a.m.refresh_managed_records(a.hass, a.budget, is_current=lambda: active[0])
    now[0] += 4
    a.charge['timestamp'] = a.local.last_success_ts = now[0]
    a.store.hook = lambda: active.__setitem__(0, False)
    await a.m.refresh_managed_records(a.hass, a.budget, is_current=lambda: active[0])
    assert active[0] is False
    assert VIN in a.budget.managed
    assert VIN in a.store.data['managed']
    assert a.budget.managed[VIN]['uncertain'] is True


@pytest.mark.asyncio
async def test_current_and_start_reuse_one_vin_demand_without_double_counting(admission):
    a = admission
    assert await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert a.store.data['managed'][VIN]['reserved_w'] == 4600
    assert await a.m.prepare_ev_submission(a.hass, 'switch.car_charge', operation='start')
    assert len(a.budget.managed) == 1
    assert a.budget.managed[VIN]['reserved_w'] == 4600


def test_modern_teslemetry_command_uses_native_current_setting(admission, monkeypatch):
    a = admission
    command = SimpleNamespace(entity_id='button.modern_start', unique_id='modern',
                              device_id='teslemetry-device', platform='teslemetry_bluetooth',
                              config_entry_id='commands', disabled_by=None)
    native = SimpleNamespace(entity_id='number.native_current', state='12',
                             attributes={}, last_reported=a.state.last_reported)
    registry = SimpleNamespace(entities={command.entity_id: command})
    states = {command.entity_id: command, native.entity_id: native}
    a.hass.states.get = states.get
    commands = ModuleType('managed_admission_probe.teslemetry_bluetooth_commands')
    commands.native_current_entity = lambda _hass, entity_id: (
        native.entity_id if entity_id == command.entity_id else None)
    monkeypatch.setitem(sys.modules, commands.__name__, commands)
    setting = a.m._current_setting(
        a.hass, registry, command, command.entity_id, 'start')
    assert setting is native
    native.state = 'unknown'
    assert a.m._current_setting(
        a.hass, registry, command, command.entity_id, 'rate') is None
    assert a.m._current_setting(
        a.hass, registry, command, 'button.other', 'start') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('source_domain', ['tesla_fleet', 'teslemetry'])
async def test_native_max_reconcile_refreshes_exact_provider_and_meter_twice(
    admission, monkeypatch, source_domain,
):
    a = admission
    now = [NOW]
    a.m.time.time = lambda: now[0]
    a.budget.clock = lambda: now[0]
    coordinator = a.provider.runtime_data.vehicles[0].coordinator
    refreshes = []

    async def provider_refresh():
        refreshes.append(source_domain)
        now[0] += 1
        a.charge.update(timestamp=now[0], charging_state='Stopped', charger_actual_current=0,
                        charger_power=0)
        a.state.last_reported = a.stamp(now[0]) if hasattr(a, 'stamp') else datetime.fromtimestamp(now[0], timezone.utc)
        a.local.last_success_ts = now[0]

    async def local_refresh():
        refreshes.append('meter')
        now[0] += 1
        a.local.last_success_ts = now[0]
        a.state.last_reported = datetime.fromtimestamp(now[0], timezone.utc)

    coordinator.async_request_refresh = provider_refresh
    a.local.async_request_refresh = local_refresh
    a.charge['timestamp'] = NOW - 30
    a.hass.config_entries.async_entries = lambda domain: (
        [a.provider] if domain == source_domain else []
    )
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = source_domain
    a.provider.runtime_data.vehicles[0].device.identifiers = {(source_domain, VIN)}
    async def advance(seconds):
        now[0] += seconds
    monkeypatch.setattr(a.m.asyncio, 'sleep', advance)
    a.budget.armed_sites.clear()
    await a.budget.admit_managed(VIN, {
        'entry_id': 'one', 'site': 'site', 'identity': f'{source_domain}:provider:car:amps',
        'entity_id': a.state.entity_id, 'setting_entity_id': a.state.entity_id,
        'target_amps': 15, 'target_w': 3450, 'reserved_w': 4600,
        'submitted_at': NOW - 10, 'operation': 'rate', 'uncertain': True,
    }, {}, lambda: True)

    assert await a.m.reconcile_managed_for_native_max(
        a.hass, a.budget, 'site', settle_seconds=3,
    )
    assert VIN not in a.budget.managed
    assert refreshes.count(source_domain) == 2
    assert refreshes.count('meter') == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['empty', 'active_owner', 'other_site'])
async def test_native_max_reconcile_does_not_refresh_empty_or_unsafe_records(admission, case):
    a = admission
    calls = []
    coordinator = a.provider.runtime_data.vehicles[0].coordinator

    async def provider_refresh():
        calls.append('provider')
        raise AssertionError('provider refresh must be gated')

    async def local_refresh():
        calls.append('meter')
        raise AssertionError('meter refresh must be gated')

    coordinator.async_request_refresh = provider_refresh
    a.local.async_request_refresh = local_refresh
    if case != 'empty':
        a.budget.armed_sites.clear()
        await a.budget.admit_managed(VIN, {
            'entry_id': 'one', 'site': 'site' if case == 'active_owner' else 'other',
            'identity': 'tesla_fleet:provider:car:amps', 'reserved_w': 4600,
        }, {}, lambda: True)
    if case == 'active_owner':
        a.runtime['ev_ownership'] = {VIN: {'owner': 'powersync'}}

    result = await a.m.reconcile_managed_for_native_max(a.hass, a.budget, 'site')
    assert calls == []
    assert result is (case != 'active_owner')
    if case != 'empty':
        assert VIN in a.budget.managed


@pytest.mark.asyncio
async def test_native_max_reconcile_provider_failure_or_stale_report_keeps_journal(admission):
    a = admission
    a.budget.armed_sites.clear()
    await a.budget.admit_managed(VIN, {
        'entry_id': 'one', 'site': 'site', 'identity': 'tesla_fleet:provider:car:amps',
        'entity_id': a.state.entity_id, 'setting_entity_id': a.state.entity_id,
        'target_amps': 15, 'target_w': 3450, 'reserved_w': 4600,
        'submitted_at': NOW - 10, 'operation': 'rate', 'uncertain': True,
    }, {}, lambda: True)
    a.charge['timestamp'] = NOW - 30

    async def failed_refresh():
        raise OSError('provider unavailable')

    a.provider.runtime_data.vehicles[0].coordinator.async_request_refresh = failed_refresh
    assert not await a.m.reconcile_managed_for_native_max(
        a.hass, a.budget, 'site', settle_seconds=0,
    )
    assert VIN in a.budget.managed


@pytest.mark.asyncio
async def test_native_max_reconcile_cannot_retire_record_after_new_provider_task(admission):
    a = admission
    now = [NOW]
    a.m.time.time = lambda: now[0]
    a.budget.clock = lambda: now[0]
    a.budget.armed_sites.clear()
    await a.budget.admit_managed(VIN, {
        'entry_id': 'one', 'site': 'site', 'identity': 'tesla_fleet:provider:car:amps',
        'entity_id': a.state.entity_id, 'setting_entity_id': a.state.entity_id,
        'target_amps': 15, 'target_w': 3450, 'reserved_w': 4600,
        'submitted_at': NOW - 10, 'operation': 'rate', 'uncertain': True,
    }, {}, lambda: True)
    release = asyncio.Event()
    provider_task = None

    async def provider_refresh():
        nonlocal provider_task
        provider_task = asyncio.create_task(release.wait())
        a.budget.managed_tasks[VIN] = provider_task
        now[0] += 1
        a.charge.update(timestamp=now[0], charging_state='Stopped', charger_actual_current=0)
        a.state.last_reported = datetime.fromtimestamp(now[0], timezone.utc)
        a.local.last_success_ts = now[0]

    a.provider.runtime_data.vehicles[0].coordinator.async_request_refresh = provider_refresh
    result = await a.m.reconcile_managed_for_native_max(
        a.hass, a.budget, 'site', settle_seconds=3,
    )
    assert not result and VIN in a.budget.managed
    release.set()
    await provider_task


def test_local_ble_reconciliation_requires_exact_configured_vin_mapping(admission, monkeypatch):
    a = admission
    a.entry.data.update(
        ev_provider='tesla_ble',
        tesla_ble_entity_prefix='car_a,car_b',
        tesla_ble_vehicle_mapping=f'{VIN}=car_a',
    )
    stamp = datetime.fromtimestamp(NOW, timezone.utc)
    ble = ModuleType('managed_admission_probe.tesla_ble')
    current = SimpleNamespace(state='0', entity_id='sensor.car_a_charge_current')
    charging = SimpleNamespace(state='Stopped', entity_id='sensor.car_a_charging_state')
    receipts = {
        'sensor.car_a_charge_current_received': SimpleNamespace(state=stamp),
        'sensor.car_a_charging_state_received': SimpleNamespace(state=stamp),
    }
    a.hass.states.get = lambda entity: receipts.get(entity)
    ble.get_tesla_ble_charge_current_state = lambda _hass, prefix: current if prefix == 'car_a' else None
    ble.get_tesla_ble_charging_state = lambda _hass, prefix: charging if prefix == 'car_a' else None
    ble.get_tesla_ble_observed_at = lambda _hass, state: stamp if state is not None else None
    ble.get_tesla_ble_companion_state = lambda hass, entity_id, suffix: hass.states.get(f'{entity_id}{suffix}')
    monkeypatch.setitem(sys.modules, ble.__name__, ble)
    telemetry = importlib.import_module('managed_admission_probe.native_rate_telemetry')
    report = telemetry._ble_vehicle_report(a.hass, a.entry, VIN)
    assert report['charge_state']['charger_actual_current'] == 0
    assert report['charge_state']['charging_state'] == 'Stopped'
    receipts.pop('sensor.car_a_charge_current_received')
    assert telemetry._ble_vehicle_report(a.hass, a.entry, VIN) is None
    receipts['sensor.car_a_charge_current_received'] = SimpleNamespace(state=stamp)
    a.entry.data['tesla_ble_vehicle_mapping'] = f'{VIN}=car_b'
    assert telemetry._ble_vehicle_report(a.hass, a.entry, VIN) is None
    a.entry.data['tesla_ble_vehicle_mapping'] = f'{VIN}=unconfigured'
    assert telemetry._ble_vehicle_report(a.hass, a.entry, VIN) is None


@pytest.mark.parametrize('power,shared,expected', [('0', True, 0), ('0.0', True, 0), ('1.2', True, None), ('0', False, None)])
def test_ble_report_proves_zero_draw_from_receipted_power(admission, monkeypatch, power, shared, expected):
    """Live 2026-11-30: the owner's bridges receipt charge power, not current.

    Without a receipted current the local report was always missing, so every
    BLE start needed a cloud read and failed with Teslemetry out of credits.
    A receipted 0 kW reading from the car's own bridge proves 0 A.
    """
    a = admission
    a.entry.data.update(
        ev_provider='both',
        tesla_ble_entity_prefix='car_a',
        tesla_ble_vehicle_mapping=f'{VIN}=car_a',
    )
    stamp = datetime.fromtimestamp(NOW, timezone.utc)
    ble = ModuleType('managed_admission_probe.tesla_ble')
    current = SimpleNamespace(state='0', entity_id='sensor.car_a_charge_current')
    power_state = SimpleNamespace(state=power, entity_id='sensor.car_a_charge_power')
    charging = SimpleNamespace(state='Stopped', entity_id='sensor.car_a_charging_state')
    receipts = {
        'sensor.car_a_charge_power_received': SimpleNamespace(state=stamp),
        'sensor.car_a_charging_state_received': SimpleNamespace(state=stamp),
    }
    a.hass.states.get = lambda entity: receipts.get(entity)
    ble.get_tesla_ble_charge_current_state = lambda _hass, prefix: current if prefix == 'car_a' else None
    ble.get_tesla_ble_charge_power_state = lambda _hass, prefix: power_state if prefix == 'car_a' else None
    ble.get_tesla_ble_charging_state = lambda _hass, prefix: charging if prefix == 'car_a' else None
    ble.get_tesla_ble_observed_at = lambda _hass, state: stamp if state is not None else None
    ble.get_tesla_ble_companion_state = lambda hass, entity_id, suffix: hass.states.get(f'{entity_id}{suffix}')
    ble.tesla_ble_states_share_bridge = lambda _hass, prefix, *states: shared and prefix == 'car_a'
    monkeypatch.setitem(sys.modules, ble.__name__, ble)
    telemetry = importlib.import_module('managed_admission_probe.native_rate_telemetry')
    report = telemetry._ble_vehicle_report(a.hass, a.entry, VIN)
    if expected is None:
        assert report is None
    else:
        assert report['charge_state']['charger_actual_current'] == expected
        assert report['charge_state']['timestamp'] == NOW


@pytest.mark.parametrize('voltage,phases,expected_w', [
    ('230', None, 7000), ('230', '3', 7000), ('230', '2', None), (None, None, None), ('12', None, None),
    ('legacy:230', None, 7000)])
def test_ble_report_measures_a_charging_car_from_receipted_power(admission, monkeypatch, voltage, phases,
                                                                 expected_w):
    """Live 2026-12-22: TESSY charged at 7 kW over BLE from a power-only bridge.

    The local report was missing for any nonzero power, so the car's 7.4 kW
    managed reservation was never offset by its measured draw. The battery
    charge was then refused for lack of grid import headroom with the grid
    at 0 kW. A receipted charging power is the car's measured draw.
    """
    a = admission
    a.entry.data.update(
        ev_provider='both',
        tesla_ble_entity_prefix='car_a',
        tesla_ble_vehicle_mapping=f'{VIN}=car_a',
    )
    stamp = datetime.fromtimestamp(NOW, timezone.utc)
    ble = ModuleType('managed_admission_probe.tesla_ble')
    power_state = SimpleNamespace(state='7', entity_id='sensor.car_a_charge_power')
    charging = SimpleNamespace(state='Charging', entity_id='sensor.car_a_charging_state')
    states = {
        'sensor.car_a_charge_power_received': SimpleNamespace(state=stamp),
        'sensor.car_a_charging_state_received': SimpleNamespace(state=stamp),
    }
    if voltage is not None and voltage.startswith('legacy:'):
        states['sensor.car_a_charge_voltage'] = SimpleNamespace(state=voltage.split(':')[1])
    elif voltage is not None:
        states['sensor.car_a_charger_voltage'] = SimpleNamespace(state=voltage)
    if phases is not None:
        states['sensor.car_a_charger_phases'] = SimpleNamespace(state=phases)
    a.hass.states.get = lambda entity: states.get(entity)
    ble.get_tesla_ble_charge_current_state = lambda _hass, prefix: None
    ble.get_tesla_ble_charge_power_state = lambda _hass, prefix: power_state if prefix == 'car_a' else None
    ble.get_tesla_ble_charging_state = lambda _hass, prefix: charging if prefix == 'car_a' else None
    ble.get_tesla_ble_observed_at = lambda _hass, state: stamp if state is not None else None
    ble.get_tesla_ble_companion_state = lambda hass, entity_id, suffix: hass.states.get(f'{entity_id}{suffix}')
    ble.tesla_ble_states_share_bridge = lambda _hass, prefix, *states: prefix == 'car_a'
    monkeypatch.setitem(sys.modules, ble.__name__, ble)
    telemetry = importlib.import_module('managed_admission_probe.native_rate_telemetry')
    # Consumers that need location, battery level or limit never get this
    # partial charge-only document (it would read as away and empty).
    assert telemetry._ble_vehicle_report(a.hass, a.entry, VIN) is None
    report = telemetry._ble_vehicle_report(a.hass, a.entry, VIN, measured_draw=True)
    if expected_w is None:
        assert report is None
        return
    charge = report['charge_state']
    assert charge['charging_state'] == 'Charging'
    assert charge['timestamp'] == NOW
    measured = charge['charger_actual_current'] * telemetry.charging_unit_w(charge, {})
    assert measured == pytest.approx(expected_w)
    # A three-phase profile never triples a draw the bridge didn't report as three-phase.
    if phases is None:
        assert telemetry.charging_unit_w(charge, {'voltage': 230, 'phases': 3}) == 0


def test_site_evidence_uses_entry_aware_ble_report(admission, monkeypatch):
    a = admission
    telemetry = importlib.import_module('managed_admission_probe.native_rate_telemetry')
    local = {'charge_state': {
        'timestamp': NOW, 'charger_actual_current': 7,
        'charger_voltage': 230, 'charger_phases': 1,
        'charging_state': 'Charging'}}
    monkeypatch.setattr(telemetry, 'vehicle_report_for_entry',
                        lambda hass, entry, vin, measured_draw=False: local)
    monkeypatch.setattr(telemetry, 'vehicle_report',
                        lambda *_: (_ for _ in ()).throw(AssertionError('cloud-only report used')))
    evidence = a.m._site_evidence(a.hass, a.entry, a.runtime, VIN, {})
    assert evidence['actual_ev_w'] == 1610


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [False, True])
async def test_ble_unknown_start_reconciles_when_exact_setting_later_recovers(
    admission, monkeypatch, restart,
):
    a = admission
    now = [NOW]
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    a.budget.clock = lambda: now[0]
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = 'esphome'
    a.budget.armed_sites.clear()
    a.state.state = 'unavailable'
    # A later request observes the original provider task as completed.
    assert await asyncio.create_task(a.m.prepare_ev_submission(
        a.hass, 'switch.car_charge', operation='start'))
    assert a.budget.managed[VIN]['setting_entity_id'] is None
    other = '5YJ3E1EA7KF000002'
    other_record = {
        'entry_id': 'one', 'site': 'site', 'identity': 'esphome:provider:other:amps',
        'entity_id': 'number.other_charging_amps', 'setting_entity_id': None,
        'target_amps': 10, 'target_w': 2300, 'reserved_w': 2300,
        'submitted_at': NOW, 'operation': 'rate', 'uncertain': True,
    }
    assert await a.budget.admit_managed(other, other_record, {}, lambda: True)
    before_other = deepcopy(a.budget.managed[other])
    if restart:
        a.budget = a.b.SharedRateBudget(a.store, clock=lambda: now[0])
        await a.budget.load()
        a.hass.data[a.b.RUNTIME_KEY] = a.budget

    # The exact bridge's setting was unavailable at Start but is measured now.
    # A fresh stopped report alone must still not retire the retained demand.
    a.charge.update(charging_state='Stopped', charger_actual_current=0, charger_power=0)
    for index in range(2):
        now[0] += 4
        a.charge['timestamp'] = now[0]
        a.local.last_success_ts = now[0]
        a.state.last_reported = datetime.fromtimestamp(now[0], timezone.utc)
        a.state.state = '10'
        await a.m.refresh_managed_records(a.hass, a.budget)
        if index == 0:
            assert VIN in a.budget.managed
    assert VIN not in a.budget.managed
    assert a.budget.managed[other] == before_other
    assert a.store.data['managed'][other] == before_other


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['esphome', 'tesla_fleet'])
@pytest.mark.parametrize('operation', ['start', 'rate'])
@pytest.mark.parametrize('restart', [False, True])
async def test_legacy_start_without_current_does_not_poison_later_commands(
    admission, platform, operation, restart,
):
    a = admission
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = platform

    # HA normalizes entity IDs with lower(); unlike dict.get, it rejects None.
    def get_state(entity_id):
        entity_id = entity_id.lower()
        return a.state if entity_id == a.state.entity_id else None

    a.hass.states.get = get_state
    a.budget.armed_sites.clear()
    a.state.state = 'unavailable'
    a.charge.pop('charge_current_request')
    assert await a.m.prepare_ev_submission(a.hass, 'switch.car_charge', operation='start')
    assert a.budget.managed[VIN]['setting_entity_id'] is None
    reserved = a.budget.managed[VIN]['reserved_w']

    if restart:
        a.budget = a.b.SharedRateBudget(a.store, clock=lambda: NOW)
        await a.budget.load()
        a.hass.data[a.b.RUNTIME_KEY] = a.budget

    # Missing readback must retain the uncertain demand, not abort all commands
    # or release capacity on the strength of a missing current setting.
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert a.budget.managed[VIN]['reserved_w'] == reserved
    a.state.state = '10'
    a.charge['charge_current_request'] = 10
    assert await a.m.prepare_ev_submission(
        a.hass,
        'switch.car_charge' if operation == 'start' else a.state.entity_id,
        operation=operation,
        amps=10 if operation == 'rate' else None,
    )
    assert a.budget.managed[VIN]['reserved_w'] >= reserved


@pytest.mark.asyncio
async def test_start_cannot_energize_unknown_or_zero_programmed_current(admission):
    a = admission
    for setting in ('unknown', '0'):
        a.state.state = setting
        a.charge['charge_current_request'] = setting
        assert not await a.m.prepare_ev_submission(a.hass, 'switch.car_charge', operation='start')
    assert not a.budget.managed


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['full_grid', 'stale_car', 'missing_limit', 'pending_battery'])
async def test_increase_rejects_missing_headroom_and_unverified_evidence(admission, failure):
    a = admission
    if failure == 'full_grid': a.snapshot.grid_w = 14900
    if failure == 'stale_car': a.charge['timestamp'] = NOW-16
    if failure == 'missing_limit': a.snapshot.raw['config']['site_info'].pop('max_site_meter_power_ac')
    if failure == 'pending_battery':
        a.runtime['powerwall_battery_dispatch'] = SimpleNamespace(charge_generation=None, _last_watts=-10000)
    if failure == 'stale_car':
        assert not await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
        assert not a.budget.managed
        return
    with pytest.raises(a.m.SiteImportAdmissionDenied):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert not a.budget.managed


@pytest.mark.asyncio
async def test_manual_setting_change_during_durable_commit_prevents_submission(admission):
    a = admission
    a.store.hook = lambda: setattr(a.state, 'state', '16')
    with pytest.raises(a.m.SiteImportAdmissionDenied):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert VIN not in a.budget.managed  # No provider submission was possible.


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation', ['revision', 'token', 'direction', 'capability'])
async def test_native_max_reduction_rechecks_ownership_after_admission(admission, monkeypatch, mutation):
    a = admission
    a.budget.armed_sites.clear()
    assert await a.budget.claim_native_max(
        'battery', 'site', 'original', NOW+60,
        ev_coexistence=mutation == 'capability')
    original = a.budget.admit_managed
    async def interleave(*args, **kwargs):
        ticket = await original(*args, **kwargs)
        assert ticket
        if mutation == 'revision':
            a.budget.revision += 1
        elif mutation == 'token':
            a.budget.entries['native_max:battery']['native_max']['token'] = 'replacement'
        elif mutation == 'direction':
            a.budget.entries['native_max:battery']['native_max']['direction'] = 'discharge'
        else:
            a.budget.entries['native_max:battery']['native_max']['ev_coexistence'] = False
        return ticket
    monkeypatch.setattr(a.budget, 'admit_managed', interleave)
    with pytest.raises(a.m.SiteImportAdmissionDenied, match='ownership changed'):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=9)
    assert VIN not in a.budget.managed
    assert a.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_missing_phase_metadata_cannot_authorize_an_increase(admission):
    a = admission; a.charge.pop('charger_phases')
    assert not await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert not a.budget.managed


@pytest.mark.asyncio
async def test_managed_increase_reserves_then_yields_battery_before_handoff(admission, monkeypatch):
    a = admission
    clock = [NOW]
    monkeypatch.setattr(a.m.time, 'time', lambda: clock[0])
    a.budget.clock = lambda: clock[0]
    a.snapshot.grid_w = 14900
    a.snapshot.battery_w = -10000
    calls = []
    async def refresh(generation):
        calls.append(generation)
        # The future EV draw is accounted for before this battery command.
        assert a.budget.unobserved_w('site') == 2300
        assert a.store.data['managed'][VIN]['reserved_w'] == 4600
        battery._last_watts = -7700
        return {'acknowledged_at': clock[0]}
    battery = SimpleNamespace(charge_generation=7, _last_watts=-10000,
                              refresh_current_generation=refresh)
    a.runtime['powerwall_battery_dispatch'] = battery
    reports = []
    async def next_report(_):
        clock[0] += 0.5
        a.snapshot.grid_w = 12600
        a.snapshot.battery_w = -7700
        a.runtime['powerwall_local']['coordinator'].last_success_ts = clock[0]
        a.charge['timestamp'] = clock[0]
        reports.append(clock[0])
    monkeypatch.setattr(a.m.asyncio, 'sleep', next_report)
    assert await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert calls == [7]
    assert len(reports) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['no_physical_headroom', 'generation_replaced', 'pairing_replaced',
    'reservation_changed', 'monitoring', 'licence', 'owner'])
async def test_managed_borrow_never_submits_without_stable_physical_capacity(admission, monkeypatch, failure):
    a = admission
    a.m._EV_SUBMISSION_CONTEXT.get()['params']['owner_mode'] = 'scheduled'
    allowed = [True]
    a.hass.data['power_sync_license_manager'] = SimpleNamespace(permits=lambda _: allowed[0])
    a.snapshot.grid_w = 14900
    a.snapshot.battery_w = -10000
    async def refresh(generation):
        if failure == 'generation_replaced': battery.charge_generation = generation+1
        if failure == 'pairing_replaced': a.entry.options['powerwall_local_din'] = 'replacement'
        if failure == 'reservation_changed': a.budget.revision += 1
        if failure == 'monitoring': a.entry.options['monitoring_mode'] = True
        if failure == 'licence': allowed[0] = False
        if failure == 'owner': a.runtime['ev_ownership'] = {VIN:{'owner':'powersync','owner_mode':'manual','session_id':'new'}}
        return {'acknowledged_at': NOW}
    battery = SimpleNamespace(charge_generation=7, _last_watts=-10000,
                              refresh_current_generation=refresh)
    a.runtime['powerwall_battery_dispatch'] = battery
    async def no_new_report(_): pass
    monkeypatch.setattr(a.m.asyncio, 'sleep', no_new_report)
    with pytest.raises(a.m.SiteImportAdmissionDenied):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert VIN not in a.budget.managed


def test_first_enable_withholds_native_authority_for_unjournaled_existing_managed_session(admission):
    a = admission
    a.runtime['entry'] = a.entry
    a.runtime['ev_ownership'] = {'OTHER': {'owner':'powersync','owner_mode':'scheduled'}}
    assert 'existing managed' in a.m.native_coexistence_reason(a.hass, 'site', a.budget)
    a.budget.managed['OTHER'] = {'entry_id':'one','site':'site'}
    assert a.m.native_coexistence_reason(a.hass, 'site', a.budget) is None
    a.runtime['ev_recovered_ownership'] = {'UNRECORDED': {'owner':'powersync'}}
    assert a.m.native_coexistence_reason(a.hass, 'site', a.budget)


def test_unsupported_charger_configuration_withholds_native_feature(admission):
    a = admission
    a.runtime['automation_store'] = SimpleNamespace(_data={'vehicle_charging_configs': [
        {'charger_type': 'zaptec', 'vehicle_id': 'other'}]})
    assert 'charger controller' in a.m.native_coexistence_reason(a.hass, 'site', a.budget)


@pytest.mark.asyncio
async def test_proven_unsent_increase_rolls_back_only_its_ticket(admission):
    a = admission
    assert await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=10)
    previous = deepcopy(a.budget.managed[VIN])
    a.store.hook = lambda: setattr(a.state, 'state', '16')
    with pytest.raises(a.m.SiteImportAdmissionDenied):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert a.budget.managed[VIN] == previous
    assert a.store.data['managed'][VIN] == previous


@pytest.mark.asyncio
@pytest.mark.parametrize('revoked', ['monitoring', 'licence', 'owner'])
async def test_final_managed_authority_is_rechecked_after_journal_wait(admission, revoked):
    a = admission
    a.m._EV_SUBMISSION_CONTEXT.get()['params']['owner_mode'] = 'scheduled'
    allowed = [True]
    a.hass.data['power_sync_license_manager'] = SimpleNamespace(permits=lambda _: allowed[0])
    def revoke():
        if revoked == 'monitoring': a.entry.options['monitoring_mode'] = True
        if revoked == 'licence': allowed[0] = False
        if revoked == 'owner': a.runtime['ev_ownership'] = {VIN:{'owner':'powersync','owner_mode':'manual','session_id':'new'}}
    a.store.hook = revoke
    with pytest.raises(a.m.SiteImportAdmissionDenied):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert not a.budget.managed


@pytest.mark.asyncio
async def test_manual_ev_action_retains_its_existing_licence_exemption(admission):
    a = admission
    a.hass.data['power_sync_license_manager'] = SimpleNamespace(permits=lambda _: False)
    assert await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)


@pytest.mark.asyncio
async def test_pending_manual_battery_command_reserves_capacity_before_ack(admission):
    a = admission
    a.runtime['powerwall_battery_dispatch'] = SimpleNamespace(
        charge_generation=None, _last_watts=0, prospective_charge_w=10000)
    with pytest.raises(a.m.SiteImportAdmissionDenied):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert not a.budget.managed


@pytest.mark.asyncio
async def test_battery_handoff_withholds_native_authority_until_legacy_state_is_restored(admission):
    a = admission
    async def force(_):
        assert a.m.native_coexistence_reason(a.hass, 'site', a.budget)
        a.runtime['force_charge_state'] = {'active':True}
    await a.m.guard_battery_transition(a.hass, a.entry, force)(None)
    assert a.runtime['native_rate_battery_transitions'] == 0
    assert a.m.native_coexistence_reason(a.hass, 'site', a.budget)
    a.runtime['force_charge_state']['active'] = False
    assert a.m.native_coexistence_reason(a.hass, 'site', a.budget) is None


def route_lock(a):
    module=importlib.import_module(a.m.__package__+'.powerwall_local.route_lock')
    lock=module.BatteryRouteLock()
    a.runtime['powerwall_battery_dispatch_route_lock']=lock
    return lock


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
@pytest.mark.parametrize('source', ['optimizer', 'user'])
@pytest.mark.parametrize('cancelled', [False, True, 'again'])
@pytest.mark.parametrize('site_scope', [False, True])
async def test_failed_tariff_cleanup_finishes_inside_battery_command(admission, direction, source, cancelled, site_scope):
    """A failed tariff must reach restore without reacquiring its optimizer lock."""
    import ast
    import logging
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from inspect import signature
    from conftest import load_power_sync_function
    from test_service_calls import CurrentServiceCall
    from test_ha_optimizer_runtime import Harness, guard

    a = admission
    harness = Harness()
    await harness.activate()
    manager = harness.client
    a.hass.data['power_sync_license_manager'] = manager
    lock = route_lock(a)
    if site_scope:
        controls = importlib.import_module(a.m.__package__ + '.powerwall_control')
        site = controls.coordinator_for(a.hass, a.entry)
        a.runtime['powerwall_site_control'] = site
        lock = site.route_lock
    owner = SimpleNamespace(hass=a.hass, entry_id=a.entry.entry_id)
    state = {'active': False, 'saved_tariff': {'name': 'original'}}
    restored = []
    journal = []
    preparing = asyncio.Event()
    restore_started = asyncio.Event()
    finish_restore = asyncio.Event()
    command_task = None

    async def handle_restore_normal(call):
        assert asyncio.current_task() is command_task
        assert lock.locked() and manager.control_lock(a.entry.entry_id).locked()
        assert state['active'] and state['saved_tariff'] == {'name': 'original'}
        restored.append(call.data)
        restore_started.set()
        await finish_restore.wait()
        state['active'] = False

    tree = ast.parse((ROOT / '__init__.py').read_text())
    name = f'_cleanup_failed_tesla_force_{direction}'
    helper = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    call = SimpleNamespace(data={'source': source, '_licensing_generation': 1}, context=None)
    now = datetime(2026, 10, 31, 0, 0, tzinfo=timezone.utc)
    namespace = {
        '__package__': a.m.__package__, 'hass': a.hass, 'entry': a.entry,
        '_command_generation': [1], '_restore_gen': 1, 'source': source, 'call': call,
        f'force_{direction}_state': state, 'dt_util': SimpleNamespace(utcnow=lambda: now),
        'timedelta': timedelta, '_LOGGER': logging.getLogger(__name__),
        '_tesla_force_retry_expiry': lambda state, expiry, **kwargs: expiry,
        'persist_force_mode_state': AsyncMock(side_effect=lambda: journal.append(deepcopy(state))),
        'handle_restore_normal': a.m.guard_battery_transition(a.hass, a.entry, handle_restore_normal),
        'make_service_call': load_power_sync_function('make_service_call',
            {'signature': signature, 'ServiceCall': CurrentServiceCall}, path=ROOT / 'service_calls.py'),
        'DOMAIN': 'power_sync', 'SERVICE_RESTORE_NORMAL': 'restore_normal',
        'async_dispatcher_send': lambda *args: None,
    }
    exec(compile(ast.Module(body=[helper], type_ignores=[]), str(ROOT / '__init__.py'), 'exec'), namespace)

    async def prepare():
        preparing.set()
        await asyncio.Event().wait()

    if cancelled:
        handler = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                       and n.name == f'handle_force_{direction}')
        cancellation = next(n for n in ast.walk(handler) if isinstance(n, ast.ExceptHandler)
                            and n.type is not None and ast.unparse(n.type) == 'asyncio.CancelledError')
        probe = ast.parse('async def failed_force(call):\n    try:\n        await prepare()\n    except asyncio.CancelledError:\n        raise').body[0]
        probe.body[0].handlers = [cancellation]
        namespace.update(asyncio=asyncio, prepare=prepare,
                         **{f'tesla_force_{direction}_mutated': True})
        exec(compile(ast.fix_missing_locations(ast.Module(body=[probe], type_ignores=[])),
                     str(ROOT / '__init__.py'), 'exec'), namespace)
        failed_force = namespace['failed_force']
    else:
        async def failed_force(_):
            await namespace[name]('tariff upload failed after prerequisite writes')
            return False

    service = a.m.guard_battery_transition(a.hass, a.entry, failed_force)
    async def request():
        if source == 'optimizer':
            return await guard.fenced_call(owner, lambda: service(call), f'force_{direction}')
        return await service(call)

    command_task = asyncio.create_task(request())
    competitor_entered = asyncio.Event()
    async def compete(_):
        competitor_entered.set()
    competitor = None
    try:
        if cancelled:
            await asyncio.wait_for(preparing.wait(), 0.5)
            command_task.cancel()
        await asyncio.wait_for(restore_started.wait(), 0.5)
        competitor = asyncio.create_task(a.m.guard_battery_transition(a.hass, a.entry, compete)(call))
        await asyncio.sleep(0)
        assert not competitor_entered.is_set()
        if cancelled == 'again':
            command_task.cancel()
        finish_restore.set()
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(command_task, 0.5)
        else:
            assert await asyncio.wait_for(command_task, 0.5) is False
        await asyncio.wait_for(competitor, 0.5)
    finally:
        finish_restore.set()
        for task in (command_task, competitor):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (command_task, competitor) if task is not None),
                             return_exceptions=True)
    assert len(restored) == 1
    assert state['active'] is (cancelled == 'again')
    assert journal[0]['active'] and journal[0]['saved_tariff'] == {'name': 'original'}
    if direction == 'discharge':
        assert journal[0]['command_status'] == 'restore_pending'
    assert restored[0]['_allow_monitoring_restore'] is True
    assert restored[0]['_tesla_restore_generation'] == 1
    assert not lock.locked() and not manager.control_lock(a.entry.entry_id).locked()
    assert a.runtime['native_rate_battery_transitions'] == 0
    assert not manager._manual_command_owners


@pytest.mark.asyncio
async def test_manual_discharge_does_not_deadlock_optimizer_waiting_for_battery_route(admission):
    from test_ha_optimizer_runtime import Harness, guard

    a = admission
    harness = Harness()
    await harness.activate()
    manager = harness.client
    a.hass.data['power_sync_license_manager'] = manager
    owner = SimpleNamespace(hass=a.hass, entry_id=a.entry.entry_id)
    lock = route_lock(a)
    optimizer_owns_control = asyncio.Event()
    manual_started = asyncio.Event()
    events = []
    old_epoch = manager.entries.get(a.entry.entry_id, {}).get('generation', 0)

    async def optimizer_handler(call):
        events.append('optimizer')
        return True

    async def manual_handler(call):
        # This is the real manual handler's ownership handoff, after its
        # validation and inside the production battery-transition guard.
        await manager.relinquish(a.entry.entry_id)
        events.append('manual')
        return True

    optimizer_service = a.m.guard_battery_transition(a.hass, a.entry, optimizer_handler)
    manual_service = a.m.guard_battery_transition(a.hass, a.entry, manual_handler)

    async def optimizer_request():
        async def send():
            optimizer_owns_control.set()
            await manual_started.wait()
            # Let the manual route enter (or queue for control ownership)
            # before the optimizer requests its route lock.
            await asyncio.sleep(0)
            return await optimizer_service(SimpleNamespace(data={'source': 'optimizer'}))
        return await guard.fenced_call(owner, send, 'force_discharge')

    async def manual_request():
        await optimizer_owns_control.wait()
        manual_started.set()
        return await manual_service(SimpleNamespace(data={'source': 'user'}))

    tasks = [asyncio.create_task(optimizer_request()), asyncio.create_task(manual_request())]
    try:
        assert await asyncio.wait_for(asyncio.gather(*tasks), 1) == [True, True]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert events == ['optimizer', 'manual']
    assert not lock.locked() and not manager.control_lock(a.entry.entry_id).locked()
    assert a.runtime['native_rate_battery_transitions'] == 0
    assert not guard.service_allowed(a.hass, {
        'source': 'optimizer', 'entry_id': a.entry.entry_id,
        '_licensing_generation': manager.admission.generation,
        '_licensing_entry_generation': old_epoch,
    }, 'handle_force_discharge')


@pytest.mark.asyncio
async def test_manual_wait_rechecks_setup_and_cleans_counters(admission):
    from test_ha_optimizer_runtime import Harness
    a = admission
    harness = Harness(); await harness.activate()
    manager = harness.client
    a.hass.data['power_sync_license_manager'] = manager
    lock = route_lock(a)
    events = []
    async def hardware(_): events.append('write')
    handler = a.m.guard_battery_transition(a.hass, a.entry, hardware)
    async with manager.control_lock(a.entry.entry_id):
        queued = asyncio.create_task(handler(None))
        await asyncio.sleep(0)
        assert not lock.locked()
        a.hass.data['power_sync'][a.entry.entry_id] = {}
    with pytest.raises(a.m.SiteImportAdmissionDenied, match='setup changed'):
        await queued
    assert not events and a.runtime['native_rate_battery_transitions'] == 0
    assert not lock.locked() and not manager.control_lock(a.entry.entry_id).locked()
    assert not manager._manual_command_owners


@pytest.mark.asyncio
async def test_manual_validation_and_nested_cleanup_preserve_ownership(admission):
    from test_ha_optimizer_runtime import Harness
    a = admission
    harness = Harness(); await harness.activate()
    manager = harness.client
    # Manual controls remain available without optimizer entitlement.
    manager.admission.suspend()
    a.hass.data['power_sync_license_manager'] = manager
    lock = route_lock(a)
    async def invalid(_): raise ValueError('invalid duration')
    with pytest.raises(ValueError, match='invalid duration'):
        await a.m.guard_battery_transition(a.hass, a.entry, invalid)(None)
    assert a.entry.entry_id not in manager.entries
    async def cleanup(_):
        await manager.relinquish(a.entry.entry_id)
    nested = a.m.guard_battery_transition(a.hass, a.entry, cleanup)
    async def manual(_):
        await nested(None)
    await asyncio.wait_for(a.m.guard_battery_transition(a.hass, a.entry, manual)(None), 1)
    assert manager.entries[a.entry.entry_id]['generation'] == 1
    assert not lock.locked() and not manager.control_lock(a.entry.entry_id).locked()
    assert not manager._manual_command_owners


@pytest.mark.asyncio
async def test_battery_route_serializes_competitors_but_allows_same_task_cleanup(admission):
    a=admission;lock=route_lock(a);entered=asyncio.Event();release=asyncio.Event();events=[]
    async def cleanup(_):events.append('cleanup')
    nested=a.m.guard_battery_transition(a.hass,a.entry,cleanup)
    async def first(_):
        events.append('first');entered.set();await release.wait()
        await nested(None);events.append('first_done')
    async def second(_):events.append('second')
    one=asyncio.create_task(a.m.guard_battery_transition(a.hass,a.entry,first)(None))
    await entered.wait()
    two=asyncio.create_task(a.m.guard_battery_transition(a.hass,a.entry,second)(None))
    await asyncio.sleep(0);assert events==['first']
    release.set();await asyncio.wait_for(asyncio.gather(one,two),1)
    assert events==['first','cleanup','first_done','second'] and not lock.locked()
    assert a.runtime['native_rate_battery_transitions']==0


@pytest.mark.asyncio
async def test_service_during_startup_waits_for_restore_and_old_handler_cannot_enter(admission):
    a=admission;lock=route_lock(a);events=[];entered=asyncio.Event();finish=asyncio.Event()
    a.runtime['native_max_startup_pending']=True
    async def hardware(_):events.append('control')
    handler=a.m.guard_battery_transition(a.hass,a.entry,hardware)
    async def recovery():
        async with lock:
            entered.set();await finish.wait();events.append('restore')
            a.runtime.pop('native_max_startup_pending')
    restore=asyncio.create_task(recovery());await entered.wait()
    service=asyncio.create_task(handler(None));await asyncio.sleep(0)
    assert events==[]
    finish.set();await asyncio.gather(restore,service)
    assert events==['restore','control']
    replacement={'native_max_startup_pending':True}
    a.hass.data['power_sync'][a.entry.entry_id]=replacement
    with pytest.raises(a.m.SiteImportAdmissionDenied,match='replaced setup'):
        await handler(None)
    assert events==['restore','control']


@pytest.mark.asyncio
async def test_cancelled_waiting_battery_command_does_not_take_or_poison_route(admission):
    a=admission;lock=route_lock(a);events=[]
    async def hardware(_):events.append('control')
    handler=a.m.guard_battery_transition(a.hass,a.entry,hardware)
    async with lock:
        queued=asyncio.create_task(handler(None));await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):await queued
    assert not events and a.runtime['native_rate_battery_transitions']==0
    await handler(None)
    assert events==['control'] and not lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize('with_budget', [True, False])
@pytest.mark.parametrize('deadline', [NOW, None, True, float('inf'), 'later'])
async def test_boost_start_deadline_blocks_expired_or_invalid_provider_admission(admission, with_budget, deadline):
    a = admission
    a.m._EV_SUBMISSION_CONTEXT.get()['params']['_boost_start_deadline'] = deadline
    if not with_budget:
        a.hass.data.pop(a.b.RUNTIME_KEY)
    with pytest.raises(a.m.SiteImportAdmissionDenied, match='deadline'):
        await a.m.prepare_ev_submission(a.hass, 'switch.car_charge', operation='start')
    assert not a.budget.managed


@pytest.mark.asyncio
async def test_boost_deadline_crossed_during_durable_admission_rolls_back_unsent_demand(admission, monkeypatch):
    a = admission
    assert await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=10)
    original = deepcopy(a.budget.managed[VIN])
    a.m._EV_SUBMISSION_CONTEXT.get()['params']['_boost_start_deadline'] = NOW + 5
    a.store.hook = lambda: monkeypatch.setattr(a.m.time, 'time', lambda: NOW + 10)
    with pytest.raises(a.m.SiteImportAdmissionDenied, match='deadline'):
        await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=20)
    assert a.budget.managed[VIN] == original
    assert a.store.data['managed'][VIN] == original


@pytest.mark.asyncio
async def test_boost_expiry_keeps_zero_current_cleanup_available(admission):
    a = admission
    a.m._EV_SUBMISSION_CONTEXT.get()['params']['_boost_start_deadline'] = NOW - 1
    assert await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=0)
    a.hass.data.pop(a.b.RUNTIME_KEY)
    assert await a.m.prepare_ev_submission(a.hass, 'switch.car_charge', operation='stop')


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'recovered', 'unremembered_source', 'wrong_device', 'wrong_entry', 'disabled',
    'blocked_route', 'sidecar_hold', 'stale_native', 'missing_native_setting',
    'charging', 'nonzero_power', 'active_owner', 'active_task',
    'route_changed_during_save', 'provider_changed_during_save',
    'cleared_route_recovered', 'cleared_route_ambiguous',
])
@pytest.mark.parametrize('selected_route', ['ha', 'ble'])
async def test_ble_retained_demand_uses_only_exact_recovered_native_proof(
    admission, monkeypatch, case, selected_route,
):
    a = admission
    now = [NOW]
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    a.budget.clock = lambda: now[0]
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    switch = registry.entities['switch.car_charge']
    switch.platform = 'esphome'
    native = registry.entities[a.state.entity_id]
    route = {'kind': selected_route, 'entity_id': native.entity_id}
    recovery = importlib.import_module(a.m.__package__ + '.tesla_ev_recovery')
    monkeypatch.setattr(recovery, 'get_vehicle_route', lambda *_: (
        None if route.get('kind') == 'cleared' else dict(route)))
    a.budget.armed_sites.clear()
    record = {
        'entry_id': 'one', 'site': 'site', 'identity': a.m._identity(switch),
        'entity_id': switch.entity_id, 'setting_entity_id': None,
        'target_amps': 80, 'target_w': 19200, 'reserved_w': 19200,
        'submitted_at': NOW - 10, 'operation': 'start', 'uncertain': True,
        'identities': [a.m._identity(switch), a.m._identity(native)],
    }
    # Load the durable history left by a BLE -> native recovery handoff.
    a.store.data = {'entries': {}, 'managed': {VIN: deepcopy(record)}}
    a.budget = a.b.SharedRateBudget(a.store, clock=lambda: now[0])
    await a.budget.load()
    a.hass.data[a.b.RUNTIME_KEY] = a.budget
    if case.startswith('cleared_route_'):
        route['kind'] = 'cleared'
    if case == 'cleared_route_ambiguous':
        other = SimpleNamespace(**vars(native))
        other.entity_id = 'number.other_charge_current'
        other.unique_id = 'other_amps'
        registry.entities[other.entity_id] = other
        a.budget.managed[VIN]['identities'].append(a.m._identity(other))
    a.charge.update(charging_state='Stopped', charger_actual_current=0, charger_power=0)
    # The recovered native document, not an optimistic HA number, supplies proof.
    a.state.state = 'unavailable'
    a.state.last_reported = datetime.fromtimestamp(NOW - 300, timezone.utc)
    if case == 'unremembered_source':
        a.budget.managed[VIN]['identities'] = [a.m._identity(switch)]
    elif case == 'wrong_device':
        native.device_id = 'other'
    elif case == 'wrong_entry':
        native.config_entry_id = 'other'
    elif case == 'disabled':
        native.disabled_by = 'user'
    elif case == 'blocked_route':
        route['kind'] = 'blocked'
    elif case == 'sidecar_hold':
        a.runtime['_tesla_ev_recovery_sidecar_hold'] = object()
    elif case == 'missing_native_setting':
        a.charge.pop('charge_current_request')
    elif case == 'charging':
        a.charge['charging_state'] = 'Charging'
    elif case == 'nonzero_power':
        a.charge['charger_power'] = 1
    elif case == 'active_owner':
        a.runtime['ev_ownership'] = {VIN: {'owner': 'powersync'}}
    pending = None
    if case == 'active_task':
        pending = asyncio.create_task(asyncio.Event().wait())
        a.budget.managed_tasks[VIN] = pending
    try:
        for index in range(2):
            now[0] += 4
            a.charge['timestamp'] = now[0] - (30 if case == 'stale_native' else 0)
            a.local.last_success_ts = now[0]
            if index == 1 and case == 'route_changed_during_save':
                a.store.hook = lambda: route.update(kind='blocked')
            elif index == 1 and case == 'provider_changed_during_save':
                a.store.hook = lambda: setattr(native, 'unique_id', 'replacement')
            await a.m.refresh_managed_records(a.hass, a.budget)
            if index == 0:
                assert VIN in a.budget.managed
        retired = (case in {'recovered', 'cleared_route_recovered'}
                   or case == 'unremembered_source' and selected_route == 'ble')
        assert (VIN not in a.budget.managed) is retired
        assert (VIN not in a.store.data['managed']) is retired
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['missing', 'wrong_device', 'wrong_entry', 'wrong_platform', 'disabled', 'stale'])
async def test_later_ble_setting_cannot_reconcile_from_ambiguous_or_stale_entity(
    admission, monkeypatch, case,
):
    a = admission
    now = [NOW]
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    a.budget.clock = lambda: now[0]
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = 'esphome'
    a.budget.armed_sites.clear()
    a.state.state = 'unavailable'
    assert await asyncio.create_task(a.m.prepare_ev_submission(
        a.hass, 'switch.car_charge', operation='start'))
    a.charge.update(charging_state='Stopped', charger_actual_current=0, charger_power=0)
    number = registry.entities[a.state.entity_id]
    if case == 'wrong_device':
        number.device_id = 'other'
    elif case == 'wrong_entry':
        number.config_entry_id = 'other'
    elif case == 'wrong_platform':
        number.platform = 'teslemetry'
    elif case == 'disabled':
        number.disabled_by = 'user'
    for _ in range(2):
        now[0] += 4
        a.charge['timestamp'] = now[0]
        a.local.last_success_ts = now[0]
        a.state.last_reported = datetime.fromtimestamp(now[0] - (30 if case == 'stale' else 0), timezone.utc)
        a.state.state = 'unavailable' if case == 'missing' else '10'
        await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed
    assert a.budget.managed[VIN]['uncertain'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('source_domain', ['tesla_fleet', 'teslemetry'])
@pytest.mark.parametrize('route_kind', [None, 'ha', 'ble'])
@pytest.mark.parametrize('device_info', [False, True])
async def test_native_max_reconciles_recovered_ble_record_using_two_exact_native_reads(
    admission, monkeypatch, source_domain, route_kind, device_info,
):
    a = admission
    now = [NOW]
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    number = registry.entities[a.state.entity_id]
    number.platform = source_domain
    switch = registry.entities['switch.car_charge']
    switch.platform = 'esphome'
    a.provider.runtime_data.vehicles[0].device.identifiers = {(source_domain, VIN)}
    if device_info:
        vehicle = a.provider.runtime_data.vehicles[0]
        vehicle.device = {'identifiers': {(source_domain, VIN)}, 'manufacturer': 'Tesla'}
        registered = SimpleNamespace(id='car', identifiers={(source_domain, VIN)})
        a.hass.device_registry = SimpleNamespace(devices={'car': registered})
        vehicle.coordinator.data = {'vin': VIN, **{
            'charge_state_' + key: value for key, value in a.charge.items()}}
    a.hass.config_entries.async_entries = lambda domain: [a.provider] if domain == source_domain else []
    recovery = importlib.import_module(a.m.__package__ + '.tesla_ev_recovery')
    monkeypatch.setattr(recovery, 'get_vehicle_route', lambda *_: (
        ({'kind': route_kind, 'entity_id': switch.entity_id if route_kind == 'ble' else number.entity_id}
         if route_kind else None)))
    record = {
        'entry_id': 'one', 'site': 'site', 'identity': a.m._identity(switch),
        'entity_id': switch.entity_id, 'setting_entity_id': None,
        'target_amps': 80, 'target_w': 19200, 'reserved_w': 19200,
        'submitted_at': NOW - 10, 'operation': 'start', 'uncertain': True,
        'identities': [a.m._identity(switch), a.m._identity(number)],
    }
    if route_kind == 'ble':
        ble_number = SimpleNamespace(entity_id='number.ble_charging_amps', unique_id='ble_amps',
            device_id=switch.device_id, platform='esphome', config_entry_id=switch.config_entry_id,
            disabled_by=None)
        registry.entities[ble_number.entity_id] = ble_number
        record['setting_entity_id'] = ble_number.entity_id
        ble_setting = SimpleNamespace(entity_id=ble_number.entity_id, state='10',
            last_reported=datetime.fromtimestamp(NOW - 300, timezone.utc))
        states = {a.state.entity_id: a.state, ble_number.entity_id: ble_setting}
        a.hass.states.get = states.get
    a.store.data = {'entries': {}, 'managed': {VIN: record}}
    a.budget = a.b.SharedRateBudget(a.store, clock=lambda: now[0])
    await a.budget.load()
    a.hass.data[a.b.RUNTIME_KEY] = a.budget
    a.state.state = 'unavailable'
    a.state.last_reported = datetime.fromtimestamp(NOW - 300, timezone.utc)
    calls = []

    async def provider_refresh():
        calls.append(source_domain)
        now[0] += 1
        a.charge.update(timestamp=now[0], charging_state='Stopped', charger_actual_current=0,
                        charger_power=0, charge_current_request=10)
        if device_info:
            a.provider.runtime_data.vehicles[0].coordinator.data = {'vin': VIN, **{
                'charge_state_' + key: value for key, value in a.charge.items()}}

    async def meter_refresh():
        calls.append('meter')
        now[0] += 1
        a.local.last_success_ts = now[0]

    async def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr(a.m.asyncio, 'sleep', advance)

    a.provider.runtime_data.vehicles[0].coordinator.async_request_refresh = provider_refresh
    a.local.async_request_refresh = meter_refresh
    if device_info:
        telemetry = importlib.import_module(a.m.__package__ + '.native_rate_telemetry')
        assert telemetry._native_charge_source(a.hass, VIN, number.entity_id) is not None
        assert telemetry.native_charge_setting(a.hass, VIN, number.entity_id) is not None
    assert await a.m.reconcile_managed_for_native_max(a.hass, a.budget, 'site', settle_seconds=3)
    assert VIN not in a.budget.managed
    assert calls.count(source_domain) == 2
    assert calls.count('meter') == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('domain', ['tesla_fleet', 'teslemetry'])
async def test_armed_start_uses_configured_voltage_for_fresh_zero_effect_standby(admission, domain):
    a = admission
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = domain
    a.provider.runtime_data.vehicles[0].device.identifiers = {(domain, VIN)}
    a.hass.config_entries.async_entries = lambda requested: [a.provider] if requested == domain else []
    a.m._EV_SUBMISSION_CONTEXT.get()['params'].update(voltage=240, phases=1)
    a.charge.update(charger_voltage=2, charging_state='Stopped',
                    charger_actual_current=0, charger_power=0)
    assert await a.m.prepare_ev_submission(a.hass, 'switch.car_charge', operation='start')
    assert a.budget.managed[VIN]['watts_per_amp'] == 240
    assert a.budget.managed[VIN]['reserved_w'] == 2400


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'charging', 'starting', 'unknown', 'current', 'power', 'missing_current',
    'missing_power', 'stale', 'future', 'missing_voltage', 'bad_voltage',
    'missing_phases', 'bad_phases', 'phase_conflict', 'negative_voltage',
])
async def test_standby_voltage_fallback_keeps_unproven_armed_start_closed(admission, case):
    a = admission
    profile = a.m._EV_SUBMISSION_CONTEXT.get()['params']
    profile.update(voltage=240, phases=1)
    a.charge.update(charger_voltage=2, charging_state='Stopped',
                    charger_actual_current=0, charger_power=0)
    if case in {'charging', 'starting', 'unknown'}:
        a.charge['charging_state'] = case
    elif case == 'current': a.charge['charger_actual_current'] = 1
    elif case == 'power': a.charge['charger_power'] = 1
    elif case == 'missing_current': a.charge.pop('charger_actual_current')
    elif case == 'missing_power': a.charge.pop('charger_power')
    elif case == 'stale': a.charge['timestamp'] = NOW - 16
    elif case == 'future': a.charge['timestamp'] = NOW + 1
    elif case == 'missing_voltage': profile.pop('voltage')
    elif case == 'bad_voltage': profile['voltage'] = 500
    elif case == 'missing_phases': profile.pop('phases')
    elif case == 'bad_phases': profile['phases'] = 2
    elif case == 'phase_conflict': a.charge['charger_phases'] = 3
    elif case == 'negative_voltage': a.charge['charger_voltage'] = -2
    assert not await a.m.prepare_ev_submission(a.hass, 'switch.car_charge', operation='start')
    assert not a.budget.managed


@pytest.mark.asyncio
async def test_plain_refusal_names_its_reason_and_success_clears_it(admission):
    """A False from admission must say why; the caller reports it to the user."""
    a = admission
    assert await a.m.prepare_ev_submission(
        a.hass, 'number.unregistered_amps', operation='rate', amps=10) is False
    assert a.m.last_ev_submission_refusal() == (
        'charge-current entity number.unregistered_amps has no entity-registry identity')

    assert await a.m.prepare_ev_submission(a.hass, a.state.entity_id, operation='rate', amps=5)
    assert a.m.last_ev_submission_refusal() is None


def _paired_ble(a, monkeypatch, provider='both'):
    """Install an exact VIN-mapped bridge whose receipts the test advances.

    Like the shipped charging-freshness packages, the bridge receipts its
    charging state and charge power, but not its measured current.
    """
    a.entry.data.update(ev_provider=provider, tesla_ble_entity_prefix='car_a',
                        tesla_ble_vehicle_mapping=f'{VIN}=car_a')
    bridge = SimpleNamespace(at=NOW, draw_at=NOW, state='Disconnected', amps='0', power='0',
                             receipts={'charging_state', 'charge_power'})
    ble = ModuleType('managed_admission_probe.tesla_ble')
    entities = {name: SimpleNamespace(entity_id=f'sensor.car_a_{name}')
                for name in ('charging_state', 'charge_current', 'charge_power')}
    def reading(name, value):
        def get(_hass, prefix):
            if prefix != 'car_a':
                return None
            entities[name].state = getattr(bridge, value)
            return entities[name]
        return get
    ble.get_tesla_ble_charging_state = reading('charging_state', 'state')
    ble.get_tesla_ble_charge_current_state = reading('charge_current', 'amps')
    ble.get_tesla_ble_charge_power_state = reading('charge_power', 'power')
    def observed(_hass, state):
        if state is None:
            return None
        at = bridge.at if state is entities['charging_state'] else bridge.draw_at
        return datetime.fromtimestamp(at, timezone.utc)
    ble.get_tesla_ble_observed_at = observed
    def companion(_hass, entity_id, suffix):
        name = entity_id.removeprefix('sensor.car_a_')
        if suffix != '_received' or name not in bridge.receipts:
            return None
        return SimpleNamespace(state=datetime.fromtimestamp(
            bridge.at if name == 'charging_state' else bridge.draw_at, timezone.utc).isoformat())
    ble.get_tesla_ble_companion_state = companion
    monkeypatch.setitem(sys.modules, ble.__name__, ble)
    return bridge


async def _stale_cloud_reservation(a, monkeypatch, now, platform='teslemetry'):
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    a.budget.clock = lambda: now[0]
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = platform
    a.provider.runtime_data.vehicles[0].device.identifiers = {(platform, VIN)}
    a.hass.config_entries.async_entries = lambda domain: [a.provider] if domain == platform else []
    a.budget.armed_sites.clear()
    assert await a.budget.admit_managed(VIN, {
        'entry_id': 'one', 'site': 'site', 'identity': f'{platform}:provider:car:amps',
        'entity_id': a.state.entity_id, 'setting_entity_id': a.state.entity_id,
        'target_amps': 32, 'target_w': 7360, 'reserved_w': 7360,
        'submitted_at': NOW - 100, 'operation': 'rate', 'uncertain': True,
    }, {}, lambda: True)
    # The stopped/unplugged car's cloud document stays minutes old.
    a.charge.update(charger_actual_current=0, charger_power=0, charging_state='Complete',
                    timestamp=NOW - 600)


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['teslemetry', 'tesla_fleet', 'esphome'])
@pytest.mark.parametrize('state', ['Disconnected', 'Complete', 'Stopped'])
async def test_paired_ble_stop_releases_reservation_without_fresh_cloud_report(
    admission, monkeypatch, platform, state,
):
    a = admission
    now = [NOW]
    bridge = _paired_ble(a, monkeypatch)
    await _stale_cloud_reservation(a, monkeypatch, now, platform)
    bridge.state = state
    # A Powerwall reading well apart from the bridge receipt is not required.
    a.local.last_success_ts = now[0] + 1
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed
    now[0] += 9
    bridge.at = bridge.draw_at = now[0] - 4
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN not in a.budget.managed
    assert VIN not in a.store.data['managed']


@pytest.mark.asyncio
async def test_paired_ble_unplug_releases_without_any_draw_receipt(admission, monkeypatch):
    a = admission
    now = [NOW]
    bridge = _paired_ble(a, monkeypatch)
    await _stale_cloud_reservation(a, monkeypatch, now)
    bridge.receipts = {'charging_state'}
    bridge.power = 'None'
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed
    now[0] += 5
    bridge.at = now[0]
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN not in a.budget.managed


@pytest.mark.asyncio
@pytest.mark.parametrize('between,released', [
    ('quiet', True), ('charging', False), ('owner', False), ('too_far_apart', False), ('new_command', False),
])
async def test_slow_polling_bridge_unplug_releases_reservation(admission, monkeypatch, between, released):
    """Ticket 206: idle-car BLE receipts minutes apart never formed a pair."""
    a = admission
    now = [NOW]
    bridge = _paired_ble(a, monkeypatch)
    await _stale_cloud_reservation(a, monkeypatch, now)
    await a.m.refresh_managed_records(a.hass, a.budget)
    gap = 1200 if between == 'too_far_apart' else 60
    for step in range(1, gap // 20):
        now[0] = NOW + step * 20
        a.local.last_success_ts = now[0]
        if step == 1 and between == 'charging':
            bridge.state = 'Charging'
        elif step == 1 and between == 'owner':
            a.runtime['ev_ownership'] = {VIN: {'owner': 'powersync'}}
        elif step == 1 and between == 'new_command':
            a.budget.managed[VIN]['submitted_at'] = NOW + 20
        else:
            bridge.state = 'Disconnected'
            a.runtime.pop('ev_ownership', None)
        await a.m.refresh_managed_records(a.hass, a.budget)
        assert VIN in a.budget.managed  # a receipt past 15 s is never enough alone
    now[0] = NOW + gap
    bridge.at = bridge.draw_at = now[0]
    a.local.last_success_ts = now[0]
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert (VIN not in a.budget.managed) is released


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'charging', 'drawing_current', 'drawing_power', 'complete_without_draw_receipt',
    'unreceipted_state', 'same_receipt', 'stale_receipt', 'before_command',
    'cloud_only_provider', 'missing_receipt', 'unmapped_vin', 'active_owner',
    'recovered_lease', 'blocked_route', 'sidecar_hold', 'active_task',
    'bridge_changed_during_save', 'state_changed_between_receipts',
])
async def test_paired_ble_stop_keeps_reservation_without_exact_fresh_proof(
    admission, monkeypatch, case,
):
    a = admission
    now = [NOW]
    bridge = _paired_ble(a, monkeypatch,
                         provider='fleet_api' if case == 'cloud_only_provider' else 'both')
    await _stale_cloud_reservation(a, monkeypatch, now)
    recovery = importlib.import_module(a.m.__package__ + '.tesla_ev_recovery')
    if case == 'charging':
        bridge.state = 'Charging'
    elif case == 'drawing_current':
        bridge.receipts.add('charge_current')
        bridge.amps = '6'
    elif case == 'drawing_power':
        bridge.power = '1.2'
    elif case == 'complete_without_draw_receipt':
        bridge.state = 'Complete'
        bridge.receipts = {'charging_state'}
    elif case == 'unreceipted_state':
        bridge.receipts = {'charge_power'}
    elif case == 'before_command':
        bridge.at = bridge.draw_at = NOW - 200
    elif case == 'missing_receipt':
        bridge.receipts = set()
    elif case == 'unmapped_vin':
        a.entry.data['tesla_ble_vehicle_mapping'] = '5YJ3E1EA7KF000002=car_a'
    elif case == 'active_owner':
        a.runtime['ev_ownership'] = {VIN: {'owner': 'powersync'}}
    elif case == 'recovered_lease':
        a.runtime['ev_recovered_ownership'] = {VIN: {'owner': 'scheduled'}}
    elif case == 'blocked_route':
        monkeypatch.setattr(recovery, 'get_vehicle_route', lambda *_: {'kind': 'blocked'})
    elif case == 'sidecar_hold':
        a.runtime['_tesla_ev_recovery_sidecar_hold'] = object()
    pending = None
    if case == 'active_task':
        pending = asyncio.create_task(asyncio.Event().wait())
        a.budget.managed_tasks[VIN] = pending
    try:
        for index in range(3):
            if index:
                now[0] += 5
                if case not in {'same_receipt', 'before_command'}:
                    bridge.at = bridge.draw_at = now[0] - (20 if case == 'stale_receipt' else 0)
            if index == 1 and case == 'state_changed_between_receipts':
                bridge.state = 'Complete'
            if index == 2 and case == 'state_changed_between_receipts':
                bridge.state = 'Charging'
            if index == 1 and case == 'bridge_changed_during_save':
                a.store.hook = lambda: setattr(bridge, 'state', 'Charging')
            a.local.last_success_ts = now[0]
            await a.m.refresh_managed_records(a.hass, a.budget)
        assert VIN in a.budget.managed
        assert VIN in a.store.data['managed']
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


def _away_planner(monkeypatch, admission, location):
    module = ModuleType(admission.m.__package__ + '.automations.ev_charging_planner')
    seen = []

    async def get_ev_location(hass, entry, vehicle_vin=None, *, allow_cached=True,
                              max_report_age_seconds=None):
        # The release must ask for current evidence only (no cached location).
        assert allow_cached is False
        assert max_report_age_seconds == admission.m._AWAY_REPORT_MAX_AGE_SECONDS
        seen.append(vehicle_vin)
        return location[0]

    module.get_ev_location = get_ev_location
    module._configured_ble_prefixes = lambda entry, vin, hass=None: []
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(admission.m, '_AWAY_CHECK_INTERVAL_SECONDS', 0)
    return seen


async def _stale_reservation(a):
    # Live 2026-11-30: a car that completed after an uncertain rate write
    # kept a 7.6 kW reservation while it was away, starving the other car.
    a.budget.armed_sites.clear()
    await a.budget.admit_managed(VIN, {
        'entry_id': 'one', 'site': 'site', 'identity': 'tesla_fleet:provider:car:amps',
        'entity_id': a.state.entity_id, 'setting_entity_id': a.state.entity_id,
        'target_amps': 28, 'target_w': 6132, 'reserved_w': 7584,
        'submitted_at': NOW - 3600, 'operation': 'rate', 'uncertain': True,
    }, {}, lambda: True)
    a.budget.armed_sites.add('site')
    assert VIN in a.budget.managed


@pytest.mark.asyncio
async def test_away_car_reservation_is_released_after_the_settle_time(admission, monkeypatch):
    a = admission
    now = [NOW]
    a.budget.clock = lambda: now[0]
    location = ['not_home']
    seen = _away_planner(monkeypatch, a, location)
    await _stale_reservation(a)
    # No fresh vehicle or meter reading is needed for an away car.
    a.local.last_update_success = False

    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed
    now[0] += a.b.AWAY_SETTLE_SECONDS - 1
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed
    now[0] += 1
    await a.m.refresh_managed_records(a.hass, a.budget)

    assert VIN not in a.budget.managed
    assert a.store.data['managed'] == {}
    assert seen and set(seen) == {VIN}


@pytest.mark.asyncio
@pytest.mark.parametrize('home_reading', ['home', 'unknown', 'unavailable'])
async def test_reservation_is_kept_unless_the_car_stays_away(admission, monkeypatch, home_reading):
    a = admission
    now = [NOW]
    a.budget.clock = lambda: now[0]
    location = ['not_home']
    _away_planner(monkeypatch, a, location)
    await _stale_reservation(a)
    a.local.last_update_success = False

    await a.m.refresh_managed_records(a.hass, a.budget)
    now[0] += a.b.AWAY_SETTLE_SECONDS // 2
    location[0] = home_reading
    await a.m.refresh_managed_records(a.hass, a.budget)
    location[0] = 'not_home'
    now[0] += a.b.AWAY_SETTLE_SECONDS // 2 + 1
    await a.m.refresh_managed_records(a.hass, a.budget)

    # The away timer restarted when the car was not seen away.
    assert VIN in a.budget.managed
    now[0] += a.b.AWAY_SETTLE_SECONDS
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN not in a.budget.managed


@pytest.mark.asyncio
async def test_away_release_waits_for_an_in_flight_command(admission, monkeypatch):
    a = admission
    now = [NOW]
    a.budget.clock = lambda: now[0]
    _away_planner(monkeypatch, a, ['not_home'])
    await _stale_reservation(a)
    a.local.last_update_success = False
    pending = asyncio.get_running_loop().create_future()
    a.budget.managed_tasks[VIN] = pending

    await a.m.refresh_managed_records(a.hass, a.budget)
    now[0] += a.b.AWAY_SETTLE_SECONDS * 2
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed

    pending.set_result(None)
    await a.m.refresh_managed_records(a.hass, a.budget)
    now[0] += a.b.AWAY_SETTLE_SECONDS
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN not in a.budget.managed


def test_site_import_cap_w_treats_failed_config_read_as_unknown(admission):
    """The local client keeps a DCQ snapshot with ``config: None`` when config.json fails."""
    a = admission
    a.snapshot.raw['config'] = None
    assert a.m.site_import_cap_w(a.entry, a.runtime) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('case,released', [
    ('asleep', True), ('asleep_old_receipts', True), ('awake', False),
    ('link_down', False), ('node_only', False), ('owner', False),
])
async def test_bridge_reporting_the_car_asleep_releases_reservation(admission, monkeypatch, case, released):
    """Live 2026-12-22: a sleeping car's charge readings are never refreshed,
    so W3RT1E's uncertain 7.5 kW from Monday 15:37 outlived its session and
    blocked TESSY's 04:20 start. A car the bridge reports asleep over a live
    BLE link draws nothing; two such reports release the reservation."""
    a = admission
    now = [NOW]
    bridge = _paired_ble(a, monkeypatch)
    await _stale_cloud_reservation(a, monkeypatch, now)
    if case == 'asleep_old_receipts':
        # A sleeping car keeps its last receipted stop from long ago.
        bridge.state = 'Stopped'
        bridge.at = bridge.draw_at = NOW - 600
    else:
        # No receipted stop at all: only the asleep report can release.
        bridge.receipts = set()
    asleep = SimpleNamespace(entity_id='binary_sensor.car_a_asleep',
                             state='off' if case == 'awake' else 'on')
    link = SimpleNamespace(state='off' if case == 'link_down' else 'on')
    previous_get = a.hass.states.get
    a.hass.states.get = lambda entity: asleep if entity == asleep.entity_id else previous_get(entity)
    probe = sys.modules['managed_admission_probe.tesla_ble']
    # The node-only status fallback must never stand in for the car link.
    probe.get_tesla_ble_status_state = lambda _hass, prefix: SimpleNamespace(state='on')
    probe.get_tesla_ble_connection_state = (
        lambda _hass, prefix: None if case == 'node_only' else (link if prefix == 'car_a' else None))
    if case == 'owner':
        a.runtime['ev_ownership'] = {VIN: {'owner': 'powersync'}}
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed  # one report is never enough
    now[0] += 30
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert (VIN not in a.budget.managed) is released
