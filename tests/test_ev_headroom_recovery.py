"""Recover the ticket-152 retained Start without relying on new stream data."""
import asyncio
import ast
from copy import deepcopy
from dataclasses import replace
import importlib
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import pytest
import pytest_asyncio

from test_native_rate_admission import admission, NOW, VIN


@pytest_asyncio.fixture
async def recovery_case(admission, monkeypatch):
    a = admission
    r = importlib.import_module(a.m.__package__ + '.ev_headroom_recovery')
    t = importlib.import_module(a.m.__package__ + '.native_rate_telemetry')
    now = [NOW]
    monkeypatch.setattr(r.time, 'time', lambda: now[0])
    monkeypatch.setattr(r.time, 'monotonic', lambda: now[0])
    a.budget.clock = lambda: now[0]
    a.budget.armed_sites.clear()
    registry = sys.modules['homeassistant.helpers.entity_registry'].async_get(a.hass)
    for registration in registry.entities.values():
        registration.platform = 'teslemetry'
    a.provider.runtime_data.vehicles[0].device.identifiers = {('teslemetry', VIN)}
    a.hass.config_entries.async_entries = lambda domain: [a.provider] if domain == 'teslemetry' else []
    switch = registry.entities['switch.car_charge']
    record = dict(entry_id='one', site='site', identity=a.m._identity(switch),
        entity_id=switch.entity_id, setting_entity_id=a.state.entity_id,
        target_amps=80, target_w=18400, reserved_w=18400,
        submitted_at=NOW-3600, operation='start', uncertain=True,
        identities=[a.m._identity(switch), a.m._identity(registry.entities[a.state.entity_id])])
    a.store.data = {'entries': {}, 'managed': {VIN: record}}
    a.budget = a.b.SharedRateBudget(a.store, clock=lambda: now[0])
    await a.budget.load()
    a.hass.data[a.b.RUNTIME_KEY] = a.budget
    a.charge.update(charger_actual_current=0, charger_power=0, charging_state='Disconnected',
                    charge_current_request=16)
    observation = t.native_charge_setting(a.hass, VIN, switch.entity_id)['observation']
    # Replay an old stream document and its stale, disconnected HA projection.
    a.charge['timestamp'] = NOW-123
    reads, meters, hooks = [], [], {'read': None, 'meter': None, 'settle': None}

    async def budget_for(_): return a.budget
    async def read(hass, vin, **kwargs):
        assert vin == VIN and kwargs['preferred_entity_id'] == switch.entity_id
        assert kwargs['allow_paid_refresh'] is True and kwargs['authorize']()
        assert kwargs['timeout'] == r.READ_TIMEOUT
        reads.append(kwargs)
        if hooks['read']:
            return await hooks['read'](len(reads), kwargs)
        return replace(observation, source_charge_timestamp=now[0], origin='native_cloud',
                       raw_charge_state=dict(observation.raw_charge_state, timestamp=now[0]))
    async def meter():
        meters.append(now[0])
        a.local.last_success_ts = now[0]
        if hooks['meter']: await hooks['meter']()
    async def settle(seconds):
        now[0] += seconds
        if hooks['settle']: hooks['settle']()
    monkeypatch.setattr(r, 'budget_for', budget_for)
    monkeypatch.setattr(r, 'async_read_independent_tesla_vehicle', read)
    monkeypatch.setattr(r.asyncio, 'sleep', settle)
    a.local.async_request_refresh = meter
    async def forbidden(*args, **kwargs): pytest.fail('Recovery must not submit hardware commands')
    a.hass.services = NS(async_call=forbidden)
    return NS(a=a, r=r, now=now, reads=reads, meters=meters, hooks=hooks,
              observation=observation, registry=registry)


async def recover(c, **kwargs):
    return await c.r.async_recover_ev_headroom(c.a.hass, c.a.entry, VIN,
                                             allow_provider_refresh=True, **kwargs)


def ended_session_route(c):
    """An exact native route survives its now-ended Scheduled Charging lease."""
    a = c.a
    ev = importlib.import_module(a.m.__package__ + '.tesla_ev_recovery')
    route = dict(kind='ha', entity_id='switch.car_charge', vehicle_id=VIN,
        entity_identity=ev._identity(a.hass, 'switch.car_charge'),
        session_scope=dict(owner='scheduled', owner_mode='scheduled', session_id='ended',
                           ownership_generation=1, lease_id='ended-lease'))
    route['pairing_digest'] = ev._pairing_digest(a.entry, route, identity=route['entity_identity'])
    a.runtime[ev.RECOVERY_KEY] = {'vehicles': {
        VIN: {'route': route, 'attempts': {'old-start': {
            'attempt_id': 'old-start', 'operation': 'start', 'route': deepcopy(route),
            'outcome': 'sent_unknown', 'recovery_retired': {
                'state': 'native_state_reconciled', 'historical_outcome': 'unknown'}}}, 'hazards': {}}}}
    return ev, route


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy', [False, True])
async def test_ended_native_session_can_recover_headroom_without_reauthorizing_controls(recovery_case, legacy):
    c = recovery_case
    ev, route = ended_session_route(c)
    key = ev.LEGACY_RECOVERY_KEY if legacy else ev.RECOVERY_KEY
    if legacy:
        c.a.runtime[key] = c.a.runtime.pop(ev.RECOVERY_KEY)
    assert ev.get_vehicle_route(c.a.hass, c.a.entry, VIN)['reason'] == 'route_identity_changed'
    before = deepcopy(c.a.runtime[key])
    keys = set(c.a.runtime)
    inspection = ev.ev_recovery_status(c.a.hass, c.a.entry, VIN)
    assert inspection['reason'] == 'no_retained_history'
    assert not inspection['recovery_required']
    preflight = inspection['headroom_recovery']
    assert preflight['reservation_present'] and preflight['registration_identity_matches']
    assert preflight['control_route'] == dict(kind='blocked', reason='route_identity_changed')
    assert preflight['settlement_route'] == dict(kind='ha', reason=None)
    assert preflight['native_source'] == dict(available=True, reason='available', matching_sources=1)
    assert c.reads == c.meters == []
    assert c.a.runtime[key] == before and set(c.a.runtime) == keys
    assert await recover(c) == dict(success=True, vin=VIN, reservation_cleared=True)
    assert len(c.reads) == len(c.meters) == 2
    assert VIN not in c.a.store.data['managed']
    assert c.a.runtime[key] == before and set(c.a.runtime) == keys | {'_ev_headroom_recovery_attempts'}
    assert ev.get_vehicle_route(c.a.hass, c.a.entry, VIN)['kind'] == 'blocked'


@pytest.mark.asyncio
async def test_ended_native_session_passively_settles_only_advancing_stopped_proof(recovery_case):
    c, a = recovery_case, recovery_case.a
    ev, _ = ended_session_route(c)
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed  # Unchanged old stream cannot prove recovery.
    a.charge['timestamp'] = c.now[0]
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN in a.budget.managed
    c.now[0] += 5
    a.charge['timestamp'] = a.local.last_success_ts = c.now[0]
    await a.m.refresh_managed_records(a.hass, a.budget)
    assert VIN not in a.budget.managed and VIN not in a.store.data['managed']
    assert ev.get_vehicle_route(a.hass, a.entry, VIN)['kind'] == 'blocked'
    assert c.reads == c.meters == []


@pytest.mark.asyncio
@pytest.mark.parametrize('variant,reason,count', [
    ('missing', 'native_source_missing', 0), ('ambiguous', 'native_source_ambiguous', 2),
    ('disabled', 'registration_not_enabled_native', 0),
    ('wrong_device', 'native_source_missing', 0)])
async def test_recovery_failure_exposes_source_verdict_without_reads(recovery_case, variant, reason, count):
    c, a = recovery_case, recovery_case.a
    ev, _ = ended_session_route(c)
    if variant == 'missing': a.provider.runtime_data.vehicles.clear()
    if variant == 'ambiguous': a.provider.runtime_data.vehicles *= 2
    if variant == 'disabled': c.registry.entities['switch.car_charge'].disabled_by = 'user'
    if variant == 'wrong_device': a.provider.runtime_data.vehicles[0].device.id = 'other'
    before = deepcopy(a.store.data)
    response = await recover(c)
    assert response['error'] == 'native_source_unavailable'
    assert response['preflight']['native_source'] == dict(available=False, reason=reason, matching_sources=count)
    assert a.store.data == before and c.reads == c.meters == []


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['identity', 'anchor', 'pairing', 'vehicle', 'unknown',
                                   'malformed', 'hold', 'owner', 'hazard', 'pending'])
async def test_ended_native_session_keeps_other_recovery_fences(recovery_case, monkeypatch, change):
    c, a = recovery_case, recovery_case.a
    ev, route = ended_session_route(c)
    ledger = a.runtime[ev.RECOVERY_KEY]['vehicles'][VIN]
    if change == 'identity': route['entity_identity']['unique_id'] = 'replaced'
    if change == 'anchor':
        route['session_anchor'] = {'entity_id': 'number.absent', 'entity_identity': {}}
    if change == 'pairing': route['pairing_digest'] = 'changed'
    if change == 'vehicle': route['vehicle_id'] = '5YJ3E1EA7KF000002'
    if change == 'unknown':
        ledger['attempts']['unknown'] = dict(attempt_id='unknown', route=deepcopy(route),
            entity_id=route['entity_id'], outcome='sent_unknown', operation='start')
    if change == 'malformed': a.runtime[ev.RECOVERY_KEY] = 'malformed'
    if change == 'hold': a.runtime['_tesla_ev_recovery_sidecar_hold'] = 'held'
    if change == 'owner':
        ownership = importlib.import_module(a.m.__package__ + '.automations.ev_ownership')
        monkeypatch.setattr(ownership, 'get_ev_ownership', lambda *_: ('new', {'owner': 'scheduled'}))
    if change == 'hazard':
        ledger['hazards']['ble'] = dict(kind='ble_quarantine', state='pending')
    if change == 'pending':
        a.runtime[ev._SIDECAR_STATE_KEY] = {'incidents': {
            'pending': {'activation_pending': True, 'vehicle_ids': [VIN]}}}
    assert not (await recover(c))['success']
    assert c.reads == c.meters == []
    assert VIN in a.budget.managed


@pytest.mark.asyncio
@pytest.mark.parametrize('other_site', ['site', 'another-site'])
async def test_explicit_recovery_clears_restored_start_durably_without_stream_update(recovery_case, other_site):
    c = recovery_case
    assert c.a.budget.managed[VIN]['reserved_w'] == 18400
    other = deepcopy(c.a.budget.managed[VIN])
    other.update(entry_id='other', site=other_site, identity='other:provider:device:entity')
    c.a.budget.managed['OTHER'] = deepcopy(other)
    assert await recover(c) == dict(success=True, vin=VIN, reservation_cleared=True)
    assert len(c.reads) == len(c.meters) == 2
    assert c.reads[1]['updated_after'] == NOW
    assert c.meters[1] - c.meters[0] >= 3
    assert c.a.charge['timestamp'] == NOW-123
    assert c.a.store.data['managed'] == {'OTHER': other}
    assert c.a.budget.unobserved_w('site') == 0
    restarted = c.a.b.SharedRateBudget(c.a.store)
    await restarted.load()
    assert restarted.managed == {'OTHER': other}
    assert not c.reads[0]['authorize']()  # No request retains paid-read authority.


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['owner', 'task', 'recovered_owner', 'hold', 'blocked',
    'armed', 'native_max', 'unloading', 'wrong_entry', 'wrong_site', 'identity',
    'device', 'wrong_vin', 'provider_disabled', 'no_meter', 'busy', 'no_consent'])
async def test_unsafe_scope_never_spends_a_read_or_releases(recovery_case, monkeypatch, reason):
    c, a = recovery_case, recovery_case.a
    if reason == 'owner': monkeypatch.setattr(c.r, '_managed_reconcile_allowed', lambda *_: False)
    if reason == 'task':
        task = asyncio.create_task(asyncio.Event().wait())
        a.budget.managed_tasks[VIN] = task
    if reason == 'recovered_owner': a.runtime['ev_recovered_ownership'] = {VIN: {'owner': 'scheduler'}}
    if reason == 'hold': a.runtime['_tesla_ev_recovery_sidecar_hold'] = 'held'
    if reason == 'blocked':
        ev = importlib.import_module(a.m.__package__ + '.tesla_ev_recovery')
        monkeypatch.setattr(ev, 'get_vehicle_route', lambda *_: {'kind': 'blocked'})
    if reason == 'armed': a.budget.armed_sites.add('site')
    if reason == 'native_max': monkeypatch.setattr(a.budget, 'native_max_claim', lambda *_: {'owner': 'battery'})
    if reason == 'unloading': a.runtime['powerwall_local_dispatch_stopping'] = True
    if reason == 'wrong_entry': a.budget.managed[VIN]['entry_id'] = 'other'
    if reason == 'wrong_site': a.budget.managed[VIN]['site'] = 'other'
    if reason == 'identity': c.registry.entities['switch.car_charge'].unique_id = 'replacement'
    if reason == 'device': c.registry.entities['switch.car_charge'].device_id = 'replacement'
    if reason == 'wrong_vin': a.provider.runtime_data.vehicles[0].vin = '5YJ3E1EA7KF000002'
    if reason == 'provider_disabled': a.entry.options['ev_provider'] = 'tesla_ble'
    if reason == 'no_meter': a.local.async_request_refresh = None
    if reason == 'busy': await a.budget.admission_lock('site').acquire()
    try:
        if reason == 'no_consent':
            answer = await c.r.async_recover_ev_headroom(a.hass, a.entry, VIN)
        else:
            answer = await recover(c)
        assert not answer['success']
        assert c.reads == c.meters == []
        assert VIN in a.budget.managed
    finally:
        if reason == 'task':
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if reason == 'busy': a.budget.admission_lock('site').release()


@pytest.mark.asyncio
@pytest.mark.parametrize('variant', ['missing', 'stale', 'future', 'cached_second', 'charging',
    'nonzero_current', 'nonzero_power', 'meter_skew', 'meter_failed', 'provider_error',
    'runtime_replaced', 'record_replaced', 'identity_rebound', 'new_owner', 'meter_replaced',
    'config_changed', 'blocked_during_read', 'record_mutated', 'save_failed', 'revoked_during_save'])
async def test_bad_readback_or_interrupted_recovery_retains_reservation(recovery_case, monkeypatch, variant):
    c, a = recovery_case, recovery_case.a
    async def read(number, kwargs):
        if variant == 'missing': return None
        if variant == 'provider_error': raise RuntimeError('unavailable')
        stamp = c.now[0]
        if variant == 'stale': stamp -= 20
        if variant == 'future': stamp += 20
        if variant == 'cached_second': stamp = NOW
        if variant == 'runtime_replaced': a.hass.data['power_sync']['one'] = dict(a.runtime)
        if variant == 'record_replaced': a.budget.managed[VIN] = deepcopy(a.budget.managed[VIN])
        if variant == 'identity_rebound': c.registry.entities['switch.car_charge'].unique_id = 'replacement'
        if variant == 'new_owner': a.runtime['ev_recovered_ownership'] = {VIN: {'owner': 'scheduler'}}
        if variant == 'meter_replaced': a.runtime['powerwall_local'] = {'coordinator': NS()}
        if variant == 'config_changed': a.entry.options['ev_provider'] = 'tesla_ble'
        if variant == 'blocked_during_read':
            ev = importlib.import_module(a.m.__package__ + '.tesla_ev_recovery')
            monkeypatch.setattr(ev, 'get_vehicle_route', lambda *_: {'kind': 'blocked'})
        if variant == 'record_mutated': a.budget.managed[VIN]['reserved_w'] += 100
        charge = dict(c.observation.raw_charge_state, timestamp=stamp)
        state = 'Charging' if variant == 'charging' else 'Disconnected'
        amps = 1 if variant == 'nonzero_current' else 0
        watts = 1 if variant == 'nonzero_power' else 0
        charge.update(charging_state=state, charger_actual_current=amps, charger_power=watts)
        return replace(c.observation, source_charge_timestamp=stamp, raw_charge_state=charge,
            charge_state=state, charger_actual_current=amps, charger_power=watts, origin='native_cloud')
    c.hooks['read'] = read
    async def meter():
        if variant == 'meter_skew': a.local.last_success_ts = c.now[0]-6
        if variant == 'meter_failed': raise RuntimeError('meter unavailable')
    c.hooks['meter'] = meter
    if variant == 'save_failed':
        def fail(): raise OSError('disk error')
        a.store.hook = fail
    if variant == 'revoked_during_save':
        a.store.hook = lambda: a.runtime.update(powerwall_local_dispatch_stopping=True)
    answer = await recover(c)
    assert not answer['success']
    assert VIN in a.budget.managed and VIN in a.store.data['managed']
    assert len(c.reads) <= 2
    assert not c.reads[0]['authorize']()


@pytest.mark.asyncio
async def test_failure_cooldown_prevents_repeated_paid_reads(recovery_case):
    c = recovery_case
    async def missing(*_): return None
    c.hooks['read'] = missing
    assert not (await recover(c))['success']
    assert (await recover(c))['error'] == 'recovery_cooldown'
    assert len(c.reads) == 1
    c.now[0] += c.r.COOLDOWN_SECONDS
    assert not (await recover(c))['success']
    assert len(c.reads) == 2


@pytest.mark.asyncio
async def test_cancellation_revokes_read_authority_and_preserves_record(recovery_case):
    c = recovery_case
    entered = asyncio.Event()
    async def wait(*_):
        entered.set()
        await asyncio.Event().wait()
    c.hooks['read'] = wait
    task = asyncio.create_task(recover(c))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert not c.reads[0]['authorize']()
    assert VIN in c.a.budget.managed and VIN in c.a.store.data['managed']
    assert not c.a.budget.admission_lock('site').locked()


@pytest.mark.asyncio
async def test_cancellation_during_shielded_save_restores_durable_reservation(recovery_case):
    c = recovery_case
    saving, release = asyncio.Event(), asyncio.Event()
    original_save = c.a.store.async_save
    async def save(data):
        if VIN not in data['managed']:
            saving.set()
            await release.wait()
        await original_save(data)
    c.a.store.async_save = save
    task = asyncio.create_task(recover(c))
    await saving.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert not c.reads[-1]['authorize']()
    release.set()
    await c.a.budget.drain_storage()
    assert VIN in c.a.budget.managed and VIN in c.a.store.data['managed']
    assert c.a.budget.managed[VIN]['reserved_w'] == 18400


@pytest.mark.asyncio
async def test_recovery_reopens_existing_cloud_tariff_admission_without_command(recovery_case):
    from test_powerwall_battery_dispatch import load_routing, call
    c = recovery_case
    ns, local, client, _ = load_routing(tesla_control_method='tariff')
    ns['site_identity'] = lambda _: 'site'
    ns['hass'].data['power_sync_native_rate_budget'] = c.a.budget
    with pytest.raises(RuntimeError, match='headroom'):
        await ns['_try_local_powerwall_force']('charge', call(power_w=0), 15, 0)
    assert (await recover(c))['success']
    assert await ns['_try_local_powerwall_force']('charge', call(power_w=0), 15, 0) is None
    client.dispatch_battery_power.assert_not_awaited()
    client.get_snapshot.assert_not_awaited()
    assert not local.pending


@pytest.mark.asyncio
async def test_registered_routed_action_targets_exact_entry_and_returns_result(recovery_case, monkeypatch):
    c = recovery_case
    # Extract the real HA wrapper and registration, preserving its entry router.
    tree = ast.parse((Path(__file__).parents[1] / 'custom_components/power_sync/__init__.py').read_text())
    wrapper = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == 'handle_recover_ev_headroom')
    registration = next(node for node in ast.walk(tree) if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == 'async_register'
        and len(node.value.args) > 1 and isinstance(node.value.args[1], ast.Constant)
        and node.value.args[1].value == 'recover_ev_headroom')
    routing = importlib.import_module(c.a.m.__package__ + '.licensing.entry_routing')
    handlers = {}
    c.a.hass.services.async_register = lambda domain, name, fn, **kw: handlers.update({name: fn})
    ns = dict(__package__=c.a.m.__package__, hass=c.a.hass, entry=c.a.entry,
        ServiceCall=NS, Any=object, DOMAIN='power_sync', asyncio=asyncio,
        routed_handler=routing.routed_handler, SupportsResponse=NS(OPTIONAL='optional'))
    exec(compile(ast.Module(body=[wrapper, registration], type_ignores=[]), '<recovery-service>', 'exec'), ns)
    routing.register_handlers(c.a.hass, 'one', {'recover_ev_headroom': ns['handle_recover_ev_headroom']})
    answer = await handlers['recover_ev_headroom'](NS(data=dict(entry_id='one', vin=VIN,
                                                             allow_provider_refresh=True)))
    assert answer['success'] and answer['reservation_cleared']
    with pytest.raises(ValueError, match='control_entry_not_available'):
        await handlers['recover_ev_headroom'](NS(data=dict(entry_id='missing', vin=VIN,
                                                          allow_provider_refresh=True)))


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', [0.2, 0.8, 1.2, 1.8])
async def test_recovery_accepts_healthy_two_second_meter_cadence(recovery_case, phase):
    c = recovery_case
    c.now[0] += phase
    async def periodic_meter():
        # A debounced request can return the latest ordinary successful poll.
        # Its acquisition time must remain real, not the service request time.
        c.a.local.last_success_ts = NOW + int((c.now[0] - NOW) // 2) * 2
    c.hooks['meter'] = periodic_meter
    answer = await recover(c)
    assert answer['success'], answer
    assert VIN not in c.a.store.data['managed']
    assert len(c.reads) == 2


def removed_entry_case(c, *, site='site', configured=False):
    """Ticket 156: a reinstall leaves demand bound to the removed entry."""
    a = c.a
    record = a.budget.managed[VIN]
    record.update(entry_id='removed-entry', site=site)
    a.store.data['managed'][VIN] = deepcopy(record)
    other = NS(entry_id='removed-entry')
    a.hass.config_entries.async_get_entry = lambda entry_id: (
        a.entry if entry_id == 'one' else other if configured and entry_id == 'removed-entry' else None)
    return importlib.import_module(a.m.__package__ + '.tesla_ev_recovery')


@pytest.mark.asyncio
async def test_removed_entry_reservation_is_reported_and_recovered_by_current_entry(recovery_case):
    c, a = recovery_case, recovery_case.a
    ev = removed_entry_case(c)
    status = ev.ev_headroom_recovery_status(a.hass, a.entry, VIN)
    assert status['reason'] == 'reservation_entry_removed'
    assert status['saved_entry_matches'] is False and status['saved_entry_removed'] is True
    assert status['saved_site_matches'] is True and status['reservation_present'] is None
    assert 'removed-entry' not in repr(status)
    assert c.reads == c.meters == []
    assert await recover(c) == dict(success=True, vin=VIN, reservation_cleared=True)
    assert len(c.reads) == len(c.meters) == 2
    assert VIN not in a.budget.managed and VIN not in a.store.data['managed']


@pytest.mark.asyncio
@pytest.mark.parametrize('variant', ['other_site', 'still_configured', 'no_consent', 'loaded_runtime'])
async def test_removed_entry_adoption_requires_exact_site_absent_entry_and_consent(recovery_case, variant):
    c, a = recovery_case, recovery_case.a
    ev = removed_entry_case(c, site='other' if variant == 'other_site' else 'site',
                            configured=variant == 'still_configured')
    if variant == 'loaded_runtime':
        a.hass.data['power_sync']['removed-entry'] = {}
    before = deepcopy(a.store.data['managed'][VIN])
    status = ev.ev_headroom_recovery_status(a.hass, a.entry, VIN)
    assert status['reason'] == ('reservation_entry_removed' if variant == 'no_consent'
                                else 'reservation_scope_mismatch')
    assert status['saved_site_matches'] is (variant != 'other_site')
    if variant == 'no_consent':
        answer = await c.r.async_recover_ev_headroom(a.hass, a.entry, VIN)
        assert answer['error'] == 'provider_refresh_confirmation_required'
    else:
        assert (await recover(c))['error'] == 'reservation_scope_mismatch'
    assert c.reads == c.meters == []
    assert a.budget.managed[VIN]['entry_id'] == 'removed-entry'
    assert a.store.data['managed'][VIN] == before


@pytest.mark.asyncio
async def test_removed_entry_adoption_keeps_envelope_when_vehicle_is_not_stopped(recovery_case):
    c, a = recovery_case, recovery_case.a
    removed_entry_case(c)
    async def read(number, kwargs):
        charge = dict(c.observation.raw_charge_state, timestamp=c.now[0], charging_state='Charging')
        return replace(c.observation, source_charge_timestamp=c.now[0], raw_charge_state=charge,
                       charge_state='Charging', origin='native_cloud')
    c.hooks['read'] = read
    assert (await recover(c))['error'] == 'vehicle_not_stopped'
    kept = a.store.data['managed'][VIN]
    assert kept['entry_id'] == 'one' and kept['adopted_from_entry_id'] == 'removed-entry'
    assert kept['reserved_w'] == 18400 and kept['uncertain'] is True
    assert a.budget.managed[VIN] == kept


@pytest.mark.asyncio
@pytest.mark.parametrize('variant', ['armed', 'native_max', 'task', 'readded_during_save'])
async def test_removed_entry_adoption_stays_fail_closed_when_site_or_vin_is_busy(recovery_case, monkeypatch, variant):
    c, a = recovery_case, recovery_case.a
    removed_entry_case(c)
    before = deepcopy(a.store.data['managed'][VIN])
    if variant == 'armed': a.budget.armed_sites.add('site')
    if variant == 'native_max': monkeypatch.setattr(a.budget, 'native_max_claim', lambda *_: {'owner': 'battery'})
    if variant == 'task':
        task = asyncio.create_task(asyncio.Event().wait())
        a.budget.managed_tasks[VIN] = task
    if variant == 'readded_during_save':
        get_entry = a.hass.config_entries.async_get_entry
        def readded(entry_id):
            # The saved entry returns after the pre-check but before the
            # in-lock ownership check.
            if entry_id == 'removed-entry' and a.budget.admission_lock('site').locked():
                return NS(entry_id=entry_id)
            return get_entry(entry_id)
        a.hass.config_entries.async_get_entry = readded
    try:
        answer = await recover(c)
    finally:
        if variant == 'task':
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert answer['error'] == ('site_busy' if variant in ('armed', 'native_max') else 'recovery_scope_blocked')
    assert c.reads == c.meters == []
    assert a.budget.managed[VIN]['entry_id'] == 'removed-entry'
    assert a.store.data['managed'][VIN] == before


@pytest.mark.asyncio
@pytest.mark.parametrize('variant,check,round_number', [
    ('round_two_read_refused', 'vehicle_read', 2),
    ('provider_error', 'vehicle_read_error', 1),
    ('meter_failed', 'meter_refresh_error', 1),
    ('stale', 'vehicle_report_rejected', 1),
    ('meter_update_failed', 'meter_update_failed', 1),
])
async def test_fresh_readback_failure_reports_failed_check_and_round(recovery_case, monkeypatch, variant, check, round_number):
    """Ticket 156: an awake, stopped car still returned fresh_readback_unavailable."""
    c, a = recovery_case, recovery_case.a
    async def read(number, kwargs):
        if variant == 'round_two_read_refused' and number == 2:
            kwargs['failure'].update(reason='older_than_read_start', stage='read',
                                     refresh_reason='response_not_document', sample_age_seconds=42.0)
            return None
        if variant == 'provider_error': raise RuntimeError('unavailable')
        stamp = c.now[0] - (20 if variant == 'stale' else 0)
        charge = dict(c.observation.raw_charge_state, timestamp=stamp)
        return replace(c.observation, source_charge_timestamp=stamp, raw_charge_state=charge,
                       origin='native_cloud')
    c.hooks['read'] = read
    async def meter():
        if variant == 'meter_failed': raise RuntimeError('meter unavailable')
        if variant == 'meter_update_failed': a.local.last_update_success = False
    c.hooks['meter'] = meter
    if variant == 'round_two_read_refused':
        # Keep round one from settling so a second explicit read is required.
        settle = c.r.refresh_managed_records
        async def first_round_only(*args, **kwargs):
            if len(c.reads) > 1:
                return await settle(*args, **kwargs)
        monkeypatch.setattr(c.r, 'refresh_managed_records', first_round_only)
    answer = await recover(c)
    assert answer['success'] is False and answer['error'] == 'fresh_readback_unavailable'
    assert answer['failed_check'] == check and answer['round'] == round_number
    assert VIN in a.budget.managed and VIN in a.store.data['managed']
    if variant == 'round_two_read_refused':
        assert answer['vehicle_read'] == {'reason': 'older_than_read_start', 'stage': 'read',
            'refresh_reason': 'response_not_document', 'sample_age_seconds': 42.0}
    if variant == 'stale':
        assert answer['sample_age_seconds'] == 20.0
    assert VIN not in repr({k: v for k, v in answer.items()})


@pytest.mark.asyncio
@pytest.mark.parametrize('variant, expected', [
    ('charging', {'charge_state': 'charging', 'charger_actual_current': 0.0, 'charger_power': 0.0}),
    ('power', {'charge_state': 'stopped', 'charger_actual_current': 0.0, 'charger_power': 1.0}),
    ('current', {'charge_state': 'stopped', 'charger_actual_current': 2.0, 'charger_power': 0.0}),
])
async def test_vehicle_not_stopped_reports_refusing_stop_fields(recovery_case, variant, expected):
    """Ticket 156: Recover returned vehicle_not_stopped with no detail while
    the HA charging sensor showed stopped."""
    c, a = recovery_case, recovery_case.a
    async def read(number, kwargs):
        charge = dict(c.observation.raw_charge_state, timestamp=c.now[0] - 3,
                      charging_state='Charging' if variant == 'charging' else 'Stopped',
                      charger_actual_current=2 if variant == 'current' else 0,
                      charger_power=1 if variant == 'power' else 0)
        return replace(c.observation, source_charge_timestamp=c.now[0] - 3, raw_charge_state=charge,
                       charge_state=charge['charging_state'],
                       charger_actual_current=float(charge['charger_actual_current']),
                       charger_power=float(charge['charger_power']), origin='native_cloud')
    c.hooks['read'] = read
    before = deepcopy(a.store.data['managed'][VIN])
    answer = await recover(c)
    assert answer['success'] is False and answer['error'] == 'vehicle_not_stopped'
    assert answer['round'] == 1
    report = answer['vehicle_report']
    assert {k: report[k] for k in expected} == expected
    assert report['sample_age_seconds'] is not None
    assert a.store.data['managed'][VIN] == before and VIN in a.budget.managed
    assert VIN not in repr(answer)


def unresolved_native_start(c):
    """Ticket 230: a Fleet Start stayed sent_unknown and pins headroom recovery."""
    ev, route = ended_session_route(c)
    ledger = c.a.runtime[ev.RECOVERY_KEY]['vehicles'][VIN]
    ledger['attempts']['unknown'] = dict(attempt_id='unknown', route=deepcopy(route),
        entity_id=route['entity_id'], outcome='sent_unknown', operation='start',
        submitted_epoch=NOW - 30000)
    return ev, ledger


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['reconciled', 'reconciled_and_settled', 'unconfirmed'])
async def test_native_recovery_hold_runs_live_reconciliation_before_settlement(
        recovery_case, monkeypatch, outcome):
    c, a = recovery_case, recovery_case.a
    ev, ledger = unresolved_native_start(c)
    native = importlib.import_module(a.m.__package__ + '.tesla_native_recovery')
    monkeypatch.setattr(ev, '_sidecar_ready', lambda runtime: True)
    route = ev.get_headroom_recovery_route(a.hass, a.entry, VIN)
    assert route['kind'] == 'blocked' and route['reason'] == 'native_recovery'
    calls = []

    async def reconcile(hass, entry, vin, *, authorize, **kwargs):
        # Explicit recovery uses the live, read-only reader, never cached-only.
        assert vin == VIN and authorize() is True and 'cached_only' not in kwargs
        assert c.reads == c.meters == []
        calls.append(kwargs)
        if outcome == 'unconfirmed':
            a.runtime.setdefault(ev._SIDECAR_STATE_KEY, {}).setdefault(
                native.RESULT_KEY, {})[VIN] = {
                    'success': False, 'error': 'fresh_stopped_vehicle_reports_unavailable'}
            return False
        ledger['attempts']['unknown']['recovery_retired'] = {
            'state': 'native_state_reconciled', 'historical_outcome': 'unknown'}
        if outcome == 'reconciled_and_settled':
            a.budget.managed.pop(VIN)
        return True

    monkeypatch.setattr(native, 'async_reconcile_native_history', reconcile)
    response = await recover(c)
    assert len(calls) == 1
    if outcome == 'unconfirmed':
        assert response['error'] == 'native_recovery_unconfirmed'
        assert response['native_reconciliation']['error'] == 'fresh_stopped_vehicle_reports_unavailable'
        assert response['native_reconciliation_from_this_request'] is True
        assert response['preflight']['control_route']['reason'] == 'native_recovery'
        assert VIN in a.budget.managed and c.reads == c.meters == []
        return
    assert response['success'] and response['reservation_cleared']
    assert VIN not in a.budget.managed
    if outcome == 'reconciled':
        # The existing two-sample stop proof still settles the reservation.
        assert len(c.reads) == len(c.meters) == 2
    else:
        assert response['native_recovery'] == 'reconciled' and c.reads == c.meters == []


@pytest.mark.asyncio
async def test_native_recovery_hold_without_sidecar_never_reads(recovery_case, monkeypatch):
    c, a = recovery_case, recovery_case.a
    unresolved_native_start(c)
    native = importlib.import_module(a.m.__package__ + '.tesla_native_recovery')

    async def forbidden(*args, **kwargs):
        pytest.fail('Reconciliation needs a loaded command journal')

    monkeypatch.setattr(native, 'async_reconcile_native_history', forbidden)
    response = await recover(c)
    assert response['error'] == 'native_recovery_unconfirmed'
    assert response['native_reconciliation_from_this_request'] is False
    assert 'native_recovery' not in response
    assert VIN in a.budget.managed and c.reads == c.meters == []


@pytest_asyncio.fixture
async def auto_case(recovery_case, monkeypatch):
    """Ticket 231: an unplugged Fleet car whose reservation blocked export."""
    c, a = recovery_case, recovery_case.a
    module = importlib.import_module(a.m.__package__ + '.tesla_ev_auto_recovery')
    for registration in c.registry.entities.values():
        registration.platform = 'tesla_fleet'
    a.provider.runtime_data.vehicles[0].device.identifiers = {('tesla_fleet', VIN)}
    a.hass.config_entries.async_entries = lambda domain: [a.provider] if domain == 'tesla_fleet' else []
    record = a.budget.managed[VIN]
    record.update(identity=a.m._identity(c.registry.entities['switch.car_charge']),
                  identities=[a.m._identity(c.registry.entities['switch.car_charge'])],
                  attempt_id='first')
    observation = replace(c.observation, domain='tesla_fleet')
    c.vehicle = {}

    async def read(hass, vin, **kwargs):
        assert vin == VIN and kwargs['allow_paid_refresh'] is False and kwargs['authorize']()
        c.reads.append(kwargs)
        if c.vehicle.get('asleep'):
            return None
        fields = {key: value for key, value in c.vehicle.items() if key != 'asleep'}
        charge = dict(observation.raw_charge_state, timestamp=c.now[0])
        if 'charge_state' in fields:
            charge['charging_state'] = fields['charge_state']
        return replace(observation, source_charge_timestamp=c.now[0], origin='native_cloud',
                       raw_charge_state=charge, **fields)
    monkeypatch.setattr(c.r, 'async_read_independent_tesla_vehicle', read)
    c.worker = module.NativeRecoveryWorker(a.hass, a.entry, a.runtime)
    a.runtime[module.WORKER_KEY] = c.worker
    monkeypatch.setattr(c.worker, 'current', lambda: not c.worker.closed)
    return c


@pytest.mark.asyncio
async def test_worker_clears_idle_fleet_reservation_without_manual_action(auto_case):
    c = auto_case
    await c.worker.async_tick()
    assert VIN not in c.a.budget.managed and VIN not in c.a.store.data['managed']
    assert len(c.reads) == 2
    await c.worker.async_tick()
    assert len(c.reads) == 2 and not c.worker.headroom_reads


@pytest.mark.asyncio
@pytest.mark.parametrize('vehicle', [
    {'asleep': True}, {'charge_state': 'Charging'}, {'charger_power': 1},
    {'charger_actual_current': 1},
])
async def test_worker_keeps_unproven_fleet_reservation_and_backs_off(auto_case, vehicle):
    c = auto_case
    c.vehicle.update(vehicle)
    start, times, last = c.now[0], [], 0
    while c.now[0] < start + 4 * 3600:
        await c.worker.async_tick()
        if len(c.reads) != last:
            times.append(c.now[0] - start)
            last = len(c.reads)
        c.now[0] += 60
    assert VIN in c.a.budget.managed
    assert times == [0, 300, 900, 2100, 4500, 8100, 11700]


@pytest.mark.asyncio
async def test_worker_rechecks_soon_after_a_new_command(auto_case):
    c = auto_case
    c.vehicle['asleep'] = True
    await c.worker.async_tick()
    c.now[0] += 60
    c.a.budget.managed[VIN].update(attempt_id='second', submitted_at=c.now[0])
    c.vehicle.clear()
    await c.worker.async_tick()
    assert len(c.reads) == 1 and VIN in c.a.budget.managed
    c.now[0] += 120
    await c.worker.async_tick()
    assert VIN not in c.a.budget.managed


@pytest.mark.asyncio
@pytest.mark.parametrize('blocker', [
    'owner', 'task', 'native_max', 'armed', 'busy', 'other_entry', 'other_site', 'teslemetry', 'writer',
])
async def test_worker_headroom_check_respects_existing_fences(auto_case, monkeypatch, blocker):
    c, a = auto_case, auto_case.a
    record, pending = a.budget.managed[VIN], None
    if blocker == 'owner':
        a.runtime['ev_recovered_ownership'] = {VIN: {'owner': 'smart_schedule'}}
    elif blocker == 'task':
        pending = a.budget.managed_tasks[VIN] = asyncio.get_running_loop().create_future()
    elif blocker == 'native_max':
        monkeypatch.setattr(a.budget, 'native_max_claim', lambda site: {'token': 'x'})
    elif blocker == 'armed':
        a.budget.armed_sites.add('site')
    elif blocker == 'busy':
        await a.budget.admission_lock('site').acquire()
    elif blocker == 'other_entry':
        record['entry_id'] = 'removed'
    elif blocker == 'other_site':
        record['site'] = 'other'
    elif blocker == 'teslemetry':
        c.registry.entities['switch.car_charge'].platform = 'teslemetry'
    else:
        monkeypatch.setattr(c.worker, '_writers_free', lambda vin: False)
    await c.worker.async_tick()
    assert VIN in a.budget.managed and not c.reads
    if pending is not None:
        pending.cancel()
