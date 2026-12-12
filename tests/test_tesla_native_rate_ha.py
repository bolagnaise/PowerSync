"""Real HA adapter boundary: exact entity, current CAS, fresh report and gates."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
import importlib
import math
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from test_native_rate_admission import admission

ROOT = Path(__file__).parents[1] / 'custom_components/power_sync'
NOW = 1800000000.0
VIN = '5YJ3E1EA7KF000001'


@pytest.fixture
def adapter(monkeypatch):
    package = 'native_rate_ha_probe'
    for name, path in [(package, ROOT), (package+'.optimization', ROOT/'optimization')]:
        module = ModuleType(name); module.__path__ = [str(path)]
        monkeypatch.setitem(sys.modules, name, module)
    m = importlib.import_module(package+'.tesla_native_rate')
    solar = importlib.import_module(package+'.teslemetry_solar')
    monkeypatch.setattr(m.time, 'time', lambda: NOW)
    gate = solar.SolarOwnership(None)
    gate.blocked = lambda _: False
    async def load(): pass
    gate.load = load
    async def ownership(*_): return gate
    monkeypatch.setattr(solar, 'ownership', ownership)
    stamp = lambda at: datetime.fromtimestamp(at, timezone.utc)
    state = SimpleNamespace(entity_id='number.car_charge_current', state='32',
        attributes={'min': 5, 'max': 32}, last_reported=stamp(NOW))
    registration = SimpleNamespace(platform='teslemetry', config_entry_id='provider', device_id='car', unique_id='amps')
    registry = SimpleNamespace(async_get=lambda _: registration)
    entity_registry = ModuleType('homeassistant.helpers.entity_registry')
    entity_registry.async_get = lambda _: registry
    ha = ModuleType('homeassistant'); ha.__path__ = []
    helpers = ModuleType('homeassistant.helpers'); helpers.__path__ = []
    ha.helpers = helpers
    monkeypatch.setitem(sys.modules, 'homeassistant', ha)
    monkeypatch.setitem(sys.modules, 'homeassistant.helpers', helpers)
    monkeypatch.setattr(helpers, 'entity_registry', entity_registry, raising=False)
    monkeypatch.setitem(sys.modules, entity_registry.__name__, entity_registry)
    calls = []
    update = [True]
    async def async_call(domain, service, data, **kwargs):
        calls.append((domain, service, data))
        if update[0]:
            state.state = str(data['value']); state.last_reported = stamp(NOW+0.1)
    hass = SimpleNamespace(data={}, states=SimpleNamespace(get=lambda _: state),
        services=SimpleNamespace(async_call=async_call))
    entry = SimpleNamespace(entry_id='one', data={}, options={})
    observed = SimpleNamespace(vin=VIN, entity_id=state.entity_id,
        identity=m._entity_identity(registration), current_amps=32)
    async def no_wait(_): pass
    monkeypatch.setattr(m.asyncio, 'sleep', no_wait)
    return SimpleNamespace(m=m, hass=hass, entry=entry, observed=observed, state=state,
        registration=registration, calls=calls, gate=gate, update=update, stamp=stamp)


@pytest.fixture
def live_adapter(adapter, monkeypatch):
    a = adapter
    package = a.m.__package__
    for suffix in ('automations', 'powerwall_local'):
        module = ModuleType(package+'.'+suffix); module.__path__ = [str(ROOT/suffix)]
        monkeypatch.setitem(sys.modules, module.__name__, module)
    utility = ModuleType('homeassistant.util'); dt = ModuleType('homeassistant.util.dt')
    dt.now = lambda: datetime.fromtimestamp(NOW, timezone.utc)
    utility.dt = dt
    monkeypatch.setitem(sys.modules, utility.__name__, utility)
    monkeypatch.setitem(sys.modules, dt.__name__, dt)
    a.entry.data['tesla_energy_site_id'] = 'site'
    a.hass.config = SimpleNamespace(latitude=-27.47, longitude=153.03)
    minute = dt.now().hour*60+dt.now().minute
    rule = dict(enabled=True, start_enabled=True, end_enabled=True,
        start_time=(minute-60)%1440, end_time=(minute+120)%1440,
        days_of_week=127, latitude=-27.47, longitude=153.03)
    data = {'charge_state': {'timestamp': NOW, 'charging_state': 'Charging',
            'charger_voltage': 230, 'charger_phases': 1, 'charger_actual_current': 10,
            'battery_level': 50, 'charge_limit_soc': 80},
            'drive_state': {'timestamp': NOW, 'latitude': -27.47, 'longitude': 153.03}}
    provider = SimpleNamespace(runtime_data=SimpleNamespace(vehicles=[SimpleNamespace(vin=VIN,
        coordinator=SimpleNamespace(last_update_success=True, data=data))]))
    a.hass.config_entries = SimpleNamespace(async_entries=lambda domain: [provider] if domain == 'tesla_fleet' else [])
    snapshot = SimpleNamespace(load_w=5300, solar_w=1000, battery_w=-5000, grid_w=9300,
        raw={'config': {'site_info': {'max_site_meter_power_ac': 15}}})
    reader = SimpleNamespace(cache={VIN: (a.stamp(NOW-20), {'charge_schedule_data': {'charge_schedules': [rule]}})})
    runtime = {'entry': a.entry, 'powerwall_local': {'coordinator': SimpleNamespace(data=snapshot,
        last_update_success=True, last_success_ts=NOW)}, 'optimization_coordinator': SimpleNamespace(
        _tesla_schedule_reader=reader, _get_current_action=lambda: SimpleNamespace(action='charge',power_w=2000))}
    a.hass.data['power_sync'] = {'one': runtime}
    budget_module = importlib.import_module(package+'.native_rate_budget')
    budget = budget_module.SharedRateBudget(None, clock=lambda: NOW); budget.loaded = True
    setting = SimpleNamespace(rate_vins={VIN}, rate_enabled=lambda _: True)
    ports = a.m.NativeRatePorts(a.hass, a.entry, setting, budget)
    ports.controller = SimpleNamespace(sessions={}, stopping=False)
    runtime[a.m.RUNTIME_KEY] = ports.controller
    async def entity(_): return a.state, a.observed.identity
    ports._entity = entity
    return SimpleNamespace(**vars(a), ports=ports, data=data, rule=rule, snapshot=snapshot,
                           runtime=runtime, budget=budget)


@pytest.mark.asyncio
async def test_exact_current_only_write_requires_fresh_report(adapter):
    a = adapter
    assert await a.m._write_current(a.hass, a.entry, VIN, a.observed, 10, lambda: True)
    assert a.calls == [('number','set_value',{'entity_id':'number.car_charge_current','value':10})]


@pytest.mark.asyncio
async def test_native_rate_permission_accepts_exact_live_discharge_proof(live_adapter, monkeypatch):
    a = live_adapter
    a.state.state = '10'
    observed = await a.ports.read(VIN)
    assert observed is not None and observed.current_amps == 10
    a.ports.controller.sessions[VIN] = {'baseline_amps': 32}
    a.runtime['optimization_coordinator']._enabled = True
    a.runtime['optimization_coordinator']._monitoring_mode_active = lambda: False
    a.budget.entries = {'native_max:one': {'site': 'site', 'native_max': {
        'entry_id': 'one', 'token': 'native-generation', 'expires_at': NOW + 60,
        'direction': 'discharge', 'ev_coexistence': True}}}
    proof = ('native_max_coexistence', 'site', 'one', 'discharge',
             'native-generation', 'native-identity', 'native-identity', 'site', ())
    flex = importlib.import_module(a.m.__package__ + '.native_battery_flexibility')
    monkeypatch.setattr(flex, 'native_max_coexistence_proof', lambda *args: proof)
    assert a.ports.permitted(VIN, None, False)


@pytest.mark.asyncio
async def test_native_rate_read_uses_entry_aware_vehicle_report(live_adapter, monkeypatch):
    a = live_adapter
    telemetry = importlib.import_module(a.m.__package__ + '.native_rate_telemetry')
    monkeypatch.setattr(telemetry, 'vehicle_report_for_entry',
                        lambda hass, entry, vin: a.data)
    monkeypatch.setattr(telemetry, 'vehicle_report',
                        lambda *_: (_ for _ in ()).throw(AssertionError('cloud-only report used')))
    observed = await a.ports.read(VIN)
    assert observed is not None and observed.measured_ev_amps == 10


@pytest.mark.asyncio
async def test_idle_native_rate_tick_reconciles_managed_records_without_enabled_vins(
    live_adapter, monkeypatch,
):
    a = live_adapter
    calls = []
    admission = ModuleType(a.m.__package__ + '.native_rate_admission')

    async def refresh(hass, budget, **kwargs):
        calls.append((hass, budget, kwargs))

    admission.refresh_managed_records = refresh
    monkeypatch.setitem(sys.modules, admission.__name__, admission)

    event = ModuleType('homeassistant.helpers.event')
    callbacks = []
    event.async_track_time_interval = lambda hass, callback, interval: callbacks.append(callback) or (lambda: None)
    monkeypatch.setitem(sys.modules, event.__name__, event)
    a.ports.setting.rate_vins = frozenset()
    controller = SimpleNamespace(ports=a.ports, tick=lambda: asyncio.sleep(0))
    a.runtime[a.m.RUNTIME_KEY] = controller
    a.hass.data['power_sync'][a.entry.entry_id] = a.runtime
    a.hass.async_create_task = lambda coro: asyncio.create_task(coro)

    await a.m.async_start(a.hass, a.entry)
    await asyncio.sleep(0)
    assert callbacks
    await callbacks[0](None)
    assert calls and calls[-1][1] is a.budget


@pytest.mark.asyncio
@pytest.mark.parametrize('disable_forecast', [False, True])
@pytest.mark.parametrize('remaining', [None, 'native_session', 'managed', 'same_site', 'other_site'])
async def test_disabling_last_native_rate_vehicle_releases_tariff_charge_guard(
    live_adapter, disable_forecast, remaining,
):
    from unittest.mock import AsyncMock
    from test_powerwall_battery_dispatch import load_routing, call

    a = live_adapter
    planning = importlib.import_module(a.m.__package__ + '.tesla_schedule_planning')
    setting = planning.TeslaSchedulePlanning(SimpleNamespace(async_save=AsyncMock()))
    setting.vehicles = {}
    setting.rates = {VIN: True}
    a.ports.setting = setting
    controller = a.m.NativeRateController(None, a.ports)
    controller.loaded = True
    a.ports.controller = controller
    a.runtime[a.m.RUNTIME_KEY] = controller
    a.ports.update_armed_sites()

    ns, _, client, _ = load_routing(tesla_control_method='tariff')
    ns['site_identity'] = lambda entry: 'site'
    ns['hass'].data['power_sync_native_rate_budget'] = a.budget
    with pytest.raises(RuntimeError, match='shared EV headroom'):
        await ns['_prepare_cloud_tariff_control']('charge', call(power_w=0))

    # The planning API persists either disable and schedules this same tick.
    # An idle controller has no vehicle reads that could refresh its site arm.
    await setting.save(VIN, not disable_forecast,
                       rate_management=None if disable_forecast else False)
    if remaining == 'native_session':
        a.budget.entries['one'] = {'site': 'site', 'sessions': {VIN: {
            'identity': a.observed.identity, 'baseline_amps': 10,
            'attempted_amps': 10, 'watts_per_amp': 230, 'recovering': True,
        }}}
    elif remaining == 'managed':
        a.budget.managed[VIN] = {'site': 'site', 'reserved_w': 2300, 'uncertain': True}
    elif remaining in ('same_site', 'other_site'):
        other = SimpleNamespace(site='site' if remaining == 'same_site' else 'other',
                                setting=SimpleNamespace(rate_vins={'another-car'}))
        a.hass.data['power_sync']['two'] = {a.m.RUNTIME_KEY: SimpleNamespace(ports=other)}
    await controller.tick()
    await controller.tick()
    if remaining in ('native_session', 'managed', 'same_site'):
        with pytest.raises(RuntimeError, match='shared EV headroom'):
            await ns['_prepare_cloud_tariff_control']('charge', call(power_w=0))
        ns.update(RUNTIME_KEY='power_sync_native_rate_budget',
                  make_service_call=lambda _hass, _domain, service, data: call(**data))
        assert await ns['_cloud_tariff_charge_headroom_blocked'](0) is True
        # Ticket 240: a site with no import limit (gateway and PowerSync both
        # unset) has no headroom to protect, so the retained demand no longer
        # refuses cloud tariff charging. A finite limit still refuses it.
        ns['site_import_cap_w'] = lambda _entry, _runtime, **_kw: 9000
        with pytest.raises(RuntimeError, match='shared EV headroom'):
            await ns['_prepare_cloud_tariff_control']('charge', call(power_w=0))
        ns['site_import_cap_w'] = lambda _entry, _runtime, **_kw: math.inf
        assert await ns['_cloud_tariff_charge_headroom_blocked'](0) is False
        assert await ns['_prepare_cloud_tariff_control']('charge', call(power_w=0))
    else:
        assert not a.budget.site_armed('site')
        assert await ns['_prepare_cloud_tariff_control']('charge', call(power_w=0))
    if remaining == 'other_site':
        assert a.budget.site_armed('other')
    if remaining == 'native_session':
        assert VIN in a.budget.entries['one']['sessions']
    if remaining == 'managed':
        assert a.budget.managed[VIN]['uncertain'] is True
    client.dispatch_battery_power.assert_not_awaited()
    assert a.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('state,stopped', [('Starting',False), ('Unknown',False),
    (None,False), ('Stopped',True), ('Complete',True), ('Disconnected',True)])
async def test_cleanup_distinguishes_confirmed_stop_from_unknown_vehicle_state(live_adapter, state, stopped):
    a = live_adapter
    a.ports.controller.sessions[VIN] = {'recovering': True}
    a.data['charge_state']['charging_state'] = state
    a.data['charge_state']['charger_actual_current'] = 0
    observed = await a.ports.read(VIN)
    assert observed is not None
    assert observed.confirmed_stopped is stopped
    assert observed.charging is False


@pytest.mark.asyncio
@pytest.mark.parametrize('actual', [None, 'unknown', float('nan'), True, -1])
async def test_cleanup_missing_physical_current_cannot_be_interpreted_as_zero(live_adapter, actual):
    a = live_adapter
    a.ports.controller.sessions[VIN] = {'recovering': True}
    a.data['charge_state']['charging_state'] = 'Stopped'
    a.data['charge_state']['charger_actual_current'] = actual
    assert await a.ports.read(VIN) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('actual', [0,20])
@pytest.mark.parametrize('metadata', [{'charger_phases':None}, {'charger_voltage':0}])
async def test_cleanup_unknown_power_unit_never_turns_positive_current_into_zero(live_adapter, actual, metadata):
    a = live_adapter
    a.ports.controller.sessions[VIN] = {'recovering': True}
    a.data['charge_state'].update(charging_state='Stopped', charger_actual_current=actual, **metadata)
    observed = await a.ports.read(VIN)
    if actual:
        assert observed is None
    else:
        assert observed.confirmed_stopped and observed.measured_ev_amps == 0
        assert observed.measured_ev_w == 0


@pytest.mark.asyncio
async def test_actual_cleanup_read_reconstructs_whole_site_budget(live_adapter):
    a = live_adapter
    a.state.state = '10'
    a.ports.controller.sessions[VIN] = {'recovering': True}
    a.runtime['powerwall_battery_dispatch'] = SimpleNamespace(charge_generation=None, _last_watts=-6000)
    observed = await a.ports.read(VIN)
    assert observed.non_ev_net_w == 2000  # home5300 - measuredEV2300 - PV1000
    assert observed.planned_battery_w == 6000  # measured5k and accepted6k beat LP2k
    assert observed.import_limit_w == 15000
    assert not a.m.restoration_fits(observed, 32, NOW)
    a.snapshot.load_w = 7300
    assert (await a.ports.read(VIN)).non_ev_net_w == 4000


@pytest.mark.asyncio
async def test_new_provider_schedule_disable_during_lock_wait_invalidates_cached_window(live_adapter):
    a = live_adapter
    observed = await a.ports.read(VIN)
    assert observed.window_id
    a.ports.controller.sessions[VIN] = {'baseline_amps': 32, 'window_id': observed.window_id}
    @asynccontextmanager
    async def lock(_):
        a.data['charge_schedule_data'] = {'timestamp_seconds': NOW,
            'charge_schedules': [{**a.rule, 'enabled': False}]}
        yield
    a.hass.data['power_sync_license_manager'] = SimpleNamespace(control_lock=lock)
    result = await a.ports.write(observed, 10, lambda: True)
    assert not result.submitted
    assert a.calls == []
    assert (await a.ports.read(VIN)).window_id is None


@pytest.mark.asyncio
async def test_native_waits_for_licence_before_acquiring_solar_interlock(adapter):
    a = adapter
    runtime = {}
    a.hass.data['power_sync'] = {'one':runtime}
    ports = a.m.NativeRatePorts(a.hass, a.entry, SimpleNamespace())
    ports.controller = SimpleNamespace(sessions={VIN:{'baseline_amps':32}}, stopping=False)
    runtime[a.m.RUNTIME_KEY] = ports.controller
    observed = a.m.RateObservation(VIN, a.observed.entity_id, a.observed.identity,
        32,5,32,230,True,True,NOW,NOW,'window',NOW-60,NOW+3600,NOW,
        2300,2000,3000,15000,True)
    async def read(_): return observed
    ports.read = read
    licence, waiting = asyncio.Lock(), asyncio.Event()
    @asynccontextmanager
    async def lock(_):
        waiting.set()
        async with licence: yield
    a.hass.data['power_sync_license_manager'] = SimpleNamespace(control_lock=lock)
    async with licence:
        task = asyncio.create_task(ports.write(observed,10,lambda: True))
        await asyncio.wait_for(waiting.wait(),1)
        assert not a.gate.lock.locked()
        async with a.gate.lock: pass  # Managed licence→Solar path can complete.
    assert (await asyncio.wait_for(task,1)).confirmed


@pytest.mark.asyncio
async def test_active_native_forecast_reverts_on_recovery_manual_current_or_new_schedule(live_adapter):
    a = live_adapter
    a.state.state = '5'
    a.data['charge_state']['battery_level'] = 77  # 2 kWh remains, two-hour window.
    observed = await a.ports.read(VIN)
    a.ports.controller.sessions[VIN] = {'baseline_amps':32, 'confirmed_amps':5,
        'window_id':observed.window_id, 'session':'ours'}
    a.ports.permitted = lambda *_: True
    schedules = importlib.import_module(a.m.__package__+'.optimization.tesla_schedules')
    base = schedules.TeslaScheduleForecast(VIN, (2000,0,0), 2)
    start = a.stamp(NOW)
    from datetime import timedelta
    timestamps = [start+timedelta(hours=i) for i in range(3)]
    actual = a.ports.forecast(VIN,base,timestamps,60,NOW)
    assert actual.power_w == (1150,850,0)
    a.ports.controller.sessions[VIN]['recovering'] = True
    assert a.ports.forecast(VIN,base,timestamps,60,NOW) is base
    a.ports.controller.sessions[VIN]['recovering'] = False
    a.state.state = '16'
    assert a.ports.forecast(VIN,base,timestamps,60,NOW) is base
    a.state.state = '5'
    a.data['charge_schedule_data'] = {'timestamp_seconds':NOW,
        'charge_schedules':[{**a.rule,'enabled':False}]}
    assert a.ports.forecast(VIN,base,timestamps,60,NOW) is base


@pytest.mark.asyncio
async def test_ack_without_readback_is_uncertain(adapter):
    a = adapter; a.update[0] = False
    assert not await a.m._write_current(a.hass, a.entry, VIN, a.observed, 10, lambda: True)
    assert len(a.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['stale','identity','manual','gate','range','authorization'])
async def test_provider_boundary_rejects_new_identity_manual_change_and_stale_state(adapter, change):
    a = adapter; allowed = True; amps = 10
    if change == 'stale': a.state.last_reported = a.stamp(NOW-91)
    if change == 'identity': a.registration.device_id = 'replacement'
    if change == 'manual': a.state.state = '16'
    if change == 'gate': a.gate.blocked = lambda _: True
    if change == 'range': amps = 0
    if change == 'authorization': allowed = False
    assert not await a.m._write_current(a.hass, a.entry, VIN, a.observed, amps, lambda: allowed)
    assert a.calls == []


@pytest.mark.asyncio
async def test_licence_revocation_while_waiting_for_command_lock_prevents_write(adapter):
    a = adapter; allowed = [True]
    @asynccontextmanager
    async def lock(_):
        allowed[0] = False
        yield
    a.hass.data['power_sync_license_manager'] = SimpleNamespace(control_lock=lock)
    assert not await a.m._write_current(a.hass, a.entry, VIN, a.observed, 10, lambda: allowed[0])
    assert a.calls == []


@pytest.mark.asyncio
async def test_unchanged_old_report_is_not_restore_confirmation(adapter):
    a = adapter; a.update[0] = False
    assert not await a.m._write_current(a.hass, a.entry, VIN, a.observed, 32, lambda: True, restore=True)
    assert len(a.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['stopped', 'left_home', 'window_ended', 'headroom_lost'])
async def test_rate_is_recalculated_from_fresh_observation_after_licence_wait(adapter, change):
    a = adapter
    runtime = {}
    a.hass.data['power_sync'] = {a.entry.entry_id: runtime}
    ports = a.m.NativeRatePorts(a.hass, a.entry, SimpleNamespace())
    ports.controller = SimpleNamespace(sessions={VIN: {'baseline_amps': 32}}, stopping=False)
    runtime[a.m.RUNTIME_KEY] = ports.controller
    observed = a.m.RateObservation(VIN, a.observed.entity_id, a.observed.identity,
        32, 5, 32, 230, True, True, NOW, NOW, 'native-window', NOW-60,
        NOW+3600, NOW, 2300, 2000, 3000, 15000, True)
    latest = [observed]
    async def read(_): return latest[0]
    ports.read = read
    @asynccontextmanager
    async def lock(_):
        changes = {'stopped': {'charging': False}, 'left_home': {'at_home': False},
                   'window_ended': {'window_end': NOW},
                   'headroom_lost': {'non_ev_net_w': 14000}}
        latest[0] = replace(observed, **changes[change])
        yield
    a.hass.data['power_sync_license_manager'] = SimpleNamespace(control_lock=lock)
    assert not await ports.write(observed, 10, lambda: True)
    assert a.calls == []


def test_replaced_runtime_cannot_inherit_old_controller_authority(adapter):
    a = adapter
    runtime = {}
    a.hass.data['power_sync'] = {a.entry.entry_id: runtime}
    ports = a.m.NativeRatePorts(a.hass, a.entry, SimpleNamespace())
    ports.controller = SimpleNamespace(sessions={VIN: {'session': 'old'}})
    runtime[a.m.RUNTIME_KEY] = ports.controller
    assert ports.current()
    a.hass.data['power_sync'][a.entry.entry_id] = {a.m.RUNTIME_KEY: ports.controller}
    assert not ports.current()
    assert not ports.permitted(VIN, 'old', True)
    assert not ports.permitted(VIN, 'old', False)


def test_other_entry_solar_hold_blocks_owned_rate_cleanup(adapter):
    a = adapter
    runtime = {}
    a.hass.data['power_sync'] = {'one':runtime}
    ports = a.m.NativeRatePorts(a.hass, a.entry, SimpleNamespace())
    ports.controller = SimpleNamespace(sessions={VIN:{'session':'old','pairing':ports.pairing}})
    runtime[a.m.RUNTIME_KEY] = ports.controller
    ports.superseded = lambda *_: False
    assert ports.permitted(VIN, 'old', True)
    a.hass.data['power_sync_native_solar'] = {'other':SimpleNamespace(blocked=lambda vin: vin == VIN)}
    assert not ports.permitted(VIN, 'old', True)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'no_physical_reduction', 'generation_replaced', 'reservation_changed'])
async def test_increase_lowers_battery_and_requires_two_fresh_physical_samples(adapter, failure):
    a = adapter
    a.state.state = '10'
    events = []
    budget = SimpleNamespace(revision=1, provider_tasks={}, admission_lock=lambda _: asyncio.Lock())
    runtime = {}
    a.hass.data['power_sync'] = {a.entry.entry_id: runtime}
    ports = a.m.NativeRatePorts(a.hass, a.entry, SimpleNamespace(), budget)
    ports.controller = SimpleNamespace(sessions={VIN: {'baseline_amps': 32}}, stopping=False)
    runtime[a.m.RUNTIME_KEY] = ports.controller
    battery = SimpleNamespace(charge_generation=7)
    async def refresh(generation):
        assert generation == 7
        events.append('lower_battery')
        return {'acknowledged_at': NOW-1}
    battery.refresh_current_generation = refresh
    runtime['powerwall_battery_dispatch'] = battery
    observed = a.m.RateObservation(VIN, a.observed.entity_id, a.observed.identity,
        10, 5, 32, 230, True, True, NOW, NOW-2, 'native-window', NOW-60,
        NOW+3600, NOW, 4600, 3000, 9700, 15000, True,
        borrowable_battery_w=9700, measured_ev_w=2300, measured_ev_at=NOW)
    samples = [NOW-0.8, NOW-0.6, NOW-0.4]
    async def read(_):
        events.append('physical_sample')
        if failure == 'generation_replaced': battery.charge_generation = 8
        if failure == 'reservation_changed': budget.revision = 2
        return replace(observed, meter_at=samples.pop(0) if len(samples)>1 else samples[0],
                       planned_battery_w=9700 if failure == 'no_physical_reduction' else 7400)
    ports.read = read
    original = a.hass.services.async_call
    async def write(*args, **kwargs):
        events.append('ev_current')
        return await original(*args, **kwargs)
    a.hass.services.async_call = write
    result = await ports.write(observed, 20, lambda: True)
    assert result.confirmed is (failure is None)
    assert result.submitted is (failure is None)
    if failure is None:
        assert events[:3] == ['lower_battery', 'physical_sample', 'physical_sample']
        assert events.index('ev_current') > 2
        assert len(a.calls) == 1
    else:
        assert a.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['tesla_fleet', 'teslemetry'])
@pytest.mark.parametrize('phase,case', [
    (0, 'healthy'), (10, 'healthy'), (20, 'healthy'), (29, 'healthy'),
    (20, 'stale_vehicle'), (20, 'stale_meter'), (20, 'owner'),
    (20, 'inflight'), (20, 'identity'), (20, 'power'),
    (20, 'second_vin'), (20, 'other_site'),
])
async def test_passive_settlement_catches_independent_native_reports(
    admission, monkeypatch, platform, phase, case,
):
    from copy import deepcopy
    from unittest.mock import AsyncMock
    from test_powerwall_battery_dispatch import load_routing, call
    a = admission
    now = [NOW]
    monkeypatch.setattr(a.m.time, 'time', lambda: now[0])
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = platform
    a.provider.runtime_data.vehicles[0].device.identifiers = {(platform, VIN)}
    a.hass.config_entries.async_entries = lambda domain: [a.provider] if domain == platform else []
    # Match the supplied numeric values; use valid, related provider identities.
    record = dict(entry_id='one', site='site', identity=f'{platform}:provider:car:amps',
                  entity_id=a.state.entity_id, setting_entity_id=a.state.entity_id,
                  target_amps=32, target_w=28800, reserved_w=28800, watts_per_amp=900,
                  submitted_at=NOW-172800, operation='rate', uncertain=True,
                  identities=[f'{platform}:provider:car:amps', f'{platform}:provider:car:charging'])
    a.store.data = {'entries': {}, 'managed': {VIN: record}}
    if case in ('second_vin', 'other_site'):
        second = deepcopy(record)
        second.update(site='other' if case == 'other_site' else 'site',
                      identity=f'{platform}:provider:other-car:amps', entity_id='number.other')
        a.store.data['managed']['5YJ3E1EA7KF000002'] = second
    # A new instance exercises restart: no transient settle samples survive.
    budget = a.b.SharedRateBudget(a.store, clock=lambda: now[0])
    await budget.load()
    assert budget.managed_settle == {}
    a.hass.data[a.b.RUNTIME_KEY] = budget
    a.hass.services = SimpleNamespace(async_call=AsyncMock(side_effect=AssertionError('no commands')))
    m = importlib.import_module(a.m.__package__ + '.tesla_native_rate')
    ports = m.NativeRatePorts(a.hass, a.entry, SimpleNamespace(rate_vins=frozenset()), budget)
    controller = m.NativeRateController(a.b.EntryRateJournal(budget, 'one', 'site'), ports)
    ports.controller = controller
    a.runtime[m.RUNTIME_KEY] = controller
    control_ticks = []
    original_tick = controller.tick
    async def control_tick():
        control_ticks.append(now[0])
        await original_tick()
    controller.tick = control_tick
    callbacks, tasks, cancelled = [], [], set()
    event = ModuleType('homeassistant.helpers.event')
    def track(hass, callback, interval):
        callbacks.append((interval.total_seconds(), callback))
        return lambda: cancelled.add(callback)
    event.async_track_time_interval = track
    monkeypatch.setitem(sys.modules, event.__name__, event)
    def create(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task
    a.hass.async_create_task = create
    a.state.state = '16'
    a.state.last_reported = datetime.fromtimestamp(NOW - 84822, timezone.utc)
    a.charge.update(charge_current_request=16, charger_actual_current=0, charger_power=0,
                    charging_state='Disconnected', timestamp=NOW + (0 if phase == 0 else phase-60))
    a.local.last_success_ts = NOW
    native = a.provider.runtime_data.vehicles[0].coordinator
    native.async_request_refresh = AsyncMock(side_effect=AssertionError('no provider polling'))
    a.local.async_request_refresh = AsyncMock(side_effect=AssertionError('no meter polling'))
    if case == 'owner':
        a.runtime['ev_ownership'] = {VIN: {'owner': 'powersync'}}
    if case == 'inflight':
        budget.managed_tasks[VIN] = asyncio.current_task()
    if case == 'identity':
        registry.entities[a.state.entity_id].unique_id = 'replacement'
    if case == 'power':
        a.charge['charger_power'] = 1
    if case == 'stale_vehicle':
        a.charge['timestamp'] = NOW - 1000
    if case == 'stale_meter':
        a.local.last_success_ts = NOW - 1000
    await m.async_start(a.hass, a.entry)
    await asyncio.gather(*tasks)
    ns, _, client, _ = load_routing(tesla_control_method='tariff')
    ns['site_identity'] = lambda entry: 'site'
    ns['hass'].data[a.b.RUNTIME_KEY] = budget
    with pytest.raises(RuntimeError, match='shared EV headroom'):
        await ns['_prepare_cloud_tariff_control']('charge', call(power_w=0))
    # Healthy atomic source acquisitions every minute, independently phased;
    # local meter successes every two seconds. No event or clock is forged.
    for second in range(1, 182):
        now[0] = NOW + second
        if case != 'stale_meter':
            a.local.last_success_ts = NOW + (second // 2) * 2
        if case != 'stale_vehicle' and second >= phase and (second-phase) % 60 == 0:
            a.charge['timestamp'] = now[0]
        for interval, callback in tuple(callbacks):
            if second % interval == 0:
                await callback(None)
        await asyncio.sleep(0)
    a.hass.services.async_call.assert_not_called()
    assert ports.setting.rate_vins == frozenset()
    clear = case in ('healthy', 'second_vin', 'other_site')
    assert (VIN not in budget.managed) is clear
    assert (VIN not in a.store.data['managed']) is clear
    if clear and case != 'second_vin':
        assert await ns['_prepare_cloud_tariff_control']('charge', call(power_w=0))
    else:
        with pytest.raises(RuntimeError, match='shared EV headroom'):
            await ns['_prepare_cloud_tariff_control']('charge', call(power_w=0))
    if case in ('second_vin', 'other_site'):
        assert '5YJ3E1EA7KF000002' in budget.managed
    assert control_ticks == [NOW + offset for offset in range(0, 181, 30)]
    native.async_request_refresh.assert_not_called()
    a.local.async_request_refresh.assert_not_called()
    client.dispatch_battery_power.assert_not_called()
    await m.async_stop(a.hass, a.entry)
    assert cancelled == {callback for _, callback in callbacks}
    settled = deepcopy(budget.managed)
    stop_ticks = len(control_ticks)  # stop() may run its own cleanup tick.
    for _, callback in callbacks:  # A callback queued before unload is inert.
        await callback(None)
    assert budget.managed == settled
    assert len(control_ticks) == stop_ticks


@pytest.mark.asyncio
@pytest.mark.parametrize('invalidate', ['stop', 'runtime', 'controller'])
async def test_passive_settlement_serializes_callbacks_and_rejects_old_runtime(
    live_adapter, monkeypatch, invalidate,
):
    from unittest.mock import AsyncMock

    a = live_adapter
    calls, timers, startup = [], {}, []
    entered, release = asyncio.Event(), asyncio.Event()
    blocked = False
    admission_module = ModuleType(a.m.__package__ + '.native_rate_admission')

    async def refresh(hass, budget, **kwargs):
        calls.append(kwargs)
        if blocked:
            entered.set()
            await release.wait()

    admission_module.refresh_managed_records = refresh
    monkeypatch.setitem(sys.modules, admission_module.__name__, admission_module)
    event = ModuleType('homeassistant.helpers.event')
    cancelled = []

    def track(hass, callback, interval):
        timers[interval.total_seconds()] = callback
        return lambda: cancelled.append(interval.total_seconds())

    event.async_track_time_interval = track
    monkeypatch.setitem(sys.modules, event.__name__, event)
    controller = SimpleNamespace(ports=a.ports, tick=AsyncMock(), stop=AsyncMock())
    a.runtime[a.m.RUNTIME_KEY] = controller
    a.budget.drain_storage = AsyncMock()

    def create(coro):
        task = asyncio.create_task(coro)
        startup.append(task)
        return task

    a.hass.async_create_task = create
    await a.m.async_start(a.hass, a.entry)
    await asyncio.gather(*startup)
    assert len(calls) == 1
    blocked = True
    pending = asyncio.create_task(timers[2](None))
    await entered.wait()
    await timers[2](None)
    await timers[30](None)
    assert len(calls) == 2  # Neither callback overlaps the blocked cached read.
    assert controller.tick.await_count == 2
    release.set()
    await pending
    blocked = False
    await timers[2](None)
    assert len(calls) == 3

    if invalidate == 'stop':
        await a.m.async_stop(a.hass, a.entry)
        assert sorted(cancelled) == [2, 30]
    elif invalidate == 'runtime':
        a.hass.data['power_sync'][a.entry.entry_id] = dict(a.runtime)
    else:
        a.runtime[a.m.RUNTIME_KEY] = SimpleNamespace()
    for callback in timers.values():
        await callback(None)
    assert len(calls) == 3
    assert controller.tick.await_count == 2
