"""Native Max preserves permissions and restores only its own exact settings."""
import asyncio
import ast
from copy import deepcopy
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest
from test_tesla_tariff_rate_limit import upload_harness

ROOT = Path(__file__).parents[1] / 'custom_components/power_sync'


@pytest.fixture
def setup(monkeypatch):
    package = 'native_max_adapter_probe'
    for name, path in [(package, ROOT), (package+'.powerwall_local', ROOT/'powerwall_local')]:
        p = ModuleType(name); p.__path__ = [str(path)]; monkeypatch.setitem(sys.modules,name,p)
    m = importlib.import_module(package+'.powerwall_local.native_max_adapter')
    budget_module = importlib.import_module(package+'.native_rate_budget')
    session_module = importlib.import_module(package+'.powerwall_local.native_max_charge')
    state = SimpleNamespace(config={'default_real_mode':'self_consumption', 'site_info':{
        'backup_reserve_percent':5, 'max_site_meter_power_ac':14.9,
        'min_site_meter_power_ac':-14.9,
        'customer_preferred_export_rule':'pv_only',
        'disallow_charge_from_grid_with_solar_installed':False}}, tariff={'name':'real tariff','code':'REAL'},
        identity='paired', policy=True, grid='SystemGridConnected', soc=50,
        events=[], at=1000., upload_ok=True, local_ok=True,
        before_validate=None,before_send=None, battery_w=0, load_w=1000, solar_w=0,
        kick_ok=True, kick_error=None, resume_ok=True, after_kick=None)
    original = deepcopy(state.config), deepcopy(state.tariff)
    settings = {'optimization_max_charge_w':14700, 'optimization_max_grid_import_w':15000,
                'optimization_grid_charge_soc_cap':1, 'optimization_allow_grid_charge':True}
    class Store:
        data=None
        async def async_load(self): return deepcopy(self.data)
        async def async_save(self,data): self.data=deepcopy(data)
    class Transport:
        async def read_config(self,din): return deepcopy(state.config)
        async def write_config(self,din,updates,*,before_write,validate_config,before_submit):
            await asyncio.sleep(0)
            forcing=updates.get('default_real_mode')=='autonomous' and updates.get('site_info.backup_reserve_percent')==100
            if forcing and state.before_validate: state.before_validate()
            working = deepcopy(state.config)
            if not validate_config(working): return False
            for key, value in updates.items():
                if key.startswith('site_info.'): working['site_info'][key[10:]] = value
                else: working[key] = value
            if forcing and state.before_send: state.before_send()
            await before_submit(state.at-2)
            before_write()
            state.events.append(('config',deepcopy(updates)))
            if not state.local_ok: return False
            for key,value in updates.items():
                if key.startswith('site_info.'): state.config['site_info'][key[10:]]=value
                else: state.config[key]=value
            return True
    class Client:
        _transport=Transport(); _din='gateway'; local_access_enabled=True
        async def get_snapshot(self):
            return SimpleNamespace(raw={'config':deepcopy(state.config)},soc=state.soc,grid_status=state.grid,
                battery_w=state.battery_w, load_w=state.load_w, solar_w=state.solar_w,
                grid_w=state.load_w-state.solar_w-state.battery_w,
                backup_reserve_percent=state.config['site_info']['backup_reserve_percent'],
                config_observed_monotonic=state.at)
        async def resume_battery_operation(self,*,before_write,before_submit):
            await before_submit(state.at-2)
            before_write(); state.events.append(('resume',None)); return state.resume_ok
        async def dispatch_battery_power(self,watts,seconds,*,before_write,before_submit):
            await before_submit(state.at-2)
            before_write(); state.events.append(('kick',(watts,seconds)))
            if state.after_kick: state.after_kick()
            if state.kick_error: raise state.kick_error
            return state.kick_ok
    async def read_tariff(): return deepcopy(state.tariff)
    async def upload(tariff,before_write):
        fence=await before_write(); fence(); state.events.append(('tariff',deepcopy(tariff)))
        if state.upload_ok: state.tariff=deepcopy(tariff)
        return state.upload_ok
    budget=budget_module.SharedRateBudget(Store(),clock=lambda:state.at)
    adapter=m.NativeMaxChargeAdapter(client=Client(),identity='paired',
        current_identity=lambda:state.identity,policy=lambda:state.policy,config=lambda:settings,
        read_tariff=read_tariff,upload=upload,restorable=lambda t:t.get('code')=='REAL',
        forcing_tariff={'name':'Force Charge','code':'UNIQUE_FORCE'},budget=budget,
        entry_id='battery',site='site',monotonic=lambda:state.at,settle_interval=0,clock=lambda:state.at)
    store=Store()
    session=session_module.NativeMaxChargeSession(adapter,store,
        clock=lambda:state.at,monotonic=lambda:state.at)
    return SimpleNamespace(m=m,state=state,original=original,settings=settings,budget=budget,
                           adapter=adapter,session=session,store=store)


async def orphaned_charge(s, phase='restoring'):
    """A legacy charge journal left behind after cleanup and a new pairing."""
    await s.session.start(120)
    await s.session._cancel_watch()
    s.store.data['phase'] = phase
    s.store.data['cleanup'] = {'mode_released': True, 'reserve_released': True}
    s.state.config, s.state.tariff = deepcopy(s.original)
    s.state.at += 200
    s.state.identity = s.adapter.identity = 'replacement-pairing'
    return type(s.session)(s.adapter, s.store, clock=lambda: s.state.at,
                           monotonic=lambda: s.state.at)


@pytest.mark.asyncio
@pytest.mark.parametrize('reserve,allowed', [(0, True), (5, True), (20, False), (25, False)])
async def test_optimizer_low_soc_tariff_export_retains_configured_reserve_floor(setup, reserve, allowed):
    s = setup
    s.adapter.direction = 'discharge'
    s.adapter.planning_request = True
    s.settings.update(optimization_backup_reserve=reserve / 100, powerwall_native_capacity_w=10000)
    s.state.soc = 19.94
    s.state.config['site_info']['customer_preferred_export_rule'] = 'battery_ok'
    assert await s.adapter.guard() is allowed
    if not allowed:
        assert s.adapter.guard_denial_reason == 'discharge_reserve_floor_reached'
    assert not s.state.events


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['restoring', 'settling', 'restored'])
async def test_same_site_orphaned_charge_retires_after_read_only_confirmation(setup, phase):
    s = setup
    recovered = await orphaned_charge(s, phase)
    events = deepcopy(s.state.events)
    try:
        assert await recovered.recover()
        assert s.store.data is None and not recovered.pending
        assert s.budget.native_max_claim('site') is None
        assert s.state.events == events  # No baseline replay, resume or forcing.
        assert (s.state.config, s.state.tariff) == s.original
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('unsafe', [
    'missing_claim', 'other_site', 'other_token', 'other_deadline', 'other_direction', 'preparing',
    'mode_pending', 'reserve_pending', 'tariff_pending', 'kick_pending',
    'local_pending', 'grid_pending', 'export_pending', 'not_expired',
    'forced_tariff', 'other_temporary_tariff', 'forced_mode', 'forced_reserve',
    'physical_draw', 'unbalanced', 'offline', 'stale_config',
])
async def test_orphaned_charge_keeps_owner_when_recovery_proof_is_incomplete(setup, unsafe):
    s = setup
    recovered = await orphaned_charge(s)
    claim = s.budget.entries['native_max:battery']
    if unsafe == 'missing_claim': s.budget.entries.clear()
    elif unsafe == 'other_site': claim['site'] = 'other-site'
    elif unsafe == 'other_token': claim['native_max']['token'] = 'other-owner'
    elif unsafe == 'other_deadline': claim['native_max']['expires_at'] += 1
    elif unsafe == 'other_direction': claim['native_max']['direction'] = 'discharge'
    elif unsafe == 'preparing': claim['native_max']['preparing'] = True
    elif unsafe == 'mode_pending': s.store.data['cleanup'].pop('mode_released')
    elif unsafe == 'reserve_pending': s.store.data['cleanup'].pop('reserve_released')
    elif unsafe == 'tariff_pending': s.store.data['tariff_intent'] = 'baseline'
    elif unsafe == 'kick_pending': s.store.data['kick_pending'] = True
    elif unsafe == 'local_pending': s.store.data['local_acceptance_until'] = s.state.at + 10
    elif unsafe == 'grid_pending':
        s.store.data['grid_charge_intent'] = True
        s.store.data['baseline']['grid_charge_blocked'] = True
    elif unsafe == 'export_pending': s.store.data['export_conflict'] = True
    elif unsafe == 'not_expired': s.state.at -= 200
    elif unsafe == 'forced_tariff': s.state.tariff = deepcopy(s.store.data['baseline']['forcing_tariff'])
    elif unsafe == 'other_temporary_tariff': s.state.tariff = {'code': 'ANOTHER_FORCE'}
    elif unsafe == 'forced_mode': s.state.config['default_real_mode'] = 'autonomous'
    elif unsafe == 'forced_reserve': s.state.config['site_info']['backup_reserve_percent'] = 100
    elif unsafe == 'physical_draw': s.state.battery_w = -10000
    elif unsafe == 'unbalanced':
        snapshot = s.adapter.client.get_snapshot
        async def unbalanced_snapshot():
            result = await snapshot()
            result.grid_w += 10000
            return result
        s.adapter.client.get_snapshot = unbalanced_snapshot
    elif unsafe == 'offline': s.state.grid = 'SystemIslandedActive'
    elif unsafe == 'stale_config':
        read = s.adapter.client._transport.read_config
        async def slow_config(din):
            result = await read(din)
            s.state.at += 6
            return result
        s.adapter.client._transport.read_config = slow_config
    events = deepcopy(s.state.events)
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.recover()
        assert recovered.pending and s.store.data is not None
        assert s.state.events == events
        if unsafe != 'missing_claim':
            assert s.budget.entries['native_max:battery'] == claim
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_orphaned_charge_restarts_after_site_release_and_failed_journal_clear(setup):
    s = setup
    recovered = await orphaned_charge(s)
    save = s.store.async_save
    async def fail_clear(data):
        if data is None: raise OSError('journal clear failed')
        await save(data)
    s.store.async_save = fail_clear
    events = deepcopy(s.state.events)
    try:
        with pytest.raises(OSError, match='journal clear failed'):
            await recovered.recover()
        assert s.budget.native_max_claim('site') is None
        assert s.store.data['phase'] == 'restored'
        await recovered._cancel_watch()
        s.store.async_save = save
        restarted = type(recovered)(s.adapter, s.store, clock=lambda: s.state.at,
                                    monotonic=lambda: s.state.at)
        assert await restarted.recover()
        assert s.store.data is None and s.state.events == events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['config', 'tariff', 'first_sample', 'second_sample',
                                  'receipt_save', 'completed_save', 'site_release'])
async def test_orphaned_charge_rechecks_pairing_across_recovery_awaits(setup, stage):
    s = setup
    recovered = await orphaned_charge(s)
    async def changed_after(call, *args, **kwargs):
        result = await call(*args, **kwargs)
        s.state.identity = 'another-pairing'
        return result
    if stage == 'config':
        read = s.adapter.client._transport.read_config
        s.adapter.client._transport.read_config = lambda *a: changed_after(read, *a)
    elif stage == 'tariff':
        read = s.adapter.read_tariff
        s.adapter.read_tariff = lambda: changed_after(read)
    elif stage in ('first_sample', 'second_sample'):
        read = s.adapter.client.get_snapshot
        samples = []
        async def changed_snapshot():
            result = await read()
            samples.append(result)
            if len(samples) == (1 if stage == 'first_sample' else 2):
                s.state.identity = 'another-pairing'
            return result
        s.adapter.client.get_snapshot = changed_snapshot
    elif stage in ('receipt_save', 'completed_save'):
        save = s.store.async_save
        async def changed_save(data):
            await save(data)
            if data and data.get('pairing_recovery', {}).get('confirmed') is (stage == 'completed_save'):
                s.state.identity = 'another-pairing'
        s.store.async_save = changed_save
    elif stage == 'site_release':
        save = s.budget.store.async_save
        s.budget.store.async_save = lambda *a: changed_after(save, *a)
    events = deepcopy(s.state.events)
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.recover()
        assert recovered.pending and s.store.data is not None
        assert s.state.events == events
        if stage != 'site_release': assert s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('field', ['site', 'token', 'expires_at', 'direction'])
async def test_orphaned_charge_cannot_release_a_changed_site_claim(setup, field):
    s = setup
    recovered = await orphaned_charge(s)
    release = s.adapter.release_after_pairing_change
    async def changed_claim(record, fence):
        owner = s.budget.entries['native_max:battery']
        if field == 'site': owner['site'] = 'another-site'
        elif field == 'expires_at': owner['native_max'][field] += 1
        elif field == 'direction': owner['native_max'][field] = 'discharge'
        else: owner['native_max'][field] = 'another-owner'
        return await release(record, fence)
    s.adapter.release_after_pairing_change = changed_claim
    events = deepcopy(s.state.events)
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert recovered.pending and s.budget.entries.get('native_max:battery')
        assert s.state.events == events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_orphaned_charge_rejects_a_tariff_changed_during_physical_checks(setup):
    s = setup
    recovered = await orphaned_charge(s)
    sample = s.adapter.client.get_snapshot
    async def changed_tariff():
        result = await sample()
        s.state.tariff = deepcopy(s.store.data['baseline']['forcing_tariff'])
        return result
    s.adapter.client.get_snapshot = changed_tariff
    events = deepcopy(s.state.events)
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert recovered.pending and s.budget.native_max_claim('site')
        assert s.state.events == events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['mode', 'reserve', 'physical_draw'])
async def test_orphaned_charge_revalidates_after_persisting_completion(setup, change):
    s = setup
    recovered = await orphaned_charge(s)
    save = s.store.async_save
    async def changed_save(data):
        await save(data)
        if data and data.get('pairing_recovery', {}).get('confirmed'):
            if change == 'mode': s.state.config['default_real_mode'] = 'autonomous'
            elif change == 'reserve': s.state.config['site_info']['backup_reserve_percent'] = 100
            else: s.state.battery_w = -10000
    s.store.async_save = changed_save
    events = deepcopy(s.state.events)
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert recovered.pending and s.budget.native_max_claim('site')
        assert s.state.events == events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['site_release', 'slow_site_release', 'changed_pair_after_release'])
async def test_orphaned_charge_preserves_retry_after_budget_storage_failure(setup, failure):
    s = setup
    recovered = await orphaned_charge(s)
    save = s.budget.store.async_save
    async def fail_save(data):
        if failure == 'site_release': raise OSError('budget save failed')
        await save(data)
        if failure == 'slow_site_release': s.state.at += 6
        else: s.state.identity = 'another-pairing'
    s.budget.store.async_save = fail_save
    events = deepcopy(s.state.events)
    try:
        with pytest.raises((OSError, s.m.NativeMaxChargeError)): await recovered.recover()
        assert s.store.data['phase'] == 'restored'
        assert s.store.data['pairing_recovery']['confirmed'] is True
        await recovered._cancel_watch()
        s.budget.store.async_save = save
        restarted = type(recovered)(s.adapter, s.store, clock=lambda: s.state.at,
                                    monotonic=lambda: s.state.at)
        if failure == 'changed_pair_after_release':
            try:
                with pytest.raises(s.m.NativeMaxChargeError): await restarted.recover()
                assert s.store.data is not None
            finally:
                await restarted._cancel_watch()
        else:
            assert await restarted.recover()
            assert s.store.data is None
        assert s.state.events == events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', [None, {}, {'confirmed': True},
                                    {'site': 'site', 'identity': 'replacement-pairing',
                                     'token': 'wrong-owner', 'confirmed': True}])
async def test_orphaned_charge_cannot_invent_missing_site_proof(setup, invalid):
    s = setup
    recovered = await orphaned_charge(s, 'restored')
    s.budget.entries.clear()
    if invalid is not None: s.store.data['pairing_recovery'] = invalid
    events = deepcopy(s.state.events)
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert s.store.data is not None and s.state.events == events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_orphaned_charge_failed_readback_has_bounded_retries_and_no_journal_churn(setup):
    s = setup
    recovered = await orphaned_charge(s)
    s.state.tariff = deepcopy(s.store.data['baseline']['forcing_tariff'])
    reads, saves = [], []
    read, save = s.adapter.read_tariff, s.store.async_save
    async def counted_read():
        reads.append(True)
        return await read()
    async def counted_save(data):
        saves.append(deepcopy(data))
        await save(data)
    s.adapter.read_tariff, s.store.async_save = counted_read, counted_save
    events = deepcopy(s.state.events)
    try:
        for _ in range(3):
            with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
            await recovered._cancel_watch()
        assert len(reads) == 1 and len(saves) == 1
        assert s.budget.native_max_claim('site') and recovered.pending
        s.state.tariff = deepcopy(s.original[1])
        s.state.at += 31
        assert await recovered.recover()
        assert len(reads) > 1 and s.store.data is None
        assert s.state.events == events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_native_export_uses_cloud_when_v1r_omits_original_permission(setup):
    s = setup
    s.adapter.direction = 'discharge'
    s.settings.update(optimization_max_discharge_w=14700)
    s.state.config['site_info'].pop('customer_preferred_export_rule')
    reads = []
    async def cloud_read():
        reads.append(True)
        return 'pv_only'
    s.adapter.read_export_rule = cloud_read
    assert await s.adapter.guard()
    baseline = await s.adapter.capture()
    assert baseline['export_rule'] == 'pv_only'
    assert baseline['export_rule_source'] == 'cloud'
    assert reads
    assert 'customer_preferred_export_rule' not in s.state.config['site_info']
    assert not s.state.events


def cloud_export_fallback(s, rule):
    """Independent cloud permission; it never changes the local config fake."""
    s.adapter.direction = 'discharge'
    s.settings.update(optimization_max_discharge_w=14700)
    s.state.config['site_info'].pop('customer_preferred_export_rule', None)
    s.state.cloud_export_rule = rule
    s.state.cloud_write_ok = True
    s.state.cloud_reads = 0
    async def read():
        s.state.cloud_reads += 1
        return s.state.cloud_export_rule
    async def write(target, before_write, *, restoring=False):
        fence = await before_write()
        fence()
        assert s.store.data['baseline']['export_rule'] == rule
        assert s.store.data['export_intent'] == target
        s.state.events.append(('cloud_export', target))
        if s.state.cloud_write_ok:
            s.state.cloud_export_rule = target
        return s.state.cloud_write_ok
    s.adapter.read_export_rule = read
    s.adapter.write_export_rule = write


@pytest.mark.asyncio
@pytest.mark.parametrize('original_rule', ['battery_ok', 'pv_only', 'never'])
async def test_cloud_export_baseline_survives_complete_native_start_and_restore(setup, original_rule):
    s = setup
    cloud_export_fallback(s, original_rule)
    original = deepcopy(s.state.config), deepcopy(s.state.tariff)
    try:
        assert (await s.session.start(120))['active']
        assert s.state.cloud_export_rule == 'battery_ok'
        assert s.store.data['baseline']['export_rule_source'] == 'cloud'
        assert 'customer_preferred_export_rule' not in s.state.config['site_info']
        assert await s.session.stop()
        assert s.state.cloud_export_rule == original_rule
        assert (s.state.config, s.state.tariff) == original
        assert not s.session.pending and not s.budget.native_max_claim('site')
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('cloud_rule', [None, '', 'invalid', True, {}, []])
async def test_native_export_missing_on_both_paths_never_starts(setup, cloud_rule):
    s = setup
    cloud_export_fallback(s, cloud_rule)
    assert not await s.adapter.guard()
    assert not s.state.events and not s.session.pending


def omitted_export_fallback(s, *, accepted=True, status='absent'):
    """A valid cloud reply omits the preference; the write has its own receipt."""
    permissions = importlib.import_module('native_max_adapter_probe.tesla_export_permissions')
    s.adapter.direction = 'discharge'
    s.adapter.startup_kick = True
    s.settings.update(optimization_max_discharge_w=14700,
                      optimization_max_grid_export_w=10000)
    s.state.config['site_info'].pop('customer_preferred_export_rule')
    s.adapter.read_export_rule = lambda: asyncio.sleep(
        0, result=permissions.ExportRuleReading(None, status))

    async def write(target, before_write, *, restoring=False, require_readback=True):
        assert not restoring and require_readback is False
        assert s.store.data['baseline']['export_permission_untracked'] is True
        assert 'export_rule' not in s.store.data['baseline']
        fence = await before_write()
        assert s.store.data['export_intent'] == target == 'battery_ok'
        assert s.state.config['site_info']['min_site_meter_power_ac'] == -10
        fence()
        s.state.events.append(('cloud_export', target))
        return accepted

    s.adapter.write_export_rule = write


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['absent', 'null'])
async def test_native_omitted_export_prepares_before_kick_and_restores_other_settings(setup, status):
    s = setup
    omitted_export_fallback(s, status=status)
    original = deepcopy(s.state.config), deepcopy(s.state.tariff)
    try:
        assert (await s.session.start(120))['active']
        kinds = [kind for kind, _ in s.state.events]
        assert kinds.index('cloud_export') < kinds.index('kick') < kinds.index('tariff')
        assert 'export_intent' not in s.store.data
        assert s.state.config['site_info']['min_site_meter_power_ac'] == -10
        assert await s.session.stop()
        assert (s.state.config, s.state.tariff) == original
        assert [event for event in s.state.events if event[0] == 'cloud_export'] == [
            ('cloud_export', 'battery_ok')]
        assert not s.session.pending and not s.budget.native_max_claim('site')
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_native_omitted_export_unacknowledged_write_blocks_forcing_and_retains_owner(setup):
    s = setup
    omitted_export_fallback(s, accepted=False)
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
        assert not any(kind in ('kick', 'tariff') for kind, _ in s.state.events)
        assert s.session.pending
        assert s.store.data['export_intent'] == 'battery_ok'
        assert s.budget.native_max_claim('site')
        # Restart cannot turn an omitted readback into evidence of completion.
        from copy import copy
        recovered = s.session.__class__(copy(s.adapter), s.store,
            clock=lambda: s.state.at, monotonic=lambda: s.state.at)
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.recover()
        assert recovered.record['export_intent'] == 'battery_ok'
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_native_omitted_export_cannot_issue_a_startup_command_before_preparation(setup):
    from unittest.mock import AsyncMock
    s = setup
    omitted_export_fallback(s)
    assert await s.adapter.guard()
    baseline = await s.adapter.capture()
    with pytest.raises(s.m.NativeMaxChargeError, match='export preparation'):
        await s.adapter.kick(baseline, AsyncMock(), deadline=s.state.at + 120, write_intent=AsyncMock())
    assert not s.state.events


@pytest.mark.asyncio
@pytest.mark.parametrize('malformed', ['unsupported', False, {}, []])
async def test_native_omitted_cloud_cannot_replace_malformed_local_export(setup, malformed):
    s = setup
    omitted_export_fallback(s)
    s.state.config['site_info']['customer_preferred_export_rule'] = malformed
    with pytest.raises(s.m.NativeMaxChargeError):
        await s.session.start(120)
    assert not s.state.events and not s.session.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['unavailable', 'invalid', 'conflict'])
async def test_native_export_requires_an_actual_cloud_omission_before_untracked_setup(setup, status):
    s = setup
    omitted_export_fallback(s, status=status)
    assert not await s.adapter.guard()
    assert not s.state.events and not s.session.pending


@pytest.mark.asyncio
async def test_cancelled_omitted_export_retains_terminal_receipt_and_restores_cap(setup):
    s = setup
    omitted_export_fallback(s)
    entered, release = asyncio.Event(), asyncio.Event()
    write = s.adapter.write_export_rule
    async def delayed(*args, **kwargs):
        result = await write(*args, **kwargs)
        entered.set()
        await release.wait()
        return result
    s.adapter.write_export_rule = delayed
    start = asyncio.create_task(s.session.start(120))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        start.cancel()
        await asyncio.sleep(0)
        assert not start.done()
        assert s.store.data['export_intent'] == 'battery_ok'
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await start
        assert not any(kind in ('kick', 'tariff') for kind, _ in s.state.events)
        assert not s.session.pending and s.store.data is None
        assert s.state.config['site_info']['min_site_meter_power_ac'] == -14.9
        assert not s.budget.native_max_claim('site')
    finally:
        release.set()
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_uncertain_omitted_export_resolves_only_after_exact_later_readback(setup):
    s = setup
    omitted_export_fallback(s, accepted=False)
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
        assert s.session.record['export_intent'] == 'battery_ok'
        s.adapter.read_export_rule = lambda: asyncio.sleep(0, result='battery_ok')
        assert await s.session.stop()
        assert not s.session.pending and not s.budget.native_max_claim('site')
        assert [event for event in s.state.events if event[0] == 'cloud_export'] == [
            ('cloud_export', 'battery_ok')]
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_omitted_export_cleanup_preserves_later_external_preference(setup):
    s = setup
    omitted_export_fallback(s)
    try:
        await s.session.start(120)
        s.state.config['site_info']['customer_preferred_export_rule'] = 'never'
        assert not await s.adapter.guard()
        assert await s.session.stop()
        assert s.state.config['site_info']['customer_preferred_export_rule'] == 'never'
        assert s.state.config['site_info']['min_site_meter_power_ac'] == -14.9
        assert [event for event in s.state.events if event[0] == 'cloud_export'] == [
            ('cloud_export', 'battery_ok')]
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['optimizer', 'user'])
async def test_automatic_routes_omitted_export_through_real_native_lifetime(setup, source):
    from test_powerwall_battery_dispatch import load_routing, call
    from unittest.mock import AsyncMock
    from datetime import timedelta
    s = setup
    omitted_export_fallback(s)
    s.settings['powerwall_native_capacity_w'] = 20000
    ns, local, client, _ = load_routing(tesla_control_method='auto',
        optimization_max_discharge_w=20000, optimization_max_grid_export_w=10000)
    # The route uses real selection with a fresh, balanced snapshot: site
    # export plus the home load exceeds the timed inverter ceiling.
    client.get_snapshot.return_value.load_w = 2000
    client.get_snapshot.return_value.solar_w = 0
    client.get_snapshot.return_value.battery_w = 0
    client.get_snapshot.return_value.grid_w = 2000
    now = ns['dt_util'].utcnow()
    ns['dt_util'].utcnow = lambda: now
    s.state.at = now.timestamp()
    ns.update(_native_max_context={}, _get_tesla_site_configs=lambda *_: [('site', 'token', 'provider')],
              _get_native_max_charge=AsyncMock(return_value=s.session),
              _create_discharge_tariff=lambda minutes: ({'name': 'Force export', 'code': 'FORCE'}, None),
              NativeMaxChargeError=s.m.NativeMaxChargeError)
    try:
        result = await ns['_try_local_powerwall_force']('discharge', call(source=source, power_w=0), 2, 0)
        assert result['control_path'] == 'powerwall_native_tariff'
        assert result['physical_effect_confirmed'] is False
        assert s.session.record['baseline']['export_permission_untracked'] is True
        assert s.session.record['expires_at'] == (now + timedelta(minutes=2)).timestamp()
        client.dispatch_battery_power.assert_not_awaited()
        assert not local.pending
        assert await s.session.stop()
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('payload,status,expected', [
    ({'response': {'components': {'battery': True}}}, 200, 'absent'),
    ({'response': {'components': {'battery': True, 'customer_preferred_export_rule': None}}}, 200, 'null'),
    ({'response': {'components': {'battery': True, 'customer_preferred_export_rule': 'battery_ok'}}}, 200, 'known'),
    ({'response': {'components': {'battery': True, 'customer_preferred_export_rule': 'unknown'}}}, 200, 'invalid'),
    ({'response': {'site_name': 'thin reply'}}, 200, None),
    ({'response': {}}, 200, None),
    ({'response': {'components': {'battery': True}}}, 403, None),
])
async def test_native_cloud_reader_distinguishes_real_omission_from_failed_or_thin_reply(
        setup, payload, status, expected):
    from test_tesla_local_settings import HttpReply
    s = setup
    permissions = importlib.import_module('native_max_adapter_probe.tesla_export_permissions')
    grid = importlib.import_module('native_max_adapter_probe.tesla_grid_control')
    tree = ast.parse((ROOT / '__init__.py').read_text())
    factory = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                   and n.name == '_get_native_max_charge_locked')
    read = deepcopy(next(n for n in factory.body if isinstance(n, ast.AsyncFunctionDef)
                         and n.name == 'read_export_rule'))
    read.body = [n for n in read.body if not isinstance(n, ast.ImportFrom)]
    namespace = dict(site_config=lambda: ('site', 'token', 'fleet'),
        read_export_preference=permissions.read_export_rule,
        tesla_site_info_has_structure=grid.tesla_site_info_has_structure,
        tesla_site_info_reports_components=grid.tesla_site_info_reports_components,
        hass=object(), entry=SimpleNamespace(data={}), CONF_FLEET_API_BASE_URL='fleet_base',
        get_tesla_api_base_url=lambda *args: 'https://tesla.test',
        async_get_clientsession=lambda hass: SimpleNamespace(get=lambda *args, **kwargs: HttpReply(payload, status)),
        aiohttp=__import__('aiohttp'))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[read], type_ignores=[])),
                 '<native-export-read>', 'exec'), namespace)
    result = await namespace['read_export_rule']()
    assert (result.status if result is not None else None) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('malformed', [
    {'direction': 'charge'}, {'export_rule': 'never'},
    {'export_permission_untracked': 'true'}, {'export_rule_source': 'cloud'},
])
async def test_untracked_native_journal_rejects_contradictory_baselines(setup, malformed):
    from copy import copy
    s = setup
    omitted_export_fallback(s)
    try:
        await s.session.start(120)
        await s.session._cancel_watch()
        journal = deepcopy(s.store.data)
        journal['baseline'].update(malformed)
        original_store = s.store
        fake_store = copy(original_store)
        fake_store.data = journal
        recovered = s.session.__class__(copy(s.adapter), fake_store,
            clock=lambda: s.state.at, monotonic=lambda: s.state.at)
        with pytest.raises(s.m.NativeMaxChargeError, match='journal'):
            await recovered.load()
    finally:
        await s.session.stop()
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('ack,accepted', [
    ({'response': {'result': True}}, True),
    ({'response': {'code': 204, 'message': 'Updated'}}, True),
    ({'response': ''}, True),
    ({'response': {'result': False}}, False),
    ({}, False),
])
async def test_native_omitted_export_uses_real_http_receipt_without_export_readback(
        setup, monkeypatch, ack, accepted):
    from test_tesla_local_settings import export_confirmation_context
    s = setup
    omitted_export_fallback(s)
    real_sleep = asyncio.sleep
    helper, _ns, _runtime, http = export_confirmation_context(monkeypatch, ack, {})
    monkeypatch.setattr(asyncio, 'sleep', real_sleep)
    tree = ast.parse((ROOT / '__init__.py').read_text())
    factory = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                   and n.name == '_get_native_max_charge_locked')
    write = next(n for n in factory.body if isinstance(n, ast.AsyncFunctionDef)
                 and n.name == 'write_export_rule')
    namespace = dict(site_config=lambda: ('site', 'token', 'fleet'),
        _tesla_force_apply_export_rule=helper, _native_max_identity=lambda: 'paired', identity='paired',
        NativeMaxExportNotSubmitted=s.m.NativeMaxExportNotSubmitted,
        NativeMaxExportRejected=s.m.NativeMaxExportRejected)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[write], type_ignores=[])),
                 '<native-export-write>', 'exec'), namespace)
    s.adapter.write_export_rule = namespace['write_export_rule']
    try:
        if accepted:
            assert (await s.session.start(120))['active']
            assert await s.session.stop()
        else:
            with pytest.raises(s.m.NativeMaxChargeError):
                await s.session.start(120)
            assert not any(kind in ('kick', 'tariff') for kind, _ in s.state.events)
        http.post.assert_called_once()
        http.get.assert_not_called()
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_native_watch_refresh_cannot_erase_valid_export_proof_before_final_config_write(setup, monkeypatch):
    s = setup
    omitted_export_fallback(s)
    watch_tick, read_entered, read_release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    session_module = sys.modules[type(s.session).__module__]
    real_asyncio = session_module.asyncio

    class WatchClock:
        def __getattr__(self, name):
            return getattr(real_asyncio, name)

        async def sleep(self, delay):
            if asyncio.current_task() is s.session._watch_task:
                await watch_tick.wait()
                watch_tick.clear()
            else:
                await real_asyncio.sleep(delay)

    monkeypatch.setattr(session_module, 'asyncio', WatchClock())
    read, write = s.adapter.read_export_rule, s.adapter.client._transport.write_config
    block_next_read = False

    async def cloud_read():
        nonlocal block_next_read
        if block_next_read:
            block_next_read = False
            read_entered.set()
            await read_release.wait()
        return await read()

    async def config_write(din, updates, *, before_write, validate_config, before_submit):
        async def submitted(until):
            nonlocal block_next_read
            await before_submit(until)
            if updates.get('default_real_mode') == 'autonomous':
                block_next_read = True
                watch_tick.set()
                await asyncio.wait_for(read_entered.wait(), 1)

        try:
            return await write(din, updates, before_write=before_write,
                               validate_config=validate_config, before_submit=submitted)
        finally:
            read_release.set()

    s.adapter.read_export_rule = cloud_read
    monkeypatch.setattr(s.adapter.client._transport, 'write_config', config_write)
    try:
        assert (await s.session.start(120))['active']
        assert read_entered.is_set()
        assert await s.session.stop()
    finally:
        read_release.set()
        watch_tick.set()
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('reply', ['restricted', 'invalid', 'failed'])
async def test_completed_export_refresh_invalidates_prior_untracked_permission(setup, reply):
    s = setup
    omitted_export_fallback(s)
    permissions = importlib.import_module('native_max_adapter_probe.tesla_export_permissions')
    assert await s.adapter.guard()
    s.adapter._export_untracked_ready = True
    entered, release = asyncio.Event(), asyncio.Event()

    async def read():
        entered.set()
        await release.wait()
        if reply == 'failed':
            raise OSError('cloud unavailable')
        return permissions.ExportRuleReading('never', 'known') if reply == 'restricted' else None

    s.adapter.read_export_rule = read
    task = asyncio.create_task(s.adapter._observe_export_rule(s.state.config))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert s.adapter._forcing_permitted()
        release.set()
        await asyncio.wait_for(task, 1)
        assert not s.adapter._forcing_permitted()
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_superseded_export_read_cannot_restore_permission_after_newer_failure(setup):
    s = setup
    omitted_export_fallback(s)
    assert await s.adapter.guard()
    read = s.adapter.read_export_rule
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed():
        entered.set()
        await release.wait()
        return await read()

    s.adapter.read_export_rule = delayed
    task = asyncio.create_task(s.adapter._observe_export_rule(s.state.config))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        s.adapter.read_export_rule = lambda: asyncio.sleep(0, result=None)
        await s.adapter._observe_export_rule(s.state.config)
        assert not s.adapter._can_prepare_untracked_export(s.state.config)
        release.set()
        await asyncio.wait_for(task, 1)
        assert not s.adapter._can_prepare_untracked_export(s.state.config)
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize('completion_order', ['latest_pending', 'latest_completed'])
async def test_superseded_restrictive_export_reply_respects_completed_proof_order(setup, completion_order):
    s = setup
    omitted_export_fallback(s)
    permissions = importlib.import_module('native_max_adapter_probe.tesla_export_permissions')
    assert await s.adapter.guard()
    s.adapter._export_untracked_ready = True
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    reads = 0

    async def read():
        nonlocal reads
        index = reads
        reads += 1
        entered[index].set()
        await release[index].wait()
        return permissions.ExportRuleReading('never' if index == 0 else 'battery_ok', 'known')

    s.adapter.read_export_rule = read
    old = asyncio.create_task(s.adapter._observe_export_rule(s.state.config))
    await asyncio.wait_for(entered[0].wait(), 1)
    latest = asyncio.create_task(s.adapter._observe_export_rule(s.state.config))
    try:
        await asyncio.wait_for(entered[1].wait(), 1)
        if completion_order == 'latest_completed':
            release[1].set()
            await asyncio.wait_for(latest, 1)
        release[0].set()
        await asyncio.wait_for(old, 1)
        assert s.adapter._forcing_permitted() is (completion_order == 'latest_completed')
        release[1].set()
        await asyncio.wait_for(latest, 1)
        assert s.adapter._forcing_permitted()
    finally:
        for event in release:
            event.set()
        await asyncio.gather(old, latest)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['identity', 'policy', 'expired'])
async def test_cloud_export_read_cannot_outlive_native_authority(setup, change):
    s = setup
    cloud_export_fallback(s, 'battery_ok')
    async def delayed():
        if change == 'identity': s.state.identity = 'other-site'
        if change == 'policy': s.state.policy = False
        if change == 'expired': s.state.at += 6
        return 'battery_ok'
    s.adapter.read_export_rule = delayed
    assert not await s.adapter.guard()
    assert not s.state.events


@pytest.mark.asyncio
async def test_known_local_export_does_not_require_cloud_availability(setup):
    from unittest.mock import AsyncMock
    s = setup
    s.adapter.direction = 'discharge'
    s.settings.update(optimization_max_discharge_w=14700)
    s.adapter.read_export_rule = AsyncMock(side_effect=AssertionError('unnecessary cloud read'))
    assert await s.adapter.guard()
    s.adapter.read_export_rule.assert_not_awaited()


@pytest.mark.asyncio
async def test_unconfirmed_cloud_permission_write_retains_restore_journal(setup):
    s = setup
    cloud_export_fallback(s, 'pv_only')
    s.state.cloud_write_ok = False
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
        assert s.session.pending
        assert s.store.data['export_intent'] == 'battery_ok'
        assert s.budget.native_max_claim('site')
        assert [e for e in s.state.events if e[0] == 'cloud_export'] == [('cloud_export', 'battery_ok')]
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.stop()
        assert [e for e in s.state.events if e[0] == 'cloud_export'] == [('cloud_export', 'battery_ok')]
        # A later read proves the previously uncertain request arrived.
        s.state.cloud_export_rule = 'battery_ok'
        s.state.cloud_write_ok = True
        assert await s.session.stop()
        assert s.state.cloud_export_rule == 'pv_only'
        assert not s.session.pending
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_cloud_export_original_and_uncertain_write_survive_restart(setup):
    from copy import copy
    s = setup
    cloud_export_fallback(s, 'never')
    s.state.cloud_write_ok = False
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
    finally:
        await s.session._cancel_watch()
    adapter = copy(s.adapter)
    adapter._export_observation = None
    adapter._cloud_export_owned = False
    recovered = s.session.__class__(adapter, s.store,
        clock=lambda: s.state.at, monotonic=lambda: s.state.at)
    await recovered.load()
    assert recovered.record['baseline']['export_rule'] == 'never'
    assert recovered.record['baseline']['export_rule_source'] == 'cloud'
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.stop()
        assert recovered.record['export_intent'] == 'battery_ok'
        s.state.cloud_export_rule = 'battery_ok'
        s.state.cloud_write_ok = True
        assert await recovered.stop()
        assert s.state.cloud_export_rule == 'never'
        assert 'customer_preferred_export_rule' not in s.state.config['site_info']
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_cloud_outage_does_not_prevent_native_stop_but_keeps_export_recovery(setup):
    s = setup
    cloud_export_fallback(s, 'pv_only')
    original_config = deepcopy(s.state.config)
    read = s.adapter.read_export_rule
    try:
        await s.session.start(120)
        async def unavailable(): return None
        s.adapter.read_export_rule = unavailable
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.stop()
        assert s.state.config == original_config
        assert s.state.tariff == s.original[1]
        assert s.state.cloud_export_rule == 'battery_ok'
        assert s.session.pending and s.budget.native_max_claim('site')
        s.adapter.read_export_rule = read
        assert await s.session.stop()
        assert s.state.cloud_export_rule == 'pv_only'
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_uncertain_cloud_restoration_is_not_resubmitted_or_reversed(setup):
    s = setup
    cloud_export_fallback(s, 'pv_only')
    try:
        await s.session.start(120)
        s.state.cloud_write_ok = False
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.stop()
        assert s.store.data['export_intent'] == 'pv_only'
        sent = [e for e in s.state.events if e[0] == 'cloud_export']
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.stop()
        assert [e for e in s.state.events if e[0] == 'cloud_export'] == sent
        s.state.cloud_export_rule = 'pv_only'
        assert await s.session.stop()
        assert [e for e in s.state.events if e[0] == 'cloud_export'] == sent
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_explicit_export_conflict_cannot_disappear_by_losing_one_source(setup):
    from copy import copy
    s = setup
    cloud_export_fallback(s, 'battery_ok')
    try:
        await s.session.start(120)
        s.state.config['site_info']['customer_preferred_export_rule'] = 'never'
        assert not await s.adapter.guard()
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.stop()
        assert s.store.data['export_conflict'] is True
    finally:
        await s.session._cancel_watch()
    s.state.config['site_info'].pop('customer_preferred_export_rule')
    adapter = copy(s.adapter)
    adapter._export_observation = None
    adapter._export_conflict = False
    recovered = s.session.__class__(adapter, s.store,
        clock=lambda: s.state.at, monotonic=lambda: s.state.at)
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.stop()
        assert recovered.record['export_conflict'] is True
        s.state.config['site_info']['customer_preferred_export_rule'] = 'battery_ok'
        assert await recovered.stop()
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_manual_max_uses_native_settings_and_restores_exact_original(setup):
    s=setup
    assert (await s.session.start(120))['active']
    assert s.state.config['default_real_mode']=='autonomous'
    assert s.state.config['site_info']['backup_reserve_percent']==100
    assert s.state.events[0][0]=='resume'
    assert s.state.config['site_info']['customer_preferred_export_rule']=='pv_only'
    assert s.state.config['site_info']['disallow_charge_from_grid_with_solar_installed'] is False
    assert s.settings['optimization_max_charge_w']==14700
    assert await s.session.stop()
    assert (s.state.config,s.state.tariff)==s.original
    assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_drained_price_upload_becomes_exact_native_restore_baseline(setup):
    s = setup
    reserve = importlib.import_module(s.m.__package__.split('.')[0]+'.tesla_tariff_upload').reserve_tariff_upload
    key = ('provider', 'base', 'site')
    slot = {'busy': True, 'retry_at': 0.0}
    domain = {'_tesla_tou_uploads': {key: slot}}
    latest = {'code': 'REAL', 'name': 'latest normal price tariff'}
    async def acquire():
        async with reserve(domain, key, timeout=1):
            return await s.session.start(120)
    request = asyncio.create_task(acquire())
    try:
        await asyncio.sleep(0)
        assert not s.store.data and not s.state.events
        s.state.tariff = deepcopy(latest)
        slot['busy'] = False
        assert (await request)['active']
        assert s.store.data['baseline']['tariff'] == latest
        await s.session.stop()
        assert s.state.tariff == latest
        assert not s.session.pending and not s.budget.native_max_claim('site')
    finally:
        if not request.done():
            request.cancel()
        await asyncio.gather(request, return_exceptions=True)
    assert 'reservation' not in slot


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
async def test_native_max_guard_recovers_empty_dcq_without_writing_or_claiming(setup, direction):
    from unittest.mock import AsyncMock
    from test_powerwall_v1r_teslemetry_parity import (
        _bare_client, _dcq_snapshot_reply, transport_mod,
    )
    s = setup
    gateway = _bare_client()
    gateway._transport = SimpleNamespace(post_v1r=AsyncMock(side_effect=[
        transport_mod.TEDAPIResponse(True, None), _dcq_snapshot_reply()]),
        read_config=AsyncMock(side_effect=lambda *_: deepcopy(s.state.config)))
    s.adapter.client.get_snapshot = gateway.get_snapshot
    s.adapter.direction = direction

    assert await s.adapter.guard()
    assert gateway._transport.post_v1r.await_count == 2
    assert not s.state.events
    assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_signed_solar_standby_draw_is_balanced_without_rejecting_capture_or_settlement(setup):
    s=setup;s.state.solar_w=-3;s.state.battery_w=1670;s.state.load_w=1668
    assert (await s.session.start(120))['active']
    assert s.store.data['baseline']['settle_charge_w']==0
    assert await s.session.stop()
    assert s.store.data is None and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('denial', ['permission','site_cap','zero_charge','soc','grid','policy'])
async def test_current_policy_denial_prevents_every_forcing_write(setup,denial):
    s=setup
    if denial=='permission': s.state.config['site_info']['disallow_charge_from_grid_with_solar_installed']=True
    if denial=='site_cap': s.settings['optimization_max_grid_import_w']=14000
    if denial=='zero_charge': s.settings['optimization_max_charge_w']=0
    if denial=='soc': s.state.soc=100
    if denial=='grid': s.state.grid='SystemIslandedActive'
    if denial=='policy': s.state.policy=False
    with pytest.raises(Exception,match='policy denied'):
        await s.session.start(120)
    assert not s.state.events and not s.session.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('planning', [False, True], ids=['manual_max', 'optimizer'])
@pytest.mark.parametrize('permission', [None, 'false', 0, 1, [], {}])
async def test_unknown_grid_permission_never_admits_native_charge(setup, planning, permission):
    s = setup
    s.adapter.planning_request = planning
    s.settings['powerwall_native_capacity_w'] = 14700
    field = 'disallow_charge_from_grid_with_solar_installed'
    s.state.config['site_info'][field] = permission
    assert not await s.adapter.guard()
    assert s.adapter.guard_denial_reason == 'grid_charging_permission_unknown'
    with pytest.raises(s.m.NativeMaxChargeError, match='policy denied'):
        await s.session.start(120)
    assert s.state.events == []
    assert s.store.data is None and not s.session.pending
    assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('planning', [False, True], ids=['manual_max', 'optimizer'])
async def test_native_charge_does_not_accept_explicit_unknown_permission_before_write(setup, planning):
    s = setup
    s.adapter.planning_request = planning
    s.settings['powerwall_native_capacity_w'] = 14700
    assert await s.adapter.guard()
    s.state.config['site_info']['disallow_charge_from_grid_with_solar_installed'] = None
    assert not s.adapter._forcing_permitted(s.state.config)
    assert s.adapter.guard_denial_reason == 'grid_charging_permission_unknown'
    assert not s.state.events


@pytest.mark.asyncio
@pytest.mark.parametrize('settings,expected', [
    ({'optimization_max_grid_import_w': 14000}, 'software_import_limit_requires_local_control'),
    ({'optimization_grid_charge_soc_cap': .4}, 'charge_soc_limit_reached_or_unknown'),
])
async def test_native_charge_guard_retains_the_specific_admission_failure(setup, settings, expected):
    s = setup
    s.settings.update(settings)
    assert not await s.adapter.guard()
    assert s.adapter.guard_denial_reason == expected
    assert not s.state.events and not s.budget.native_max_claim('site')
    s.settings.update(optimization_max_grid_import_w=15000, optimization_grid_charge_soc_cap=1)
    assert await s.adapter.guard()
    assert s.adapter.guard_denial_reason is None


@pytest.mark.asyncio
async def test_full_battery_charge_is_kept_only_for_an_allowed_optimizer_request(setup):
    """Ticket-276: the live check is read on every guard, so it ends with the free price."""
    s = setup
    s.settings['powerwall_native_capacity_w'] = 14700
    s.state.soc = 100
    allowed = [True]
    s.adapter.full_charge_allowed = lambda: allowed[0]
    assert not await s.adapter.guard()  # A manual Max charge still stops at 100%.
    s.adapter.planning_request = True
    assert await s.adapter.guard()
    allowed[0] = False
    assert not await s.adapter.guard()
    assert s.adapter.guard_denial_reason == 'charge_soc_limit_reached_or_unknown'


@pytest.mark.asyncio
async def test_structured_policy_denial_reaches_guard_and_safe_diagnostics(setup, caplog):
    s = setup
    policy = importlib.import_module('native_max_adapter_probe.powerwall_local.control_method')
    s.state.policy = policy.ControlPolicyResult(False, 'native_max_local_settings_suspended')
    assert not await s.adapter.guard()
    assert s.adapter.guard_denial_reason == 'native_max_local_settings_suspended'
    assert 'policy_allowed' in caplog.text
    assert not s.state.events and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['legacy_true', 'structured_true'])
async def test_legacy_and_structured_policy_allow_identical_admission(setup, kind):
    s = setup
    if kind == 'structured_true':
        policy = importlib.import_module('native_max_adapter_probe.powerwall_local.control_method')
        s.state.policy = policy.ControlPolicyResult(True)
    assert await s.adapter.guard()
    assert s.adapter.guard_denial_reason is None
    assert not s.state.events  # Admission itself never mutates a device.


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['legacy_false', 'integer', 'mapping', 'allowed_with_reason',
    'non_boolean_allowed', 'denied_without_reason', 'untrusted_reason'])
async def test_unknown_or_malformed_policy_results_cannot_authorize_control(setup, caplog, kind):
    s = setup
    policy = importlib.import_module('native_max_adapter_probe.powerwall_local.control_method')
    s.state.policy = {
        'legacy_false': False,
        'integer': 1,
        'mapping': {'allowed': True, 'reason': None},
        'allowed_with_reason': policy.ControlPolicyResult(True, 'native_max_license_denied'),
        'non_boolean_allowed': policy.ControlPolicyResult(1),
        'denied_without_reason': policy.ControlPolicyResult(False),
        'untrusted_reason': policy.ControlPolicyResult(False, 'SECRET_UNTRUSTED_TEXT'),
    }[kind]
    assert not await s.adapter.guard()
    assert s.adapter.guard_denial_reason == 'native_max_control_policy_denied'
    assert 'SECRET_' not in caplog.text
    assert not s.state.events and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_structured_policy_rechecked_after_snapshot_await(setup):
    s = setup
    policy = importlib.import_module('native_max_adapter_probe.powerwall_local.control_method')
    original = s.adapter.client.get_snapshot
    async def revoked_snapshot():
        snapshot = await original()
        s.state.policy = policy.ControlPolicyResult(False, 'native_max_monitoring_mode')
        return snapshot
    s.adapter.client.get_snapshot = revoked_snapshot
    assert not await s.adapter.guard()
    assert s.adapter.guard_denial_reason == 'native_max_monitoring_mode'
    assert not s.state.events and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_final_charge_authority_denial_keeps_its_precise_reason(setup):
    s = setup
    policy = importlib.import_module('native_max_adapter_probe.powerwall_local.control_method')
    checks = []
    def permitted():
        checks.append(True)
        return (policy.ControlPolicyResult(True) if len(checks) < 3 else
                policy.ControlPolicyResult(False, 'native_max_runtime_stale'))
    s.adapter.policy = permitted
    assert not await s.adapter.guard()
    assert len(checks) == 3
    assert s.adapter.guard_denial_reason == 'native_max_runtime_stale'
    assert not s.state.events and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('case,expected', [
    ('missing_export_limit', 'native_export_limit_missing'),
    ('invalid_export_limit', 'native_site_limits_invalid'),
    ('null_export_limit', 'native_export_limit_invalid'),
    ('invalid_export_rule', 'native_export_rule_invalid'),
    ('zero_export_limit', 'native_export_limit_blocks_discharge'),
    ('reserve_floor', 'discharge_reserve_floor_reached'),
    ('missing_soc', 'battery_soc_unavailable'),
    ('off_grid', 'grid_connection_unconfirmed'),
    ('missing_capacity', 'native_capacity_unavailable'),
    ('stale_snapshot', 'native_snapshot_stale'),
    ('foreign_claim', 'native_max_site_already_owned'),
    ('identity_changed', 'native_max_identity_changed'),
    ('policy_denied', 'native_max_control_policy_denied'),
    ('local_disabled', 'native_max_local_access_disabled'),
    ('invalid_dispatch_config', 'native_max_dispatch_config_invalid'),
])
async def test_discharge_admission_logs_reason_without_starting_control(setup, caplog, case, expected):
    s = setup
    s.adapter.direction = 'discharge'
    info = s.state.config['site_info']
    if case == 'missing_export_limit':
        del info['min_site_meter_power_ac']
    elif case == 'invalid_export_limit':
        info['min_site_meter_power_ac'] = 'SECRET_INVALID_GATEWAY_VALUE'
    elif case == 'null_export_limit':
        info['min_site_meter_power_ac'] = None
    elif case == 'invalid_export_rule':
        info['customer_preferred_export_rule'] = 'SECRET_EXPORT_RULE'
    elif case == 'zero_export_limit':
        info['min_site_meter_power_ac'] = 0
    elif case == 'reserve_floor':
        s.state.soc = 5
    elif case == 'missing_soc':
        s.state.soc = None
    elif case == 'off_grid':
        s.state.grid = 'SystemIslandedActive'
    elif case == 'missing_capacity':
        s.adapter.planning_request = True
    elif case == 'stale_snapshot':
        original = s.adapter.client.get_snapshot
        async def slow_snapshot():
            result = await original()
            s.state.at += 6
            return result
        s.adapter.client.get_snapshot = slow_snapshot
    elif case == 'foreign_claim':
        await s.budget.claim_native_max('other', 'site', 'SECRET_TOKEN', s.state.at + 120)
    elif case == 'identity_changed':
        s.state.identity = 'SECRET_IDENTITY'
    elif case == 'policy_denied':
        s.state.policy = False
    elif case == 'local_disabled':
        s.adapter.client.local_access_enabled = False
    elif case == 'invalid_dispatch_config':
        s.settings['optimization_max_discharge_w'] = 0
    before = deepcopy(s.state.config), deepcopy(s.state.tariff)
    with pytest.raises(s.m.NativeMaxChargeError, match='policy denied'):
        await s.session.start(120)
    assert s.adapter.guard_denial_reason == expected
    assert f'reason={expected}' in caplog.text
    assert 'SECRET_' not in caplog.text
    assert not s.state.events and not s.session.pending
    assert (s.state.config, s.state.tariff) == before


@pytest.mark.asyncio
async def test_export_cap_recheck_logs_values_and_clears_after_success(setup, caplog):
    s = setup
    s.adapter.direction = 'discharge'
    s.settings['optimization_max_grid_export_w'] = 10000
    assert await s.adapter.guard()  # Acquisition may tighten this native cap.
    assert not s.adapter._forcing_permitted(require_export_limit=True)
    assert s.adapter.guard_denial_reason == 'native_export_limit_exceeds_software_limit'
    assert "'native_export_limit_w': 14900.0" in caplog.text
    assert "'software_export_limit_w': 10000" in caplog.text
    assert not s.state.events
    s.state.config['site_info']['min_site_meter_power_ac'] = -10
    assert await s.adapter.guard()
    assert s.adapter.guard_denial_reason is None


@pytest.mark.asyncio
async def test_native_guard_offers_bounded_managed_reconciliation_before_policy(setup):
    s = setup
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 4600},
        {}, lambda: True,
    )
    offered = []

    async def reconcile(site):
        offered.append(site)

    # The callback is intentionally optional so the lightweight adapter
    # fixture remains compatible with older construction sites.
    s.adapter.reconcile_managed = reconcile
    assert await s.adapter.guard()
    assert offered == []
    assert s.adapter.ev_coexistence is True


@pytest.mark.asyncio
async def test_explicit_charge_start_reconciles_retained_ev_even_with_verified_coexistence(setup):
    s = setup
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 72000},
        {}, lambda: True,
    )
    offered = []

    async def reconcile(site):
        offered.append(site)
        # The real callback owns the two-sample/owner/identity fences. This
        # integration regression proves that an eligible native session offers
        # it a read opportunity before native writes, rather than skipping it.
        assert not s.state.events
        return False  # Active or unproven records must not block coexistence.

    s.adapter.reconcile_managed = reconcile
    assert await s.adapter.guard()
    assert offered == []
    try:
        assert (await s.session.start(120))['active']
        assert offered == ['site']
        assert 'VIN' in s.budget.managed
        assert await s.adapter.guard()
        assert await s.adapter.guard()
        assert offered == ['site']  # Writer/watch guards never add paid reads.
    finally:
        await s.session.stop()
    assert offered == ['site']


@pytest.mark.asyncio
@pytest.mark.parametrize('age', [6, None])
async def test_stale_or_missing_config_provenance_cannot_grant_ev_coexistence(setup, age):
    s = setup
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 4600},
        {}, lambda: True,
    )
    original = s.adapter.client.get_snapshot

    async def stale_snapshot():
        snapshot = await original()
        snapshot.config_observed_monotonic = None if age is None else s.state.at - age
        return snapshot

    s.adapter.client.get_snapshot = stale_snapshot
    assert not await s.adapter.guard()
    assert s.adapter.guard_denial_reason == 'managed_ev_ownership_present'
    assert s.adapter.ev_coexistence is False


@pytest.mark.asyncio
async def test_charge_session_keeps_verified_coexistence_through_native_writes(setup):
    s = setup
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 4600},
        {}, lambda: True,
    )
    status = await s.session.start(120)
    assert status['active']
    assert s.budget.native_max_claim('site')['ev_coexistence'] is True
    assert await s.session.stop()


@pytest.mark.asyncio
async def test_discharge_guard_keeps_managed_ev_and_skips_cleanup_reads(setup):
    s = setup
    s.adapter.direction = 'discharge'
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 3450},
        {}, lambda: True,
    )
    calls = []

    async def reconcile(site):
        calls.append(site)
        raise AssertionError('discharge must not reconcile EV records')

    s.adapter.reconcile_managed = reconcile
    assert await s.adapter.guard()
    assert calls == []
    assert 'VIN' in s.budget.managed


@pytest.mark.asyncio
async def test_discharge_session_claims_site_with_existing_managed_ev(setup):
    s = setup
    s.adapter.direction = 'discharge'
    s.settings['optimization_max_discharge_w'] = 14700
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 3450},
        {}, lambda: True,
    )
    status = await s.session.start(120)
    assert status['active']
    assert s.budget.native_max_claim('site')['direction'] == 'discharge'
    assert await s.session.stop()
    assert 'VIN' in s.budget.managed


@pytest.mark.asyncio
async def test_optimizer_discharge_admits_reported_capacity_after_reserve_cache_invalidation(setup):
    """Exercise the service config reader and real adapter in the reported gap."""
    from test_powerwall_battery_dispatch import load_routing
    import time
    s = setup
    ns, _, _, _ = load_routing(optimization_max_discharge_w=20000,
                               optimization_max_grid_export_w=30000)
    ns['_local_powerwall_runtime']['tesla_coordinator'] = SimpleNamespace(
        _site_info_cache=None, _site_info_last_fetch=0,
        _site_capacity_cache={'nameplate_power': 20000},
        _site_capacity_last_fetch=time.monotonic())
    s.adapter.direction = 'discharge'
    s.adapter.planning_request = True
    s.adapter.config = ns['_local_powerwall_dispatch_config']
    assert s.adapter.config()['powerwall_native_capacity_w'] == 20000
    assert (await s.session.start(240))['active']
    assert await s.session.stop()
    assert (s.state.config, s.state.tariff) == s.original


@pytest.mark.asyncio
async def test_foreign_tariff_is_preserved_while_owned_mode_and_reserve_restore(setup):
    s=setup
    s.adapter.restorable=lambda tariff: tariff.get('code') in {'REAL', 'FOREIGN'}
    await s.session.start(120)
    s.state.tariff={'code':'FOREIGN','name':'new external tariff'}
    assert await s.session.stop()
    assert s.state.tariff['code']=='FOREIGN'
    assert s.state.config==s.original[0]
    assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('observed', ['owned', 'other_temporary', 'normal'])
async def test_amber_recovery_uploads_live_schedule_instead_of_saved_prices(setup, observed):
    s = setup
    await s.session.start(120)
    await s.session._cancel_watch()
    fresh = {'code': 'POWER_SYNC:AMBER', 'name': 'Current Amber schedule',
             'energy_charges': {'Summer': {'rates': {'NOW': 0.42}}}}
    calls = []
    async def current_tariff():
        calls.append('fetch')
        return deepcopy(fresh), lambda: True
    s.adapter.normal_tariff_source = current_tariff
    s.adapter.normal_tariff_allowed = lambda: True
    s.adapter.restorable = lambda tariff: tariff.get('code') in {'REAL', 'POWER_SYNC:AMBER'}
    if observed == 'other_temporary':
        s.state.tariff = {'code': 'DISCHARGE_NATIVE_MAX_previous', 'name': 'Force Discharge'}
    elif observed == 'normal':
        s.state.tariff = deepcopy(s.original[1])
    s.state.events.clear()
    recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at,
                                monotonic=lambda: s.state.at)
    try:
        assert await recovered.recover()
        assert s.state.tariff == fresh
        assert calls == ['fetch']
        assert [value for kind, value in s.state.events if kind == 'tariff'] == [fresh]
        assert s.store.data is None and not recovered.pending
        assert s.budget.native_max_claim('site') is None
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('expired', [False, True])
async def test_amber_cleanup_after_optimizer_shortens_active_deadline(setup, restart, expired):
    s = setup
    recovered, fresh = await live_amber_recovery(s)
    original_claim = deepcopy(s.budget.native_max_claim('site'))
    await s.session.renew(s.state.at + 30)
    assert s.session.record['expires_at'] < original_claim['expires_at']
    assert s.budget.native_max_claim('site') == original_claim
    if expired:
        s.state.at += 200
    controller = recovered if restart else s.session
    try:
        assert await controller.stop()
        assert s.state.tariff == fresh
        assert s.store.data is None
        assert s.budget.native_max_claim('site') is None
    finally:
        await controller._cancel_watch()
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [False, True])
async def test_amber_cleanup_after_optimizer_extends_active_deadline(setup, restart):
    s = setup
    recovered, fresh = await live_amber_recovery(s, renewable_until=s.state.at + 1800)
    claim = deepcopy(s.budget.native_max_claim('site'))
    await s.session.renew(s.state.at + 900)
    assert s.session.record['expires_at'] == s.state.at + 900
    assert s.budget.native_max_claim('site') == claim
    s.state.at += 1000
    controller = recovered if restart else s.session
    try:
        assert await controller.stop()
        assert s.state.tariff == fresh and s.store.data is None
        assert s.budget.native_max_claim('site') is None
    finally:
        await controller._cancel_watch()
        await s.session._cancel_watch()


async def live_amber_recovery(s, **start):
    await s.session.start(120, **start)
    await s.session._cancel_watch()
    s.state.events.clear()
    fresh = {'code': 'POWER_SYNC:AMBER', 'name': 'Current Amber schedule'}
    async def source():
        return deepcopy(fresh), lambda: True
    s.adapter.normal_tariff_source = source
    s.adapter.normal_tariff_allowed = lambda: True
    s.adapter.restorable = lambda tariff: tariff.get('code') in {'REAL', 'POWER_SYNC:AMBER'}
    recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at,
                                monotonic=lambda: s.state.at)
    return recovered, fresh


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['missing_claim', 'other_claim', 'different_deadline',
    'different_direction', 'other_site', 'other_entry', 'source_pairing', 'source_disabled', 'source_generation',
    'source_deadline', 'saved_deadline', 'saved_pairing', 'saved_claim', 'saved_session'])
async def test_amber_live_tariff_rechecks_owner_and_policy_before_submission(setup, stage):
    s = setup
    recovered, fresh = await live_amber_recovery(s)
    enabled = [True]
    generation = [True]
    s.adapter.normal_tariff_allowed = lambda: enabled[0]
    def change():
        if stage in ('source_pairing', 'saved_pairing'):
            s.state.identity = 'different-pairing'
        elif stage == 'source_disabled': enabled[0] = False
        elif stage == 'source_generation': generation[0] = False
        elif stage == 'saved_session': recovered.record['id'] = 'other-session'
        elif stage in ('source_deadline', 'saved_deadline'):
            s.budget.entries['native_max:battery']['native_max']['expires_at'] += 1
        else: s.budget.entries['native_max:battery']['native_max']['token'] = 'different-owner'
    async def source():
        if stage.startswith('source_'): change()
        return deepcopy(fresh), lambda: generation[0]
    s.adapter.normal_tariff_source = source
    save = s.store.async_save
    async def changed_save(data):
        await save(data)
        if data and data.get('normal_tariff') and stage.startswith('saved_'): change()
    s.store.async_save = changed_save
    if stage == 'missing_claim': s.budget.entries.clear()
    elif stage == 'other_claim': change()
    elif stage == 'different_deadline':
        s.budget.entries['native_max:battery']['native_max']['expires_at'] -= 1
    elif stage == 'other_site': s.budget.entries['native_max:battery']['site'] = 'other-site'
    elif stage == 'other_entry':
        s.budget.entries['native_max:battery']['native_max']['entry_id'] = 'other-entry'
    elif stage == 'different_direction':
        s.budget.entries['native_max:battery']['native_max']['direction'] = 'discharge'
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert recovered.pending and s.store.data is not None
        assert not [event for event in s.state.events if event[0] == 'tariff']
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('source_failure', ['empty', 'temporary', 'exception'])
async def test_amber_price_failure_does_not_replay_old_snapshot(setup, source_failure):
    s = setup
    recovered, _ = await live_amber_recovery(s)
    async def unavailable():
        if source_failure == 'exception': raise OSError('Amber unavailable')
        return (None if source_failure == 'empty' else {'code': 'CHARGE_FORCE'}), lambda: True
    s.adapter.normal_tariff_source = unavailable
    try:
        with pytest.raises((s.m.NativeMaxChargeError, OSError)): await recovered.recover()
        assert recovered.pending and s.store.data is not None
        assert s.budget.native_max_claim('site')
        assert s.state.config['default_real_mode'] == s.original[0]['default_real_mode']
        assert s.state.config['site_info']['backup_reserve_percent'] == s.original[0]['site_info']['backup_reserve_percent']
        assert not [event for event in s.state.events if event[0] == 'tariff']
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('arrived', [True, False])
@pytest.mark.parametrize('live', [True, False])
async def test_amber_uncertain_replacement_survives_restart_without_overtaking(setup, arrived, live):
    s = setup
    recovered, fresh = await live_amber_recovery(s)
    calls = []
    async def uncertain(tariff, before_write):
        fence = await before_write()
        fence()
        calls.append(deepcopy(tariff))
        if arrived: s.state.tariff = deepcopy(tariff)
        raise OSError('connection lost after submission')
    original_upload = s.adapter.upload
    s.adapter.upload = uncertain
    try:
        with pytest.raises((s.m.NativeMaxChargeError, OSError)): await recovered.recover()
        assert s.store.data['normal_tariff'] == fresh
        assert s.store.data['baseline']['tariff'] == s.original[1]
        assert s.store.data['tariff_intent'] == 'baseline'
        await recovered._cancel_watch()
        restarted = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at,
                                    monotonic=lambda: s.state.at)
        s.adapter.upload = original_upload
        retry_target = {**fresh, 'name': 'New Amber prices after failed normal replacement'}
        async def current_source():
            if arrived or not live:
                raise AssertionError('Confirmed target or unavailable capability must not fetch again')
            return deepcopy(retry_target), lambda: True
        s.adapter.normal_tariff_source = current_source
        s.adapter.normal_tariff_allowed = lambda: live
        if not arrived and not live:
            with pytest.raises(s.m.NativeMaxChargeError): await restarted.recover()
            assert s.budget.native_max_claim('site')
            assert s.store.data['tariff_intent'] == 'baseline'
            s.state.tariff = deepcopy(fresh)
        assert await restarted.recover()
        assert s.store.data is None and s.budget.native_max_claim('site') is None
        assert calls == [fresh]
        assert s.state.tariff == (retry_target if not arrived and live else fresh)
    finally:
        await recovered._cancel_watch()
        if 'restarted' in locals(): await restarted._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [False, True])
async def test_amber_failed_normal_upload_retries_fresh_schedule_under_owned_force(setup, restart):
    s = setup
    recovered, old_normal = await live_amber_recovery(s)
    original_upload = s.adapter.upload
    s.state.upload_ok = False
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.recover()
        assert s.store.data['tariff_intent'] == 'baseline'
        assert s.store.data['normal_tariff'] == old_normal
        assert s.state.tariff == s.session.record['baseline']['forcing_tariff']
        await recovered._cancel_watch()
        fresh = {**old_normal, 'name': 'Amber schedule rebuilt after failed upload'}
        async def source(): return deepcopy(fresh), lambda: True
        s.adapter.normal_tariff_source = source
        s.adapter.upload = original_upload
        s.state.upload_ok = True
        s.state.events.clear()
        controller = type(s.session)(s.adapter, s.store, clock=lambda:s.state.at,
                                     monotonic=lambda:s.state.at) if restart else recovered
        assert await controller.recover()
        assert s.state.tariff == fresh
        assert [value for kind,value in s.state.events if kind == 'tariff'] == [fresh]
        assert s.store.data is None and not s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()
        if 'controller' in locals(): await controller._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('observed', ['foreign_force', 'missing', 'invalid'])
async def test_amber_pending_normal_retry_preserves_unknown_or_foreign_tariff(setup, observed):
    s = setup
    recovered, old_normal = await live_amber_recovery(s)
    s.state.upload_ok = False
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        await recovered._cancel_watch()
        s.state.tariff = {'foreign_force': {'code': 'CHARGE_FORCE_other'},
                         'foreign_normal': {'code': 'REAL'}, 'missing': None,
                         'invalid': {'code': 'POWER_SYNC:AMBER', 'broken': True}}[observed]
        s.adapter.restorable = lambda t: isinstance(t, dict) and not t.get('broken') and t.get('code') in {'REAL', 'POWER_SYNC:AMBER'}
        async def forbidden(): raise AssertionError('Foreign or unavailable readback cannot authorize fresh retry')
        s.adapter.normal_tariff_source = forbidden
        s.state.events.clear()
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert s.store.data['tariff_intent'] == 'baseline'
        assert s.store.data['normal_tariff'] == old_normal
        assert s.budget.native_max_claim('site') and not s.state.events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_owner_rate_plan_releases_uncertain_normal_restore_without_overwrite(setup):
    """Ticket 244: Tesla would not keep PowerSync's normal tariff, so the owner
    entered their own rate plan in the Tesla app. That plan already ended
    PowerSync's forcing. Cleanup must release the tariff field and battery
    control rather than wait forever, and must not overwrite the owner's plan."""
    s = setup
    recovered, _ = await live_amber_recovery(s)
    s.state.upload_ok = False
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        await recovered._cancel_watch()
        owner_plan = {'code': 'OWNER_PLAN', 'name': 'Typed in the Tesla app'}
        s.state.tariff = deepcopy(owner_plan)
        s.adapter.restorable = lambda t: isinstance(t, dict) and t.get('code') in {'REAL', 'OWNER_PLAN', 'POWER_SYNC:AMBER'}
        s.adapter.powersync_force_tariff = lambda t: isinstance(t, dict) and 'FORCE' in str(t.get('code'))
        async def forbidden(): raise AssertionError('The owner plan must not be overwritten by cleanup')
        s.adapter.normal_tariff_source = forbidden
        s.state.events.clear()
        assert await recovered.recover()
        assert not [event for event in s.state.events if event[0] == 'tariff']
        assert s.state.tariff == owner_plan
        assert s.store.data is None and not s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('code', ['POWER_SYNC:STATIC_TOU', 'DISCHARGE_10', 'CHARGE_FORCE_other'])
async def test_powersync_tariff_codes_never_count_as_an_owner_plan(setup, code):
    """Only a plan no PowerSync controller wrote releases cleanup."""
    s = setup
    s.adapter.restorable = lambda t: True
    s.adapter.powersync_force_tariff = lambda t: False
    assert not s.adapter._owner_tariff({'code': code, 'name': 'x'})
    assert s.adapter._owner_tariff({'code': 'OWNER_PLAN', 'name': 'x'})
    s.adapter.powersync_force_tariff = lambda t: True
    assert not s.adapter._owner_tariff({'code': 'OWNER_PLAN', 'name': 'x'})
    s.adapter.restorable = lambda t: False
    s.adapter.powersync_force_tariff = lambda t: False
    assert not s.adapter._owner_tariff({'code': 'OWNER_PLAN', 'name': 'x'})


@pytest.mark.asyncio
async def test_amber_uncertain_forcing_upload_still_waits_for_exact_force_readback(setup):
    s = setup
    recovered, _ = await live_amber_recovery(s)
    s.store.data['tariff_intent'] = 'forcing'
    s.state.tariff = {'code': 'POWER_SYNC:AMBER', 'name': 'Prior normal tariff'}
    async def forbidden(): raise AssertionError('Uncertain forcing cannot be overtaken')
    s.adapter.normal_tariff_source = forbidden
    s.state.events.clear()
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert s.store.data['tariff_intent'] == 'forcing'
        assert s.budget.native_max_claim('site')
        assert not [event for event in s.state.events if event[0] == 'tariff']
        assert s.state.config == s.original[0]
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['source_pairing', 'source_claim', 'source_disabled',
                                  'source_foreign', 'saved_foreign', 'saved_claim'])
async def test_amber_pending_normal_retry_rechecks_before_post(setup, stage):
    s = setup
    recovered, old_normal = await live_amber_recovery(s)
    s.state.upload_ok = False
    enabled = [True]
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        await recovered._cancel_watch()
        fresh = {**old_normal, 'name': 'Fresh retry target'}
        def change():
            if stage.endswith('pairing'): s.state.identity = 'replacement'
            elif stage.endswith('claim'): s.budget.entries['native_max:battery']['native_max']['token'] = 'other'
            elif stage.endswith('disabled'): enabled[0] = False
            else: s.state.tariff = {'code': 'CHARGE_FORCE_other'}
        async def source():
            if stage.startswith('source_'): change()
            return deepcopy(fresh), lambda: True
        s.adapter.normal_tariff_source = source
        s.adapter.normal_tariff_allowed = lambda: enabled[0]
        save = s.store.async_save
        async def changed_save(data):
            await save(data)
            if data and data.get('normal_tariff') == fresh and stage.startswith('saved_'): change()
        s.store.async_save = changed_save
        s.state.upload_ok = True
        s.state.events.clear()
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert s.store.data['tariff_intent'] == 'baseline'
        assert s.budget.native_max_claim('site') and not s.state.events
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_amber_interrupted_retry_rebuilds_when_prior_normal_target_arrives(setup):
    s = setup
    recovered, old_normal = await live_amber_recovery(s)
    s.state.upload_ok = False
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        await recovered._cancel_watch()
        persisted = {**old_normal, 'name': 'New target persisted before interrupted POST'}
        await recovered._write_intent('normal_tariff_retry', persisted)
        s.state.tariff = deepcopy(old_normal)  # Earlier normal POST arrives.
        restarted = type(s.session)(s.adapter, s.store, clock=lambda:s.state.at, monotonic=lambda:s.state.at)
        newest = {**old_normal, 'name': 'Current prices after restart'}
        async def source(): return deepcopy(newest), lambda: True
        s.adapter.normal_tariff_source = source
        s.state.upload_ok = True
        s.state.events.clear()
        assert await restarted.recover()
        assert s.state.tariff == newest
        assert [v for k,v in s.state.events if k == 'tariff'] == [newest]
        assert s.store.data is None and not s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()
        if 'restarted' in locals(): await restarted._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['unconfirmed', 'exception'])
async def test_amber_retry_keeps_fresh_intent_through_repeated_upload_failure(setup, failure):
    s = setup
    recovered, old_normal = await live_amber_recovery(s)
    s.state.upload_ok = False
    original_upload = s.adapter.upload
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        await recovered._cancel_watch()
        fresh = {**old_normal, 'name': 'Current retry target'}
        async def source(): return deepcopy(fresh), lambda: True
        s.adapter.normal_tariff_source = source
        if failure == 'exception':
            async def uncertain(tariff, before_write):
                fence = await before_write()
                fence()
                raise OSError('lost retry acknowledgement')
            s.adapter.upload = uncertain
        with pytest.raises((s.m.NativeMaxChargeError, OSError)): await recovered.recover()
        assert s.store.data['tariff_intent'] == 'baseline'
        assert s.store.data['normal_tariff'] == fresh
        assert s.budget.native_max_claim('site')
        await recovered._cancel_watch()
        newest = {**fresh, 'name': 'Current prices after provider recovers'}
        async def newest_source(): return deepcopy(newest), lambda: True
        s.adapter.normal_tariff_source = newest_source
        s.adapter.upload = original_upload
        s.state.upload_ok = True
        restarted = type(s.session)(s.adapter, s.store, clock=lambda:s.state.at, monotonic=lambda:s.state.at)
        assert await restarted.recover()
        assert s.state.tariff == newest
        assert s.store.data is None and not s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()
        if 'restarted' in locals(): await restarted._cancel_watch()


@pytest.mark.asyncio
async def test_amber_replacement_keeps_owner_until_physical_settling(setup):
    s = setup
    recovered, fresh = await live_amber_recovery(s)
    s.state.battery_w = -10000
    try:
        with pytest.raises(s.m.NativeMaxChargeError, match='physical settling'):
            await recovered.recover()
        assert s.state.tariff == fresh and s.store.data['phase'] == 'settling'
        assert s.budget.native_max_claim('site')
        s.state.battery_w = 0
        assert await recovered.recover()
        assert [value for kind, value in s.state.events if kind == 'tariff'] == [fresh]
        assert s.store.data is None
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_amber_capability_can_become_available_during_pending_recovery(setup):
    s = setup
    recovered, fresh = await live_amber_recovery(s)
    enabled = [False]
    s.adapter.normal_tariff_allowed = lambda: enabled[0]
    s.state.tariff = {'code': 'DISCHARGE_NATIVE_MAX_previous', 'name': 'Force Discharge'}
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert not [event for event in s.state.events if event[0] == 'tariff']
        enabled[0] = True
        assert await recovered.recover()
        assert s.state.tariff == fresh and s.store.data is None
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['CHARGE', 'DISCHARGE'])
async def test_another_temporary_native_tariff_cannot_release_cleanup(setup, direction):
    s=setup
    s.adapter.forcing_tariff={'name':'Force Charge', 'code':'CHARGE_NATIVE_MAX_current',
        'energy_charges':{'Summer':{'rates':{'PERIOD_01_00':0}}}}
    s.adapter.tariff_matches=lambda expected, observed: expected.get('energy_charges')==observed.get('energy_charges')
    await s.session.start(120)
    s.state.tariff=deepcopy(s.adapter.forcing_tariff)
    s.state.tariff['code']=direction+'_NATIVE_MAX_previous'
    with pytest.raises(s.m.NativeMaxChargeError):
        await s.session.stop()
    assert s.session.record is not None
    assert not s.session.record.get('cleanup',{}).get('tariff_released')
    assert s.budget.native_max_claim('site')
    assert s.state.tariff['code']==direction+'_NATIVE_MAX_previous'
    # Once the exact submitted attempt becomes visible, normal cleanup can
    # restore its saved baseline and release the durable owner.
    s.state.tariff=deepcopy(s.adapter.forcing_tariff)
    assert await s.session.stop()
    assert s.state.tariff==s.original[1]
    assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['restoring', 'settling', 'restored'])
@pytest.mark.parametrize('foreign', [False, True])
async def test_persisted_tariff_release_is_reopened_for_a_visible_temporary_tariff(setup, phase, foreign):
    s=setup
    await s.session.start(120)
    await s.session._cancel_watch()
    s.store.data['phase']=phase
    s.store.data['cleanup']={'mode_released':True,'reserve_released':True,'tariff_released':True}
    s.state.config=deepcopy(s.original[0])
    s.state.tariff=deepcopy(s.adapter.forcing_tariff)
    if foreign:
        s.state.tariff['code']='CHARGE_NATIVE_MAX_previous'
    recovered=type(s.session)(s.adapter,s.store,clock=lambda:s.state.at,monotonic=lambda:s.state.at)
    try:
        if foreign:
            with pytest.raises(s.m.NativeMaxChargeError):
                await recovered.recover()
            assert s.budget.native_max_claim('site')
            assert not s.store.data['cleanup'].get('tariff_released')
            assert s.state.tariff['code']=='CHARGE_NATIVE_MAX_previous'
            s.state.tariff=deepcopy(s.original[1])
        assert await recovered.recover()
        assert s.state.tariff==s.original[1]
        assert not s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_temporary_tariff_arriving_before_final_release_keeps_the_owner(setup):
    s=setup
    await s.session.start(120)
    save=s.store.async_save
    async def late_tariff(data):
        await save(data)
        if isinstance(data,dict) and data.get('phase')=='restored':
            s.state.tariff={'code':'CHARGE_NATIVE_MAX_previous','name':'Force Charge'}
    s.store.async_save=late_tariff
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.stop()
        assert s.budget.native_max_claim('site')
        assert s.session.record is not None
    finally:
        s.store.async_save=save
        s.state.tariff=deepcopy(s.original[1])
        await s.session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['settling', 'restored'])
@pytest.mark.parametrize('unavailable', ['error', 'empty', 'identity'])
async def test_saved_cleanup_with_unavailable_tariff_readback_keeps_ownership_without_writes(setup, phase, unavailable):
    s=setup
    await s.session.start(120)
    await s.session._cancel_watch()
    s.store.data['phase']=phase
    s.store.data['cleanup']={'mode_released':True,'reserve_released':True,'tariff_released':True}
    s.state.config=deepcopy(s.original[0]);s.state.tariff=deepcopy(s.original[1])
    read=s.adapter.read_tariff
    async def unavailable_read():
        if unavailable=='error':raise OSError('readback unavailable')
        if unavailable=='identity':s.state.identity='replacement'
        return None if unavailable=='empty' else await read()
    s.adapter.read_tariff=unavailable_read
    recovered=type(s.session)(s.adapter,s.store,clock=lambda:s.state.at,monotonic=lambda:s.state.at)
    events=deepcopy(s.state.events)
    try:
        with pytest.raises(s.m.NativeMaxChargeError,match='readback is pending'):
            await recovered.recover()
        assert s.state.events==events
        assert s.budget.native_max_claim('site')
        assert s.store.data['phase']==phase
    finally:
        s.adapter.read_tariff=read;s.state.identity='paired'
        await recovered._cancel_watch()
        assert await recovered.recover()


@pytest.mark.asyncio
async def test_restore_remains_allowed_after_monitoring_or_licence_permission_loss(setup):
    s=setup;await s.session.start(120);s.state.policy=False
    assert await s.session.stop()
    assert (s.state.config,s.state.tariff)==s.original


@pytest.mark.asyncio
async def test_pairing_changed_during_restore_read_cannot_write(setup):
    s=setup;await s.session.start(120)
    original=s.adapter.read_tariff
    changed_at=[]
    async def replaced():
        result=await original();changed_at.append(len(s.state.events));s.state.identity='different';return result
    s.adapter.read_tariff=replaced
    count=len(s.state.events)
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.stop()
    assert len(s.state.events)==changed_at[0] and s.session.pending
    await s.session._cancel_watch()
    s.state.identity='paired';s.adapter.read_tariff=original
    assert await s.session.stop()


@pytest.mark.asyncio
async def test_external_reserve_change_during_apply_read_is_not_overwritten(setup):
    s=setup
    upload=s.adapter.upload
    async def interleave(*args):
        result=await upload(*args)
        s.state.config['site_info']['backup_reserve_percent']=30
        return result
    s.adapter.upload=interleave
    with pytest.raises(s.m.NativeMaxChargeError): await s.session.start(120)
    assert s.state.config['site_info']['backup_reserve_percent']==30
    assert not any(event[0]=='config' for event in s.state.events)
    assert not s.session.pending and not s.budget.native_max_claim('site')
    assert s.state.tariff==s.original[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('moment,change', [(moment,change)
    for moment in ('before_validate','before_send')
    for change in ('native_cap','software_cap','charge_disabled','permission','soc_cap')
    if (moment,change)!=('before_send','native_cap')])
async def test_config_submission_revalidates_actual_native_and_current_software_policy(setup,moment,change):
    s=setup
    def changed():
        if change=='native_cap':s.state.config['site_info']['max_site_meter_power_ac']=20
        if change=='software_cap':s.settings['optimization_max_grid_import_w']=10000
        if change=='charge_disabled':s.settings['optimization_max_charge_w']=0
        if change=='permission':s.settings['optimization_allow_grid_charge']=False
        if change=='soc_cap':s.settings['optimization_grid_charge_soc_cap']=.4
    # Native config changes after the actual RMW read are rejected by its
    # optimistic hash; this fixture models the fresh snapshot at validation.
    setattr(s.state,moment,changed)
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.start(120)
    assert not any(kind=='config' and update.get('site_info.backup_reserve_percent')==100
                   for kind,update in s.state.events)
    assert not s.session.pending and s.state.tariff==s.original[1]


@pytest.mark.asyncio
@pytest.mark.parametrize('field,external', [('reserve',30),('mode','backup')])
async def test_foreign_config_field_does_not_strand_owned_tariff_or_other_field(setup,field,external):
    s=setup;await s.session.start(120)
    if field=='reserve':s.state.config['site_info']['backup_reserve_percent']=external
    else:s.state.config['default_real_mode']=external
    assert await s.session.stop()
    assert s.state.tariff==s.original[1]
    assert s.state.config['site_info']['backup_reserve_percent']==(external if field=='reserve' else 5)
    assert s.state.config['default_real_mode']==(external if field=='mode' else 'self_consumption')


@pytest.mark.asyncio
async def test_tariff_outage_does_not_prevent_removing_owned_reserve_and_mode(setup):
    s=setup;await s.session.start(120)
    read=s.adapter.read_tariff
    async def offline():raise OSError('offline')
    s.adapter.read_tariff=offline
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.stop()
    assert s.state.config==s.original[0]
    assert s.session.pending and s.budget.native_max_claim('site')
    await s.session._cancel_watch();s.adapter.read_tariff=read
    assert await s.session.stop()
    assert s.state.tariff==s.original[1]


@pytest.mark.asyncio
async def test_autonomous_baseline_disarm_survives_restart_and_finishes_after_tariff_outage(setup):
    s=setup;s.state.config['default_real_mode']='autonomous'
    await s.session.start(120);s.state.upload_ok=False
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.stop()
    assert s.state.config['default_real_mode']=='self_consumption'
    assert s.state.config['site_info']['backup_reserve_percent']==5
    assert s.store.data['cleanup']['mode_disarmed']
    await s.session._cancel_watch();s.state.upload_ok=True
    # The failed Fleet attempt was ambiguous. Its late baseline readback,
    # rather than a retry or elapsed delay, resolves that submitted write.
    assert s.store.data['tariff_intent']=='baseline'
    s.state.tariff=deepcopy(s.original[1])
    recovered=type(s.session)(s.adapter,s.store,clock=lambda:s.state.at,monotonic=lambda:s.state.at)
    assert await recovered.recover()
    assert s.state.config['default_real_mode']=='autonomous' and s.state.tariff==s.original[1]


@pytest.mark.asyncio
async def test_cancellation_waits_for_submitted_tariff_before_cleanup_can_release_site(setup):
    s=setup;entered=asyncio.Event();finish=asyncio.Event()
    original=s.adapter.upload
    async def delayed(tariff,before_write):
        if tariff.get('code')!='UNIQUE_FORCE':return await original(tariff,before_write)
        fence=await before_write();fence();entered.set();await finish.wait()
        # A server-side write may complete after cancellation of its caller.
        s.state.tariff=deepcopy(tariff)
        return True
    s.adapter.upload=delayed
    start=asyncio.create_task(s.session.start(120));await entered.wait()
    stop=asyncio.create_task(s.session.stop());await asyncio.sleep(0);await asyncio.sleep(0)
    assert not stop.done() and s.session.pending and s.budget.native_max_claim('site')
    finish.set()
    with pytest.raises(s.m.NativeMaxChargeError):await start
    assert await stop
    assert s.state.tariff==s.original[1] and s.state.config==s.original[0]
    assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_http_timeout_does_not_expire_signed_config_before_late_application(setup):
    s=setup; submitted=asyncio.Event(); late=[]
    original=s.adapter.client._transport.write_config
    async def timeout(din,updates,*,before_write,validate_config,before_submit):
        if updates.get('site_info.backup_reserve_percent')!=100:
            return await original(din,updates,before_write=before_write,
                                  validate_config=validate_config,before_submit=before_submit)
        assert validate_config(deepcopy(s.state.config))
        await before_submit(s.state.at+.05)
        before_write();submitted.set()
        async def remotely_delayed():
            await asyncio.sleep(.02)
            assert s.store.data['local_acceptance_until']==1000.05
            assert s.budget.native_max_claim('site')
            s.state.config['default_real_mode']='autonomous'
            s.state.config['site_info']['backup_reserve_percent']=100
            s.state.at+=2
            late.append('applied after HTTP timeout')
        asyncio.create_task(remotely_delayed())
        raise TimeoutError('HTTP completed before envelope acceptance expired')
    s.adapter.client._transport.write_config=timeout
    start=asyncio.create_task(s.session.start(120));await submitted.wait();await asyncio.sleep(0)
    assert s.session.pending and s.budget.native_max_claim('site')
    with pytest.raises(s.m.NativeMaxChargeError,match='provider timed out'):await start
    assert late and (s.state.config,s.state.tariff)==s.original
    assert s.store.data is None and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_resume_timeout_retains_barrier_until_old_release_command_cannot_cancel_new_dispatch(setup):
    s=setup;submitted=asyncio.Event();late=[]
    async def delayed_resume(*,before_write,before_submit):
        await before_submit(s.state.at+.05);before_write();submitted.set()
        async def accepted_late():
            await asyncio.sleep(.02)
            assert s.budget.native_max_claim('site') and s.store.data
            late.append('old resume accepted before release to new control')
            s.state.at+=2
        asyncio.create_task(accepted_late())
        raise TimeoutError('resume HTTP timeout')
    s.adapter.client.resume_battery_operation=delayed_resume
    start=asyncio.create_task(s.session.start(120));await submitted.wait();await asyncio.sleep(0)
    assert s.session.pending and not any(k=='tariff' for k,_ in s.state.events)
    with pytest.raises(s.m.NativeMaxChargeError,match='provider timed out'):await start
    assert late and s.store.data is None and not s.budget.native_max_claim('site')
    assert (s.state.config,s.state.tariff)==s.original


@pytest.mark.asyncio
async def test_ambiguous_fleet_submission_is_quarantined_until_unique_late_tariff_arrives(setup):
    s=setup;original=s.adapter.upload
    async def timeout(tariff,before_write):
        if tariff.get('code')!='UNIQUE_FORCE':return await original(tariff,before_write)
        fence=await before_write();fence()
        raise TimeoutError('Fleet request may be queued remotely')
    s.adapter.upload=timeout
    with pytest.raises(s.m.NativeMaxChargeError,match='provider timed out'):await s.session.start(120)
    await s.session._cancel_watch()
    assert s.store.data['tariff_intent']=='forcing'
    assert s.state.tariff==s.original[1] and s.budget.native_max_claim('site')
    s.state.at+=600
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.stop()
    await s.session._cancel_watch()
    # Neither elapsed time nor an unchanged baseline proves the queued write
    # cannot arrive. This exact unique tariff proves its one attempt arrived.
    s.state.tariff=deepcopy(s.adapter.forcing_tariff)
    assert await s.session.stop()
    assert s.state.tariff==s.original[1] and s.store.data is None


def native_http_upload(setup, upload_harness):
    """Use the real native closure and sender against the fake HTTP boundary."""
    s = setup
    sender, hass, http, clock = upload_harness
    tree = ast.parse((ROOT/'__init__.py').read_text())
    get = next(node for node in ast.walk(tree)
               if isinstance(node, ast.AsyncFunctionDef) and node.name == '_get_native_max_charge_locked')
    upload = next(node for node in get.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == 'upload')
    namespace = dict(site_config=lambda: ('site', 'token', 'fleet_api'),
                     _local_powerwall_runtime={}, hass=hass,
                     entry=SimpleNamespace(entry_id='entry', data={}), CONF_FLEET_API_BASE_URL='fleet_base',
                     send_tariff_to_tesla=sender, _native_max_identity=lambda: 'paired',
                     identity='paired', HomeAssistantError=s.m.NativeMaxChargeError,
                     NativeMaxTariffNotSubmitted=getattr(s.m, 'NativeMaxTariffNotSubmitted', s.m.NativeMaxChargeError),
                     NativeMaxTariffRejected=getattr(s.m, 'NativeMaxTariffRejected', s.m.NativeMaxChargeError))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[upload], type_ignores=[])),
                 '<native-tariff-upload>', 'exec'), namespace)
    s.adapter.upload = namespace['upload']
    post = http.post

    def apply_accepted_tariff(url, **kwargs):
        response = post(url, **kwargs)
        if response.status == 200:
            s.state.tariff = deepcopy(kwargs['json']['tou_settings']['tariff_content_v2'])
        return response

    http.post = apply_accepted_tariff
    return http, clock


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
async def test_policy_denial_after_journaling_before_post_releases_native_claim(setup, upload_harness, direction):
    s = setup
    s.adapter.direction = direction
    http, _clock = native_http_upload(s, upload_harness)
    save = s.store.async_save

    async def deny_after_intent(data):
        await save(data)
        if data and data.get('tariff_intent') == 'forcing':
            s.state.policy = False

    s.store.async_save = deny_after_intent
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
        assert http.posts == []
        assert not s.session.pending and s.store.data is None
        assert not s.budget.native_max_claim('site')
        assert (s.state.config, s.state.tariff) == s.original
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_revoked_application_still_records_drained_provider_as_unsent(setup, upload_harness):
    s = setup
    s.adapter.direction = 'discharge'
    http, _clock = native_http_upload(s, upload_harness)
    save = s.store.async_save
    intent, resume = asyncio.Event(), asyncio.Event()

    async def pause_after_intent(data):
        await save(data)
        if data and data.get('tariff_intent') == 'forcing':
            intent.set()
            await resume.wait()

    s.store.async_save = pause_after_intent
    task = asyncio.create_task(s.session.start(120))
    try:
        await asyncio.wait_for(intent.wait(), 2)
        s.state.policy = False
        task.cancel()
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert http.posts == []
        assert s.store.data is None and not s.session.pending
        assert not s.budget.native_max_claim('site')
        assert (s.state.config, s.state.tariff) == s.original
    finally:
        resume.set()
        if not task.done():
            task.cancel()
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['timeout', 'server_error'])
async def test_http_boundary_unknown_outcome_keeps_native_intent_across_restart(setup, upload_harness, outcome):
    s = setup
    http, clock = native_http_upload(s, upload_harness)
    http.responses = [500]
    if outcome == 'timeout':
        def timed_out(url, **kwargs):
            http.posts.append((clock.now, url, kwargs['json']))
            raise TimeoutError('request may have been accepted')
        http.post = timed_out
    recovered = None
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
        await s.session._cancel_watch()
        assert len(http.posts) == 1
        assert s.store.data['tariff_intent'] == 'forcing'
        assert s.state.tariff == s.original[1]
        recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at,
                                    monotonic=lambda: s.state.at)
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.recover()
        assert len(http.posts) == 1
        assert recovered.pending and s.budget.native_max_claim('site')
    finally:
        await s.session._cancel_watch()
        if recovered:
            await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
async def test_rejected_native_tariff_does_not_quarantine_site_or_bypass_cooldown(setup, upload_harness, direction):
    s = setup
    s.adapter.direction = direction
    http, clock = native_http_upload(s, upload_harness)
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
        assert not s.session.pending
        assert s.store.data is None and not s.budget.native_max_claim('site')
        assert (s.state.config, s.state.tariff) == s.original
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
        assert len(http.posts) == 1 and not s.session.pending
        clock.now = 282
        s.state.at += 282
        assert (await s.session.start(120))['active']
        assert len(http.posts) == 2
        assert await s.session.stop()
        assert (s.state.config, s.state.tariff) == s.original
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['self_consumption', 'autonomous'])
async def test_rejected_baseline_restore_can_retry_after_restart_and_cooldown(setup, upload_harness, mode):
    s = setup
    s.state.config['default_real_mode'] = mode
    original = deepcopy(s.state.config), deepcopy(s.state.tariff)
    http, clock = native_http_upload(s, upload_harness)
    http.responses = [200, 429, 200]
    recovered = None
    try:
        assert (await s.session.start(120))['active']
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.stop()
        assert s.session.pending and s.budget.native_max_claim('site')
        assert not s.store.data.get('tariff_intent')
        await s.session._cancel_watch()
        recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at,
                                    monotonic=lambda: s.state.at)
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.recover()
        assert len(http.posts) == 2 and recovered.pending
        await recovered._cancel_watch()
        clock.now = 282
        s.state.at += 282
        assert await recovered.recover()
        assert len(http.posts) == 3
        assert (s.state.config, s.state.tariff) == original
        assert s.store.data is None and not s.budget.native_max_claim('site')
    finally:
        await s.session._cancel_watch()
        if recovered:
            await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['unavailable', 'foreign_temporary'])
async def test_discharge_restore_watch_bounds_readback_and_recovers_after_restart(setup, monkeypatch, failure):
    s = setup
    s.adapter.direction = 'discharge'
    await s.session.start(120)
    await s.session._cancel_watch()
    s.state.at += 121
    read = s.adapter.read_tariff
    reads = []
    failed_at = []
    attempts = []

    async def intermittent_tariff():
        reads.append(s.state.at)
        if len(attempts) <= 2:
            if failure == 'unavailable':
                raise s.m.NativeMaxChargeError('Native Max tariff readback is unavailable')
            return {'code': 'FOREIGN_TEMPORARY', 'name': 'another temporary controller'}
        return await read()

    s.adapter.read_tariff = intermittent_tariff
    recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at,
                                monotonic=lambda: s.state.at)
    await recovered.load()
    restore = recovered._restore_locked

    async def restore_attempt():
        attempts.append(s.state.at)
        try:
            await restore()
        except s.m.NativeMaxChargeError:
            failed_at.append(s.state.at)
            assert recovered.pending and s.store.data
            assert s.budget.native_max_claim('site')
            # Refused/unavailable readback must never submit a baseline tariff.
            assert len([event for event in s.state.events if event[0] == 'tariff']) == 1
            raise

    real_sleep = asyncio.sleep

    async def advance(seconds):
        if seconds >= 30:
            assert not recovered._lock.locked()
        s.state.at += seconds
        await real_sleep(0)

    monkeypatch.setattr(recovered, '_restore_locked', restore_attempt)
    monkeypatch.setattr(asyncio, 'sleep', advance)
    await recovered._watch(recovered.record['id'], recovered._generation)
    assert len(attempts) == 3 and len(failed_at) == 2
    assert all(later - earlier >= 30 for earlier, later in zip(attempts, attempts[1:]))
    # Completion also revalidates the tariff around physical settling.
    assert len(reads) <= 5 * len(attempts)
    assert not recovered.pending and s.store.data is None
    assert not s.budget.native_max_claim('site')
    assert (s.state.config, s.state.tariff) == s.original
    assert len([event for event in s.state.events if event[0] == 'tariff']) == 2


@pytest.mark.asyncio
async def test_settings_restored_with_high_battery_draw_keeps_ev_barrier_across_restart(setup):
    s=setup;await s.session.start(120)
    s.state.battery_w=-13800
    with pytest.raises(s.m.NativeMaxChargeError,match='physical settling'):
        await s.session.stop()
    assert (s.state.config,s.state.tariff)==s.original
    assert s.store.data['phase']=='settling' and s.budget.native_max_claim('site')
    await s.session._cancel_watch();events=deepcopy(s.state.events)
    recovered=type(s.session)(s.adapter,s.store,clock=lambda:s.state.at,monotonic=lambda:s.state.at)
    with pytest.raises(s.m.NativeMaxChargeError,match='physical settling'):
        await recovered.recover()
    await recovered._cancel_watch()
    assert s.budget.native_max_claim('site') and s.state.events==events
    s.state.battery_w=0
    assert await recovered.recover()
    assert not s.budget.native_max_claim('site') and s.state.events==events


@pytest.mark.asyncio
async def test_one_safe_sample_followed_by_renewed_draw_cannot_release_ev_capacity(setup):
    s=setup;await s.session.start(120)
    original=s.adapter.client.get_snapshot;reads=[]
    async def samples():
        s.state.battery_w=0 if not reads else -10000
        reads.append(s.state.battery_w)
        return await original()
    s.adapter.client.get_snapshot=samples
    with pytest.raises(s.m.NativeMaxChargeError,match='physical settling'):
        await s.session.stop()
    await s.session._cancel_watch()
    assert reads==[0,-10000] and s.store.data['phase']=='settling'
    assert s.budget.native_max_claim('site')
    s.adapter.client.get_snapshot=original;s.state.battery_w=0
    assert await s.session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('direction,watts',[('charge',-10000),('discharge',10000)])
async def test_large_site_one_shot_kick_releases_before_native_tariff_and_restores(setup,direction,watts):
    s=setup
    s.adapter.direction=direction;s.adapter.startup_kick=True
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=15000,
                      optimization_backup_reserve=.2)
    assert (await s.session.start(120))['active']
    events=[e[0] for e in s.state.events]
    assert events[:3]==['kick','resume','tariff']
    assert [e[1] for e in s.state.events if e[0]=='kick']==[(watts,30)]
    assert s.store.data['expires_at']==1120
    assert not s.store.data.get('kick_pending')
    assert s.store.data['baseline']['direction']==direction
    if direction=='discharge':
        assert s.state.config['site_info']['backup_reserve_percent']==20
        assert s.state.config['site_info']['customer_preferred_export_rule']=='battery_ok'
    assert await s.session.stop()
    assert (s.state.config,s.state.tariff)==s.original
    assert not s.session.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('baseline_rule', ['battery_ok', 'pv_only', 'never'])
@pytest.mark.parametrize('readback', ['missing', 'null', 'offline', 'external'])
@pytest.mark.parametrize('unsettled', [False, True])
async def test_restart_releases_unchanged_export_rule_but_waits_for_physical_settling(
        setup, readback, unsettled, baseline_rule):
    s = setup
    s.adapter.direction = 'discharge'
    s.settings.update(optimization_max_discharge_w=20000,
                      optimization_max_grid_export_w=15000,
                      optimization_backup_reserve=.2)
    s.state.config['site_info']['customer_preferred_export_rule'] = baseline_rule
    await s.session.start(120)
    await s.session._cancel_watch()
    # Match a persisted discharge recovery whose other settings are released.
    s.store.data['phase'] = 'restoring'
    s.store.data['cleanup'] = dict(reserve_released=True, mode_released=True,
                                 tariff_released=True)
    s.state.config['default_real_mode'] = 'self_consumption'
    s.state.config['site_info']['backup_reserve_percent'] = 5
    s.state.tariff = deepcopy(s.original[1])
    s.state.battery_w = 10000 if unsettled else 0
    if readback == 'external':
        s.state.config['site_info']['customer_preferred_export_rule'] = 'never'
    read_config = s.adapter.client._transport.read_config
    async def unavailable_export(din):
        if readback == 'offline':
            raise OSError('local config unavailable')
        config = await read_config(din)
        if readback == 'missing':
            config['site_info'].pop('customer_preferred_export_rule')
        elif readback == 'null':
            config['site_info']['customer_preferred_export_rule'] = None
        return config
    s.adapter.client._transport.read_config = unavailable_export
    recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at,
                                monotonic=lambda: s.state.at)
    events = deepcopy(s.state.events)
    try:
        if baseline_rule != 'battery_ok' and readback != 'external':
            with pytest.raises(s.m.NativeMaxChargeError, match='restore was not confirmed'):
                await recovered.recover()
            assert s.store.data['phase'] == 'restoring'
            assert not s.store.data['cleanup'].get('export_released')
            assert s.budget.native_max_claim('site')
            assert s.state.events == events
            return
        if unsettled:
            with pytest.raises(s.m.NativeMaxChargeError, match='physical settling'):
                await recovered.recover()
            await recovered._cancel_watch()
            assert s.store.data['cleanup']['export_released']
            assert s.store.data['phase'] == 'settling'
            assert s.budget.native_max_claim('site')
            s.state.battery_w = 0
        assert await recovered.recover()
        assert not recovered.pending and not s.store.data
        assert not s.budget.native_max_claim('site')
        assert s.state.events == events
        assert s.state.config['site_info']['customer_preferred_export_rule'] == (
            'never' if readback == 'external' else 'battery_ok')
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('busy', ['battery','solar','home'])
async def test_busy_large_inverter_skips_kick_and_uses_tariff(setup,busy):
    s=setup;s.adapter.startup_kick=True
    if busy=='battery':s.state.battery_w=12000
    if busy=='solar':s.state.solar_w=12000
    if busy=='home':s.state.load_w=12000
    await s.session.start(120)
    assert not any(e[0]=='kick' for e in s.state.events)
    assert any(e[0]=='tariff' for e in s.state.events)
    assert await s.session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('response',['rejected','timeout'])
async def test_uncertain_kick_is_released_before_tariff_without_a_second_pulse(setup,response):
    s=setup;s.adapter.startup_kick=True
    if response=='rejected':s.state.kick_ok=False
    else:s.state.kick_error=TimeoutError('uncertain submission')
    await s.session.start(120)
    assert [e[0] for e in s.state.events][:3]==['kick','resume','tariff']
    assert sum(e[0]=='kick' for e in s.state.events)==1
    assert await s.session.stop()


@pytest.mark.asyncio
async def test_revocation_after_kick_only_resumes_and_never_uploads_forcing_tariff(setup):
    s=setup;s.adapter.startup_kick=True
    s.state.after_kick=lambda:setattr(s.state,'policy',False)
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.start(120)
    assert [e[0] for e in s.state.events]==['kick','resume']
    assert (s.state.config,s.state.tariff)==s.original
    assert not s.session.pending


@pytest.mark.asyncio
async def test_failed_kick_release_keeps_owner_until_cleanup_succeeds(setup):
    s=setup;s.adapter.startup_kick=True;s.state.resume_ok=False
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.start(120)
    assert s.store.data['kick_pending'] and s.session.pending
    assert not any(e[0]=='tariff' for e in s.state.events)
    s.state.resume_ok=True
    assert await s.session.stop()
    assert not s.session.pending


@pytest.mark.asyncio
async def test_discharge_recovery_retains_owner_until_export_settles(setup):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=15000)
    await s.session.start(120)
    s.state.battery_w=5000
    with pytest.raises(s.m.NativeMaxChargeError,match='settling'):await s.session.stop()
    assert s.store.data['phase']=='settling'
    assert (s.state.config,s.state.tariff)==s.original
    count=len(s.state.events);s.state.battery_w=900
    assert await s.session.stop()
    assert len(s.state.events)==count


@pytest.mark.asyncio
async def test_charge_restore_accepts_solar_surplus_without_releasing_grid_charging(setup):
    s = setup
    await s.session.start(120)
    assert s.store.data['baseline']['settle_charge_w'] == 0
    s.state.solar_w = 4500
    s.state.load_w = 1000
    s.state.battery_w = -20000
    with pytest.raises(s.m.NativeMaxChargeError, match='settling'):
        await s.session.stop()
    assert s.session.pending and s.budget.native_max_claim('site')
    assert (s.state.config, s.state.tariff) == s.original
    count = len(s.state.events)
    s.state.battery_w = -3500
    assert await s.session.stop()
    assert len(s.state.events) == count
    assert not s.session.pending and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_restart_releases_uncertain_startup_kick_without_replaying_it(setup):
    s=setup;s.adapter.startup_kick=True;s.state.resume_ok=False
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.start(120)
    await s.session._cancel_watch()
    assert s.store.data['kick_pending']
    s.store.data['local_acceptance_until']=s.state.at+1
    s.state.resume_ok=True
    recovered=type(s.session)(s.adapter,s.store,clock=lambda:s.state.at,monotonic=lambda:s.state.at)
    count=len(s.state.events)
    task=asyncio.create_task(recovered.recover());await asyncio.sleep(.02)
    assert not task.done() and len(s.state.events)==count
    s.state.at+=2
    assert await task
    assert sum(e[0]=='kick' for e in s.state.events)==1
    assert not any(e[0]=='tariff' for e in s.state.events)
    assert s.store.data is None and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('startup_kick', [False, True])
async def test_optimizer_charge_enables_initially_disabled_grid_then_restores_it(setup, startup_kick):
    s = setup
    field = 'disallow_charge_from_grid_with_solar_installed'
    s.state.config['site_info'][field] = True
    original = deepcopy(s.state.config), deepcopy(s.state.tariff)
    s.adapter.planning_request = True
    s.adapter.startup_kick = startup_kick
    s.settings.update(powerwall_native_capacity_w=20000, optimization_max_charge_w=20000)
    try:
        assert (await s.session.start(180 * 60))['active']
        assert s.state.events[0] == ('config', {'site_info.' + field: False})
        assert s.state.config['site_info'][field] is False
        assert s.store.data['baseline']['grid_charge_blocked'] is True
        # A later device-side disable ends forcing rather than being enabled again.
        s.state.config['site_info'][field] = True
        assert not await s.adapter.guard()
        s.state.config['site_info'][field] = False
        assert await s.session.stop()
        assert (s.state.config, s.state.tariff) == original
        assert not s.budget.native_max_claim('site')
    finally:
        await s.session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('denial', ['permission', 'site_cap', 'soc', 'grid', 'policy'])
async def test_optimizer_grid_setup_cannot_bypass_current_safety_policy(setup, denial):
    s = setup
    s.adapter.planning_request = True
    s.settings['powerwall_native_capacity_w'] = 20000
    s.state.config['site_info']['disallow_charge_from_grid_with_solar_installed'] = True
    if denial == 'permission': s.settings['optimization_allow_grid_charge'] = False
    if denial == 'site_cap': s.settings['optimization_max_grid_import_w'] = 14000
    if denial == 'soc': s.state.soc = 100
    if denial == 'grid': s.state.grid = 'SystemIslandedActive'
    if denial == 'policy': s.state.policy = False
    with pytest.raises(s.m.NativeMaxChargeError, match='policy denied'):
        await s.session.start(120)
    assert not s.state.events and not s.session.pending


@pytest.mark.asyncio
async def test_uncertain_grid_enable_restores_after_restart_without_starting_charge(setup):
    s = setup
    field = 'disallow_charge_from_grid_with_solar_installed'
    s.state.config['site_info'][field] = True
    original = deepcopy(s.state.config), deepcopy(s.state.tariff)
    s.adapter.planning_request = True
    s.settings['powerwall_native_capacity_w'] = 20000
    transport = s.adapter.client._transport
    write = transport.write_config
    async def uncertain(din, updates, **kwargs):
        if updates.get('site_info.' + field) is False:
            assert s.store.data['baseline']['grid_charge_blocked'] is True
            result = await write(din, updates, **kwargs)
            assert result and s.store.data['grid_charge_intent'] is True
            raise TimeoutError('enable may have arrived')
        if updates.get('site_info.' + field) is True:
            return False
        return await write(din, updates, **kwargs)
    transport.write_config = uncertain
    with pytest.raises(s.m.NativeMaxChargeError, match='provider timed out'):
        await s.session.start(120)
    assert s.session.pending and s.budget.native_max_claim('site')
    assert s.state.config['site_info'][field] is False
    assert all(event[0] == 'config' for event in s.state.events)
    await s.session._cancel_watch()
    transport.write_config = write
    restarted = s.session.__class__(s.adapter, s.store, clock=lambda: s.state.at, monotonic=lambda: s.state.at)
    assert await restarted.recover()
    assert (s.state.config, s.state.tariff) == original
    assert not s.budget.native_max_claim('site') and not s.store.data


@pytest.mark.asyncio
async def test_grid_setup_requires_confirmed_readback_before_any_force_write(setup):
    s = setup
    field = 'disallow_charge_from_grid_with_solar_installed'
    s.state.config['site_info'][field] = True
    s.adapter.planning_request = True
    s.settings['powerwall_native_capacity_w'] = 20000
    write = s.adapter.client._transport.write_config
    async def unchanged(din, updates, **kwargs):
        result = await write(din, updates, **kwargs)
        if updates.get('site_info.' + field) is False:
            s.state.config['site_info'][field] = True
        return result
    s.adapter.client._transport.write_config = unchanged
    with pytest.raises(s.m.NativeMaxChargeError, match='preparation readback'):
        await s.session.start(120)
    assert not any(event[0] in ('tariff', 'kick', 'resume') for event in s.state.events)
    assert s.state.config['site_info'][field] is True
    assert not s.session.pending


@pytest.mark.asyncio
async def test_external_enable_before_grid_setup_is_not_adopted_as_owned(setup):
    s = setup
    field = 'disallow_charge_from_grid_with_solar_installed'
    s.state.config['site_info'][field] = True
    s.adapter.planning_request = True
    s.settings['powerwall_native_capacity_w'] = 20000
    write = s.adapter.client._transport.write_config
    async def external_enable(din, updates, **kwargs):
        if updates.get('site_info.' + field) is False:
            s.state.config['site_info'][field] = False
        return await write(din, updates, **kwargs)
    s.adapter.client._transport.write_config = external_enable
    with pytest.raises(s.m.NativeMaxChargeError, match='preparation readback'):
        await s.session.start(120)
    assert s.state.config['site_info'][field] is False
    assert not s.state.events and not s.session.pending


@pytest.mark.asyncio
async def test_grid_disabled_again_before_tariff_submission_is_preserved(setup):
    s = setup
    field = 'disallow_charge_from_grid_with_solar_installed'
    s.state.config['site_info'][field] = True
    s.adapter.planning_request = True
    s.settings['powerwall_native_capacity_w'] = 20000
    async def external_disable(tariff, before_write):
        s.state.config['site_info'][field] = True
        await before_write()
        raise AssertionError('must not authorize tariff')
    s.adapter.upload = external_disable
    with pytest.raises(s.m.NativeMaxChargeError, match='policy denied'):
        await s.session.start(120)
    assert not any(event[0] == 'tariff' for event in s.state.events)
    assert s.state.config['site_info'][field] is True
    assert not s.session.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('direction',['charge','discharge'])
async def test_optimizer_native_force_accepts_planning_rate_below_native_rating(setup,direction):
    s=setup;s.adapter.direction=direction;s.adapter.planning_request=True
    s.settings.update(powerwall_native_capacity_w=20000,optimization_max_discharge_w=15000)
    assert (await s.session.start(120))['active']
    assert any(event[0]=='tariff' for event in s.state.events)
    assert await s.session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('optimizer', [False, True])
async def test_reported_large_site_tightens_export_before_tariff_and_restores(setup, optimizer):
    s=setup;s.adapter.direction='discharge';s.adapter.planning_request=optimizer
    s.settings.update(powerwall_native_capacity_w=21040, optimization_max_discharge_w=21000,
                      optimization_max_grid_export_w=10000, optimization_backup_reserve=.66)
    s.state.soc=72;s.state.config['site_info']['min_site_meter_power_ac']=-10.1
    original=deepcopy(s.state.config)
    upload=s.adapter.upload
    async def checked_upload(tariff,before_write):
        if tariff.get('code')=='UNIQUE_FORCE':
            assert s.state.config['site_info']['min_site_meter_power_ac']==-10
        return await upload(tariff,before_write)
    s.adapter.upload=checked_upload
    assert (await s.session.start(480))['active']
    assert s.store.data['baseline']['export_limit']==-10.1
    assert s.state.config['site_info']['backup_reserve_percent']==66
    assert s.settings['optimization_max_grid_export_w']==10000
    assert s.state.config['site_info']['min_site_meter_power_ac']==-10
    assert await s.session.stop()
    assert s.state.config==original


@pytest.mark.asyncio
async def test_managed_ev_discharge_uses_durable_cap_preparation_before_forcing(setup):
    s = setup
    s.adapter.direction = 'discharge'
    s.settings.update(optimization_max_discharge_w=21000,
                      optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac'] = -10.1
    original = deepcopy(s.state.config)
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 2300,
                'operation': 'rate', 'target_amps': 10},
        {'rate_reduction': False, 'current_amps': 10}, lambda: True)
    assert (await s.session.start(120))['active']
    claim = s.budget.native_max_claim('site')
    assert claim['preparing'] is False and claim['ev_coexistence'] is True
    assert s.state.config['site_info']['min_site_meter_power_ac'] == -10
    kinds = [kind for kind, _ in s.state.events]
    assert kinds.index('config') < kinds.index('resume') < kinds.index('tariff')
    assert await s.session.stop()
    assert s.state.config == original
    assert 'VIN' in s.budget.managed


@pytest.mark.asyncio
async def test_supplied_writer_config_requires_exact_fresh_config_provenance(setup):
    s = setup
    s.adapter.direction = 'discharge'
    s.settings['optimization_max_grid_export_w'] = 10000
    s.state.config['site_info']['min_site_meter_power_ac'] = -10
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 2300,
                'operation': 'rate', 'target_amps': 10},
        {'rate_reduction': False, 'current_amps': 10}, lambda: True)
    candidate = deepcopy(s.state.config)
    original = s.adapter.client.get_snapshot

    async def missing_provenance():
        snapshot = await original()
        snapshot.config_observed_monotonic = None
        return snapshot

    s.adapter.client.get_snapshot = missing_provenance
    assert not await s.adapter.guard(native_config=candidate)
    assert s.adapter.guard_denial_reason == 'managed_ev_ownership_present'

    async def stale_provenance():
        snapshot = await original()
        snapshot.config_observed_monotonic = s.state.at - 6
        return snapshot

    s.adapter.client.get_snapshot = stale_provenance
    assert not await s.adapter.guard(native_config=candidate)
    assert s.adapter.guard_denial_reason == 'managed_ev_ownership_present'

    s.adapter.client.get_snapshot = original
    s.state.config['site_info']['min_site_meter_power_ac'] = -9
    assert not await s.adapter.guard(native_config=candidate)
    assert s.adapter.guard_denial_reason == 'native_config_changed'


@pytest.mark.asyncio
@pytest.mark.parametrize('original_limit', [-10.1, -1e9])
@pytest.mark.parametrize('readback_seconds', [5, 6])
async def test_slow_confirmed_export_cap_refreshes_evidence_without_rewriting(setup, original_limit, readback_seconds):
    s = setup
    s.adapter.direction = 'discharge'
    s.adapter.planning_request = True
    s.settings.update(powerwall_native_capacity_w=15000, optimization_max_discharge_w=15000,
                      optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac'] = original_limit
    original = deepcopy(s.state.config)
    read = s.adapter.client._transport.read_config
    delayed = False

    async def slow_cap_readback(din):
        nonlocal delayed
        current = await read(din)
        if not delayed and current['site_info']['min_site_meter_power_ac'] == -10:
            delayed = True
            s.state.at += readback_seconds
        return current

    s.adapter.client._transport.read_config = slow_cap_readback
    try:
        assert (await s.session.start(120))['active']
        assert delayed
        assert s.session.record['expires_at'] == 1120
        assert sum(e == ('config', {'site_info.min_site_meter_power_ac': -10})
                   for e in s.state.events) == 1
        assert any(e[0] == 'tariff' for e in s.state.events)
        assert await s.session.stop()
        assert s.state.config == original
        assert not s.budget.native_max_claim('site')
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['policy', 'raised_cap', 'unknown_cap', 'slow_snapshot'])
async def test_slow_export_cap_readback_never_bypasses_new_safety_evidence(setup, change):
    s = setup
    s.adapter.direction = 'discharge'
    s.settings.update(optimization_max_discharge_w=15000, optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac'] = -1e9
    read = s.adapter.client._transport.read_config
    snapshot = s.adapter.client.get_snapshot
    delayed = False

    async def slow_cap_readback(din):
        nonlocal delayed
        current = await read(din)
        if not delayed and current['site_info']['min_site_meter_power_ac'] == -10:
            delayed = True
            s.state.at += 6
            if change == 'policy':
                s.state.policy = False
            elif change == 'raised_cap':
                s.state.config['site_info']['min_site_meter_power_ac'] = -20
            elif change == 'unknown_cap':
                s.state.config['site_info'].pop('min_site_meter_power_ac')
        return current

    async def fresh_snapshot():
        if delayed and change == 'slow_snapshot':
            s.state.at += 6
        return await snapshot()

    s.adapter.client._transport.read_config = slow_cap_readback
    s.adapter.client.get_snapshot = fresh_snapshot
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.session.start(120)
        assert delayed
        assert not any(e[0] == 'tariff' for e in s.state.events)
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_cancel_during_export_cap_evidence_refresh_restores_without_forcing(setup):
    s = setup
    s.adapter.direction = 'discharge'
    s.settings.update(optimization_max_discharge_w=15000, optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac'] = -1e9
    original = deepcopy(s.state.config)
    read = s.adapter.client._transport.read_config
    snapshot = s.adapter.client.get_snapshot
    delayed = blocked = False
    waiting = asyncio.Event()

    async def slow_cap_readback(din):
        nonlocal delayed
        current = await read(din)
        if not delayed and current['site_info']['min_site_meter_power_ac'] == -10:
            delayed = True
            s.state.at += 6
        return current

    async def blocked_refresh():
        nonlocal blocked
        if delayed and not blocked:
            blocked = True
            waiting.set()
            await asyncio.Event().wait()
        return await snapshot()

    s.adapter.client._transport.read_config = slow_cap_readback
    s.adapter.client.get_snapshot = blocked_refresh
    task = asyncio.create_task(s.session.start(120))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not any(e[0] == 'tariff' for e in s.state.events)
        assert s.state.config == original
        assert not s.session.pending and not s.budget.native_max_claim('site')
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await s.session._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('original_limit', [-10.1, -1e9])
async def test_export_bound_unconfirmed_never_uploads_forcing_tariff(setup, original_limit):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=21000,optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac']=original_limit
    write=s.adapter.client._transport.write_config
    async def ignored_limit(din,updates,**kwargs):
        result=await write(din,updates,**kwargs)
        if 'site_info.min_site_meter_power_ac' in updates:
            s.state.config['site_info']['min_site_meter_power_ac']=original_limit
        return result
    s.adapter.client._transport.write_config=ignored_limit
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.start(120)
    assert not any(e[0]=='tariff' for e in s.state.events)
    assert not s.session.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('original_limit', [-10.1, -1e9])
async def test_export_limit_retained_through_settling_and_restart(setup, original_limit):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=21000,optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac']=original_limit
    await s.session.start(120)
    s.state.battery_w=5000
    with pytest.raises(s.m.NativeMaxChargeError,match='settling'):await s.session.stop()
    await s.session._cancel_watch()
    assert s.store.data['phase']=='settling'
    assert s.state.config['site_info']['min_site_meter_power_ac']==-10
    s.state.battery_w=900
    recovered_adapter=type(s.adapter)(**{
        key:getattr(s.adapter,key) for key in (
            'client','identity','current_identity','policy','config','read_tariff','upload',
            'restorable','forcing_tariff','entry_id','site','monotonic','settle_interval','clock')},
        budget=type(s.budget)(s.budget.store,clock=lambda:s.state.at))
    recovered=type(s.session)(recovered_adapter,s.store,clock=lambda:s.state.at,monotonic=lambda:s.state.at)
    assert await recovered.recover()
    assert s.state.config['site_info']['min_site_meter_power_ac']==original_limit


@pytest.mark.asyncio
async def test_export_limit_changed_externally_is_preserved_on_restore(setup):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=21000,optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac']=-10.1
    await s.session.start(120)
    s.state.config['site_info']['min_site_meter_power_ac']=-8
    assert await s.session.stop()
    assert s.state.config['site_info']['min_site_meter_power_ac']==-8


@pytest.mark.asyncio
async def test_second_native_max_session_can_reacquire_after_export_limit_restore(setup):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=21000,optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac']=-10.1
    for _ in range(2):
        assert (await s.session.start(120))['active']
        assert s.state.config['site_info']['min_site_meter_power_ac']==-10
        assert await s.session.stop()
        assert s.state.config['site_info']['min_site_meter_power_ac']==-10.1


@pytest.mark.asyncio
@pytest.mark.parametrize('optimizer', [False, True])
async def test_unset_native_export_limit_is_tightened_before_large_site_tariff(setup, optimizer):
    s=setup;s.adapter.direction='discharge';s.adapter.planning_request=optimizer
    s.settings.update(powerwall_native_capacity_w=21040, optimization_max_discharge_w=21000,
                      optimization_max_grid_export_w=18800)
    s.state.config['site_info']['min_site_meter_power_ac']=-1e9
    original=deepcopy(s.state.config)
    upload=s.adapter.upload
    async def checked_upload(tariff,before_write):
        if tariff.get('code')=='UNIQUE_FORCE':
            assert s.state.config['site_info']['min_site_meter_power_ac']==-18.8
        return await upload(tariff,before_write)
    s.adapter.upload=checked_upload
    for _ in range(2):
        assert (await s.session.start(120))['active']
        assert s.store.data['baseline']['export_limit']==-1e9
        assert s.state.config['site_info']['min_site_meter_power_ac']==-18.8
        assert await s.session.stop()
        assert s.state.config==original
        assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('native_limit', [None, 'missing', True, '-1000000000', float('nan'), float('inf'), 1, 0])
async def test_unknown_invalid_or_zero_native_export_limit_never_forces(setup, native_limit):
    s=setup;s.adapter.direction='discharge';s.adapter.planning_request=True
    s.settings.update(powerwall_native_capacity_w=21040, optimization_max_discharge_w=21000,
                      optimization_max_grid_export_w=18800)
    if native_limit=='missing':
        s.state.config['site_info'].pop('min_site_meter_power_ac')
    else:
        s.state.config['site_info']['min_site_meter_power_ac']=native_limit
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.start(120)
    assert not s.state.events and not s.session.pending
    assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
async def test_native_export_cap_raised_during_session_revokes_forcing(setup):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=21000,optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac']=-10.1
    await s.session.start(120)
    s.state.config['site_info']['min_site_meter_power_ac']=-12
    assert not await s.adapter.guard()
    assert await s.session.stop()
    assert s.state.config['site_info']['min_site_meter_power_ac']==-12


@pytest.mark.asyncio
@pytest.mark.parametrize('original_limit', [-10.1, -1e9])
async def test_failed_native_limit_restore_retains_cleanup_for_retry(setup, original_limit):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=21000,optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac']=original_limit
    await s.session.start(120)
    write=s.adapter.client._transport.write_config
    async def fail_restore(din,updates,**kwargs):
        if updates.get('site_info.min_site_meter_power_ac')==original_limit:
            return False
        return await write(din,updates,**kwargs)
    s.adapter.client._transport.write_config=fail_restore
    with pytest.raises(s.m.NativeMaxChargeError,match='site limit restore'):
        await s.session.stop()
    await s.session._cancel_watch()
    assert s.store.data['phase']=='settling' and s.budget.native_max_claim('site')
    assert s.state.config['site_info']['min_site_meter_power_ac']==-10
    s.adapter.client._transport.write_config=write
    assert await s.session.stop()
    assert s.state.config['site_info']['min_site_meter_power_ac']==original_limit


@pytest.mark.asyncio
async def test_export_limit_edit_before_acquisition_write_blocks_forcing(setup):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=21000,optimization_max_grid_export_w=10000)
    s.state.config['site_info']['min_site_meter_power_ac']=-10.1
    write=s.adapter.client._transport.write_config
    async def changed(din,updates,**kwargs):
        if 'site_info.min_site_meter_power_ac' in updates:
            s.state.config['site_info']['min_site_meter_power_ac']=-8
        return await write(din,updates,**kwargs)
    s.adapter.client._transport.write_config=changed
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.start(120)
    assert not any(e[0]=='tariff' for e in s.state.events)
    assert s.state.config['site_info']['min_site_meter_power_ac']==-8
    assert not s.session.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('optimizer', [False, True])
@pytest.mark.parametrize('original_limit', [-1e9, -2e9])
async def test_unset_export_limit_is_confirmed_before_native_force_and_restored_exactly(setup, optimizer, original_limit):
    s=setup;s.adapter.direction='discharge';s.adapter.planning_request=optimizer
    s.adapter.startup_kick=True
    s.settings.update(powerwall_native_capacity_w=20000, optimization_max_discharge_w=20000,
                      optimization_max_grid_export_w=18800)
    s.state.config['site_info']['min_site_meter_power_ac']=original_limit
    original=deepcopy(s.state.config)
    upload,read=s.adapter.upload,s.adapter.client._transport.read_config
    async def read_config(din):
        config=await read(din)
        s.state.events.append(('cap_readback',config['site_info']['min_site_meter_power_ac']))
        return config
    async def checked_upload(tariff,before_write):
        if tariff.get('code')=='UNIQUE_FORCE':
            assert s.store.data['baseline']['export_limit']==original_limit
            assert s.state.config['site_info']['min_site_meter_power_ac']==-18.8
            assert ('cap_readback',-18.8) in s.state.events
        return await upload(tariff,before_write)
    s.adapter.client._transport.read_config=read_config;s.adapter.upload=checked_upload
    assert await s.adapter.guard()
    assert not s.adapter._forcing_permitted(require_export_limit=True)
    for _ in range(2):
        assert (await s.session.start(120))['active']
        assert s.store.data['baseline']['export_limit']==original_limit
        assert s.state.config['site_info']['min_site_meter_power_ac']==-18.8
        assert await s.session.stop()
        assert s.state.config==original
        assert s.store.data is None and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('native_limit,software_limit,expected', [
    (-14.9,18800,-14.9), (-20,18800,-18.8), (-14.9,None,-14.9), (-1e9,None,-1e9)])
async def test_native_export_limit_is_never_widened_or_invented(setup,native_limit,software_limit,expected):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=software_limit)
    s.state.config['site_info']['min_site_meter_power_ac']=native_limit
    assert (await s.session.start(120))['active']
    assert s.state.config['site_info']['min_site_meter_power_ac']==expected
    if native_limit==expected:
        assert not any(e[0]=='config' and 'site_info.min_site_meter_power_ac' in e[1] for e in s.state.events)
    assert await s.session.stop()
    assert s.state.config['site_info']['min_site_meter_power_ac']==native_limit


INVALID_EXPORT_LIMITS=['missing',None,False,'-1000000000',10,float('nan'),float('inf'),float('-inf')]


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid',INVALID_EXPORT_LIMITS)
async def test_invalid_native_export_evidence_denies_admission_before_commands(setup,invalid):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=18800)
    info=s.state.config['site_info']
    if invalid=='missing':info.pop('min_site_meter_power_ac')
    else:info['min_site_meter_power_ac']=invalid
    assert not await s.adapter.guard()
    with pytest.raises(s.m.NativeMaxChargeError,match='policy denied'):
        await s.session.start(120)
    assert s.state.events==[] and s.store.data is None


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid',INVALID_EXPORT_LIMITS)
async def test_capture_revalidates_its_own_export_limit_before_journaling(setup,invalid):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=18800)
    s.state.config['site_info']['min_site_meter_power_ac']=-18.8
    read=s.adapter.client.get_snapshot
    count=0
    async def capture_corruption():
        nonlocal count
        count+=1
        snapshot=await read()
        if count==2:  # start's admission succeeds; only capture returns corrupt evidence.
            info=snapshot.raw['config']['site_info']
            if invalid=='missing':info.pop('min_site_meter_power_ac')
            else:info['min_site_meter_power_ac']=invalid
        return snapshot
    s.adapter.client.get_snapshot=capture_corruption
    with pytest.raises(s.m.NativeMaxChargeError,match='export.*baseline'):
        await s.session.start(120)
    assert s.state.events==[] and s.store.data is None
    assert not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('response',['rejected','timeout'])
async def test_unset_export_limit_failed_acquisition_never_submits_forcing(setup,response):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=18800)
    s.state.config['site_info']['min_site_meter_power_ac']=-1e9
    write=s.adapter.client._transport.write_config
    async def fail_cap(din,updates,**kwargs):
        if updates.get('site_info.min_site_meter_power_ac')==-18.8:
            if response=='timeout':
                await write(din,updates,**kwargs)  # The timed-out write may have arrived.
                raise TimeoutError()
            return False
        return await write(din,updates,**kwargs)
    s.adapter.client._transport.write_config=fail_cap
    with pytest.raises((s.m.NativeMaxChargeError,TimeoutError)):
        await s.session.start(120)
    assert not any(e[0]=='tariff' and e[1].get('code')=='UNIQUE_FORCE' for e in s.state.events)
    assert s.state.config['site_info']['min_site_meter_power_ac']==-1e9
    assert not s.session.pending


@pytest.mark.asyncio
async def test_unset_export_limit_lost_before_tariff_submission_denies_forcing(setup):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=18800)
    s.state.config['site_info']['min_site_meter_power_ac']=-1e9
    upload=s.adapter.upload
    async def remove_cap(tariff,before_write):
        if tariff.get('code')=='UNIQUE_FORCE':
            s.state.config['site_info']['min_site_meter_power_ac']=-1e9
        return await upload(tariff,before_write)
    s.adapter.upload=remove_cap
    with pytest.raises(s.m.NativeMaxChargeError):await s.session.start(120)
    assert not any(e[0]=='tariff' and e[1].get('code')=='UNIQUE_FORCE' for e in s.state.events)
    assert not s.session.pending


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid',INVALID_EXPORT_LIMITS)
async def test_invalid_export_restore_readback_retains_claim_until_retry(setup,invalid):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=18800)
    s.state.config['site_info']['min_site_meter_power_ac']=-20
    await s.session.start(120)
    restore=s.adapter.restore_limits
    async def corrupted_readback(*args,**kwargs):
        read=s.adapter.client._transport.read_config
        async def read_config(din):
            config=await read(din)
            if invalid=='missing':config['site_info'].pop('min_site_meter_power_ac')
            else:config['site_info']['min_site_meter_power_ac']=invalid
            return config
        s.adapter.client._transport.read_config=read_config
        try:return await restore(*args,**kwargs)
        finally:s.adapter.client._transport.read_config=read
    s.adapter.restore_limits=corrupted_readback
    with pytest.raises(s.m.NativeMaxChargeError,match='site limit restore'):
        await s.session.stop()
    await s.session._cancel_watch()
    assert s.store.data['phase']=='settling' and s.budget.native_max_claim('site')
    assert s.state.config['site_info']['min_site_meter_power_ac']==-18.8
    s.adapter.restore_limits=restore
    assert await s.session.stop()
    assert s.state.config['site_info']['min_site_meter_power_ac']==-20
    assert s.store.data is None and not s.budget.native_max_claim('site')


@pytest.mark.asyncio
@pytest.mark.parametrize('field',['export_limit','force_export_limit'])
@pytest.mark.parametrize('invalid',[None,float('-inf'),'missing'])
async def test_invalid_saved_export_limit_never_becomes_a_restore_write(setup,field,invalid):
    s=setup;s.adapter.direction='discharge'
    s.settings.update(optimization_max_discharge_w=20000,optimization_max_grid_export_w=18800)
    s.state.config['site_info']['min_site_meter_power_ac']=-20
    await s.session.start(120)
    if invalid=='missing':s.session.record['baseline'].pop(field)
    else:s.session.record['baseline'][field]=invalid
    await s.session._save()
    with pytest.raises(s.m.NativeMaxChargeError,match='site limit restore'):
        await s.session.stop()
    await s.session._cancel_watch()
    assert s.store.data['phase']=='settling' and s.budget.native_max_claim('site')
    assert s.state.config['site_info']['min_site_meter_power_ac']==-18.8
    s.session.record['baseline'].update(export_limit=-20,force_export_limit=-18.8)
    assert await s.session.stop()


@pytest.mark.asyncio
async def test_guard_uses_successful_retry_acquisition_time_not_first_failed_read(setup):
    s = setup
    get_snapshot = s.adapter.client.get_snapshot
    async def internally_retried_snapshot():
        # A failed read consumed six seconds; the actual returned sample is new.
        s.state.at += 6
        snap = await get_snapshot()
        snap.observed_monotonic = s.state.at
        s.state.at += 1
        return snap
    s.adapter.client.get_snapshot = internally_retried_snapshot
    assert await s.adapter.guard()
    assert s.adapter._observed_at == s.state.at - 1
    assert not s.state.events


@pytest.mark.asyncio
async def test_guard_refreshes_once_after_slow_read_without_accepting_stale_sample(setup):
    s = setup
    get_snapshot = s.adapter.client.get_snapshot
    reads = 0
    async def slow_then_fresh():
        nonlocal reads
        reads += 1
        snap = await get_snapshot()
        if reads == 1: s.state.at += 6
        return snap
    s.adapter.client.get_snapshot = slow_then_fresh
    assert await s.adapter.guard()
    assert reads == 2
    assert not s.state.events


@pytest.mark.asyncio
async def test_native_config_read_refreshes_admission_before_submission(setup):
    s = setup
    original = s.adapter.client._transport.write_config
    async def delayed_config_read(*args, **kwargs):
        s.state.at += 6
        return await original(*args, **kwargs)
    s.adapter.client._transport.write_config = delayed_config_read
    assert (await s.session.start(120))['active']
    assert await s.session.stop()
    assert (s.state.config, s.state.tariff) == s.original


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['soc_full', 'grid_disconnected', 'policy_revoked'])
async def test_config_pre_submit_refresh_cannot_reuse_old_admission(setup, change):
    s = setup
    original = s.adapter.client._transport.write_config
    async def change_after_config_read(*args, **kwargs):
        s.state.at += 6
        if change == 'soc_full': s.state.soc = 100
        elif change == 'grid_disconnected': s.state.grid = 'SystemIslandedActive'
        else: s.state.policy = False
        return await original(*args, **kwargs)
    s.adapter.client._transport.write_config = change_after_config_read
    with pytest.raises(s.m.NativeMaxChargeError): await s.session.start(120)
    assert not any(kind == 'config' for kind, _ in s.state.events)


@pytest.mark.asyncio
@pytest.mark.parametrize('elapsed,expected', [(5, True), (5.001, False)])
async def test_final_config_submission_does_not_extend_freshness_through_storage(setup, elapsed, expected):
    s = setup
    assert await s.adapter.guard()
    baseline = await s.adapter.capture()
    async def authorize(config=None):
        assert await s.adapter.guard(native_config=config)
        return lambda: None
    async def store(*_): s.state.at += elapsed
    if expected:
        assert await s.adapter._write_config('autonomous', 100, s.adapter._owned_before(baseline, authorize), baseline, store)
    else:
        with pytest.raises(s.m.NativeMaxChargeError):
            await s.adapter._write_config('autonomous', 100, s.adapter._owned_before(baseline, authorize), baseline, store)
        assert not any(kind == 'config' for kind, _ in s.state.events)


@pytest.mark.asyncio
async def test_real_hash_checked_writer_refreshes_dcq_after_slow_config_read(setup, monkeypatch):
    import json
    from test_powerwall_v1r_teslemetry_parity import (
        _bare_client, _transport_without_key, _dcq_snapshot_reply,
        client_mod, transport_mod, transport_pb2,
    )
    s = setup
    client = _bare_client()
    transport = _transport_without_key()
    client._transport = transport
    monkeypatch.setattr(client_mod, 'time', SimpleNamespace(monotonic=lambda:s.state.at))
    posts = []
    async def post(payload, din, **kwargs):
        request = transport_pb2.MessageEnvelope.FromString(payload)
        if not request.HasField('filestore'):
            return _dcq_snapshot_reply()
        reply = transport_pb2.MessageEnvelope()
        if request.filestore.HasField('read_file_request'):
            s.state.at += 6
            reply.filestore.read_file_response.file.blob = json.dumps(s.state.config).encode()
            reply.filestore.read_file_response.hash = b'current-config-hash'
        else:
            update = request.filestore.update_file_request
            assert update.hash == b'current-config-hash'
            await kwargs['before_submit'](s.state.at - 2)
            kwargs['before_send']()
            # Admission used the observed original, never the proposed edit.
            assert s.adapter._snapshot.raw['config']['default_real_mode'] == 'self_consumption'
            assert s.adapter._snapshot.raw['config']['site_info']['backup_reserve_percent'] == 5
            s.state.config = json.loads(update.file.blob)
            posts.append(s.state.config)
            reply.filestore.update_file_response.SetInParent()
        return transport_mod.TEDAPIResponse(True, reply.SerializeToString())
    transport.post_v1r = post
    s.adapter.client = client
    baseline = {'mode':'self_consumption','reserve':5,'tariff':deepcopy(s.state.tariff),
                'forcing_tariff':deepcopy(s.adapter.forcing_tariff)}
    async def authorize(config=None):
        assert await s.adapter.guard(native_config=config)
        return lambda: None
    async def store(*_): pass
    assert await s.adapter._write_config('autonomous',100,
        s.adapter._owned_before(baseline, authorize),baseline,store)
    assert len(posts) == 1 and posts[0]['site_info']['backup_reserve_percent'] == 100


@pytest.mark.asyncio
@pytest.mark.parametrize('planning', [False, True], ids=['manual_max', 'optimizer'])
@pytest.mark.parametrize('initially_disabled', [False, True])
async def test_native_omission_admits_and_restores_owned_grid_setting(setup, planning, initially_disabled):
    from test_powerwall_grid_permission_encoding import normalization
    s = setup
    field = 'disallow_charge_from_grid_with_solar_installed'
    s.state.config.update(battery_blocks=[{}], meters=[{}], strategy={})
    if initially_disabled:
        s.state.config['site_info'][field] = True
    else:
        s.state.config['site_info'].pop(field)
    original = deepcopy(s.state.config), deepcopy(s.state.tariff)
    client = s.adapter.client
    client.native_grid_charging_reading = lambda config: normalization.native_grid_charging_reading(config)
    write = client._transport.write_config
    async def sparse_write(din, updates, **kwargs):
        result = await write(din, updates, **kwargs)
        if result and s.state.config['site_info'].get(field) is False:
            s.state.config['site_info'].pop(field)
        return result
    client._transport.write_config = sparse_write
    s.adapter.planning_request = planning
    s.settings['powerwall_native_capacity_w'] = 14700
    try:
        if initially_disabled and not planning:
            with pytest.raises(s.m.NativeMaxChargeError):
                await s.session.start(120)
            assert s.state.events == []
        else:
            assert (await s.session.start(120))['active']
            assert field not in s.state.config['site_info']
            assert await s.session.stop()
            assert (s.state.config,s.state.tariff) == original
            assert not s.session.pending and s.store.data is None
    finally:
        await s.session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('planning',[False,True])
@pytest.mark.parametrize('boundary',['tariff','local'])
async def test_native_omission_does_not_hide_explicit_unknown_permission_before_write(setup,planning,boundary):
    from test_powerwall_grid_permission_encoding import normalization
    s = setup
    s.state.config.update(battery_blocks=[{}],meters=[{}],strategy={})
    s.state.config['site_info'].pop('disallow_charge_from_grid_with_solar_installed')
    original = deepcopy(s.state.config), deepcopy(s.state.tariff)
    field = 'disallow_charge_from_grid_with_solar_installed'
    s.adapter.client.native_grid_charging_reading = lambda config: normalization.native_grid_charging_reading(config)
    s.adapter.planning_request = planning
    s.settings['powerwall_native_capacity_w'] = 14700
    assert await s.adapter.guard()
    if boundary == 'local':
        # Tariff admission happens first; make permission invalid before local forcing.
        s.state.before_validate = lambda: s.state.config['site_info'].update({field:None})
    else:
        upload = s.adapter.upload
        async def changed_permission(tariff,before_write):
            if tariff.get('code') == 'UNIQUE_FORCE':
                s.state.config['site_info'][field] = None
            return await upload(tariff,before_write)
        s.adapter.upload = changed_permission
    with pytest.raises(s.m.NativeMaxChargeError):
        await s.session.start(120)
    assert not any(kind in ('config','kick') for kind,_ in s.state.events)
    if boundary == 'tariff':
        assert not any(kind == 'tariff' and value.get('code') == 'UNIQUE_FORCE' for kind,value in s.state.events)
    assert s.state.config['site_info'][field] is None
    s.state.config['site_info'].pop(field)  # The external invalid value is preserved.
    assert (s.state.config,s.state.tariff) == original
    assert not s.session.pending and s.store.data is None


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['exception', 'timeout', 'policy_changed'])
async def test_explicit_charge_reconciliation_failure_never_bypasses_current_policy(setup, failure):
    s = setup
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 72000},
        {}, lambda: True,
    )
    offered = []

    async def reconcile(site):
        offered.append(site)
        if failure == 'policy_changed':
            s.state.policy = False
        elif failure == 'timeout':
            await asyncio.Event().wait()
        else:
            raise OSError('provider unavailable')

    s.adapter.reconcile_managed = reconcile
    s.adapter.reconcile_timeout = .01
    try:
        if failure == 'policy_changed':
            with pytest.raises(s.m.NativeMaxChargeError, match='policy denied'):
                await s.session.start(120)
            assert not s.state.events and not s.session.pending
        else:
            # A read failure leaves the reservation intact. Independently
            # verified native site limits can still admit battery coexistence.
            assert (await s.session.start(120))['active']
        assert offered == ['site']
        assert 'VIN' in s.budget.managed
    finally:
        if s.session.pending:
            s.state.policy = True
            await s.session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['discharge', 'foreign_site', 'no_records', 'no_authority'])
async def test_explicit_admission_does_not_read_ineligible_managed_records(setup, case):
    s = setup
    if case != 'no_records':
        await s.budget.admit_managed(
            'VIN', {'site': 'elsewhere' if case == 'foreign_site' else 'site',
                    'identity': 'provider:car', 'reserved_w': 4600},
            {}, lambda: True,
        )
    if case == 'discharge':
        s.adapter.direction = 'discharge'
    if case == 'no_authority':
        s.state.policy = False
    offered = []

    async def reconcile(site):
        offered.append(site)

    s.adapter.reconcile_managed = reconcile
    await s.adapter.prepare_admission()
    assert offered == []


@pytest.mark.asyncio
async def test_unconfirmed_restore_logs_the_blocking_step_once_per_cause(setup, caplog):
    """Ticket #217: a stuck restore must say which step the gateway has not confirmed."""
    import logging
    s = setup
    cloud_export_fallback(s, 'pv_only')
    read = s.adapter.read_export_rule
    caplog.set_level(logging.DEBUG)
    try:
        await s.session.start(120)
        async def unavailable(): return None
        s.adapter.read_export_rule = unavailable
        for _ in range(2):
            with pytest.raises(s.m.NativeMaxChargeError):
                await s.session.stop()
        blocked = [r for r in caplog.records if 'Native Max restore not confirmed' in r.getMessage()]
        assert blocked, caplog.text
        warnings = [r for r in blocked if r.levelno == logging.WARNING]
        # A repeated identical cause is demoted so paced retries do not flood the log.
        assert len(warnings) == 1
        assert any(r.levelno == logging.DEBUG for r in blocked)
        s.adapter.read_export_rule = read
        caplog.clear()
        assert await s.session.stop()
        assert 'Native Max restore completed' in caplog.text
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_cloud_outage_cannot_strand_discharge_that_never_changed_export(setup):
    """Ticket #217: original export rule was already battery_ok.

    The native discharge owned no export change, so a cloud export readback
    outage must not keep the finished session's cleanup pending forever.
    """
    s = setup
    cloud_export_fallback(s, 'battery_ok')
    try:
        await s.session.start(120)
        assert not [e for e in s.state.events if e[0] == 'cloud_export']
        async def unavailable(): return None
        s.adapter.read_export_rule = unavailable
        assert await s.session.stop()
        assert not s.session.pending
        assert not s.budget.native_max_claim('site')
        assert s.state.tariff == s.original[1]
        assert s.state.cloud_export_rule == 'battery_ok'
        assert not [e for e in s.state.events if e[0] == 'cloud_export']
    finally:
        await s.session._cancel_watch()


@pytest.mark.asyncio
async def test_no_limit_site_lets_native_max_run_with_managed_ev(setup):
    """Ticket #223: gateway reports no import limit and PowerSync has none.

    The owner manages imports, so a Smart Schedule EV session must not block
    native Max charging (previously ``managed_ev_ownership_present``).
    """
    s = setup
    s.state.config['site_info']['max_site_meter_power_ac'] = 1e9  # Tesla "unset"
    s.settings['optimization_max_grid_import_w'] = None  # blank = no software cap
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 11000},
        {}, lambda: True,
    )
    assert await s.adapter.guard()
    assert s.adapter.guard_denial_reason is None
    assert s.adapter.ev_coexistence is True
    status = await s.session.start(120)
    try:
        assert status['active']
        assert s.budget.native_max_claim('site')['ev_coexistence'] is True
    finally:
        await s.session.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('variant', ['software_cap', 'missing_key', 'stale_config', 'discharge'])
async def test_no_limit_coexistence_still_needs_fresh_explicit_no_cap_evidence(setup, variant):
    s = setup
    s.state.config['site_info']['max_site_meter_power_ac'] = 1e9
    s.settings['optimization_max_grid_import_w'] = None
    if variant == 'software_cap':
        # A PowerSync cap that Tesla's full-rate charge cannot enforce.
        s.settings['optimization_max_grid_import_w'] = 30000
    elif variant == 'missing_key':
        del s.state.config['site_info']['max_site_meter_power_ac']
    elif variant == 'stale_config':
        original = s.adapter.client.get_snapshot

        async def stale_snapshot():
            snapshot = await original()
            snapshot.config_observed_monotonic = s.state.at - 6
            return snapshot

        s.adapter.client.get_snapshot = stale_snapshot
    else:
        s.adapter.direction = 'discharge'
        s.state.config['site_info']['min_site_meter_power_ac'] = -1e9
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 11000},
        {}, lambda: True,
    )
    await s.adapter.guard()
    assert s.adapter.ev_coexistence is False
    assert not s.state.events


@pytest.mark.asyncio
async def test_slow_watch_read_keeps_free_window_charge_with_managed_ev(setup):
    """Ticket #228: a slow gateway read must not end an active charge.

    On a no-limit site a managed EV can coexist with native charging. When
    one recurring guard read took longer than five seconds, the live-data-only
    refresh replaced the snapshot with one carrying no config provenance. The
    coexistence proof failed, the watch loop restored self-consumption and the
    cars drained the Powerwall during free import. One fresh full read must
    renew the proof; consistently stale evidence still fails closed.
    """
    s = setup
    s.state.config['site_info']['max_site_meter_power_ac'] = 1e9
    s.settings['optimization_max_grid_import_w'] = None
    await s.budget.admit_managed(
        'VIN', {'site': 'site', 'identity': 'provider:car', 'reserved_w': 11000},
        {}, lambda: True,
    )
    status = await s.session.start(120)
    try:
        assert status['active']
        await s.session._cancel_watch()
        original = s.adapter.client.get_snapshot
        slow = {'reads': 1}

        async def slow_snapshot():
            snapshot = await original()
            if slow['reads']:
                slow['reads'] -= 1
                s.state.at += 6  # The gateway answered six seconds later.
            return snapshot

        async def live_data_only(config):
            snapshot = await original()
            snapshot.raw = {'config': deepcopy(config)}
            snapshot.config_observed_monotonic = None
            return snapshot

        s.adapter.client.get_snapshot = slow_snapshot
        s.adapter.client.get_control_snapshot = live_data_only
        events = deepcopy(s.state.events)
        assert await s.adapter.guard() is True
        assert s.adapter.guard_denial_reason is None
        assert s.adapter.ev_coexistence is True
        assert s.state.events == events  # Read-only renewal.

        # Evidence that stays stale after the fresh read still fails closed.
        async def always_stale():
            snapshot = await original()
            snapshot.config_observed_monotonic = s.state.at - 6
            return snapshot

        s.adapter.client.get_snapshot = always_stale
        assert not await s.adapter.guard()
        assert s.adapter.guard_denial_reason == 'managed_ev_ownership_present'
    finally:
        s.adapter.client.get_snapshot = original
        await s.session.stop()


@pytest.mark.asyncio
async def test_leftover_powersync_force_tariff_is_replaced_not_waited_on(setup):
    """Ticket 244: an earlier PowerSync force tariff left on the Powerwall made
    cleanup wait forever without sending anything. It is this integration's
    own temporary tariff, so cleanup replaces it with the normal tariff."""
    s = setup
    recovered, old_normal = await live_amber_recovery(s)
    s.state.upload_ok = False
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        await recovered._cancel_watch()
        leftover = {'code': 'DISCHARGE_FORCE_earlier', 'name': 'PowerSync force discharge'}
        s.state.tariff = deepcopy(leftover)
        s.adapter.restorable = lambda t: isinstance(t, dict) and t.get('code') in {'REAL', 'POWER_SYNC:AMBER'}
        s.adapter.powersync_force_tariff = lambda t: isinstance(t, dict) and 'FORCE' in str(t.get('code'))
        fresh = {**old_normal, 'name': 'Current prices'}
        async def source(): return deepcopy(fresh), lambda: True
        s.adapter.normal_tariff_source = source
        s.state.upload_ok = True
        s.state.events.clear()
        assert await recovered.recover()
        assert [v for k, v in s.state.events if k == 'tariff'] == [fresh]
        assert s.store.data is None and not s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_leftover_force_tariff_replaced_when_baseline_restore_has_no_normal_revision(setup):
    """Ticket 244 variant: an uncertain snapshot baseline restore journals no
    normal tariff revision. A leftover PowerSync force tariff must still be
    replaced with the live normal tariff instead of waiting forever."""
    s = setup
    recovered, fresh = await live_amber_recovery(s)
    s.store.data['tariff_intent'] = 'baseline'
    s.store.data.pop('normal_tariff', None)
    s.state.tariff = {'code': 'DISCHARGE_FORCE_earlier', 'name': 'PowerSync force discharge'}
    s.adapter.powersync_force_tariff = lambda t: isinstance(t, dict) and 'FORCE' in str(t.get('code'))
    s.state.events.clear()
    try:
        assert await recovered.recover()
        assert [v for k, v in s.state.events if k == 'tariff'] == [fresh]
        assert s.store.data is None and not s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_foreign_tariff_still_blocks_baseline_restore_without_normal_revision(setup):
    """The ticket 244 relaxation is limited to PowerSync's own force tariffs."""
    s = setup
    recovered, _ = await live_amber_recovery(s)
    s.store.data['tariff_intent'] = 'baseline'
    s.store.data.pop('normal_tariff', None)
    s.state.tariff = {'code': 'OTHER_VENDOR', 'name': 'Someone else'}
    s.adapter.powersync_force_tariff = lambda t: isinstance(t, dict) and 'FORCE' in str(t.get('code'))
    s.state.events.clear()
    try:
        with pytest.raises(s.m.NativeMaxChargeError): await recovered.recover()
        assert [v for k, v in s.state.events if k == 'tariff'] == []
        assert s.store.data['tariff_intent'] == 'baseline'
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
@pytest.mark.parametrize('later_rule, allowed', [('battery_ok', True), ('pv_only', True), (None, False), ('invalid', False)])
async def test_slow_gateway_refresh_cannot_expire_valid_cloud_export_proof(setup, later_rule, allowed):
    """Ticket #236: a slow DCQ refresh after the cloud read must not deny export."""
    s = setup
    cloud_export_fallback(s, 'battery_ok')
    client = s.adapter.client
    plain_snapshot = type(client).get_snapshot
    async def slow_snapshot(self):
        snapshot = await plain_snapshot(self)
        s.state.at += 4.0
        return snapshot
    async def elapse(seconds):
        # Concurrent awaits overlap: the clock ends at the slowest finish.
        start = s.state.at
        await asyncio.sleep(0)
        s.state.at = max(s.state.at, start + seconds)
    async def cloud_read():
        s.state.cloud_reads += 1
        rule = s.state.cloud_export_rule
        await elapse(2.0)
        return rule
    async def slow_refresh(config):
        if s.state.cloud_reads == 1:
            s.state.cloud_export_rule = later_rule
        await elapse(4.0)
        return await plain_snapshot(client)
    type(client).get_snapshot = slow_snapshot
    client.get_control_snapshot = slow_refresh
    s.adapter.read_export_rule = cloud_read
    try:
        assert await s.adapter.guard() is allowed
        assert (s.adapter.guard_denial_reason is None) is allowed
        assert s.state.cloud_reads == 2
    finally:
        type(client).get_snapshot = plain_snapshot
    assert not s.state.events


@pytest.mark.asyncio
@pytest.mark.parametrize('leftover', ['own_forcing', 'earlier_powersync_force'])
async def test_snapshot_restore_retries_uncertain_baseline_while_force_tariff_remains(setup, leftover):
    """Ticket 236: a snapshot (non-Amber) baseline restore was accepted but
    never read back during a Tesla outage, and the site still shows a
    PowerSync force tariff. That proves the baseline did not land, so cleanup
    must resubmit it instead of waiting forever with new control blocked."""
    s = setup
    await s.session.start(120)
    s.state.upload_ok = False
    with pytest.raises(s.m.NativeMaxChargeError):
        await s.session.stop()
    await s.session._cancel_watch()
    assert s.store.data['tariff_intent'] == 'baseline'
    if leftover == 'own_forcing':
        assert s.state.tariff == s.store.data['baseline']['forcing_tariff']
    else:
        s.state.tariff = {'code': 'CHARGE_FORCE_earlier', 'name': 'PowerSync force charge'}
        s.adapter.powersync_force_tariff = lambda t: isinstance(t, dict) and 'FORCE' in str(t.get('code'))
    s.state.upload_ok = True
    s.state.events.clear()
    recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at, monotonic=lambda: s.state.at)
    try:
        assert await recovered.recover()
        assert [v for k, v in s.state.events if k == 'tariff'] == [s.original[1]]
        assert s.state.tariff == s.original[1]
        assert s.store.data is None and not s.budget.native_max_claim('site')
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_snapshot_restore_releases_uncertain_baseline_after_owner_rate_plan(setup):
    """The owner replaced the rate plan while the snapshot restore was
    uncertain; that plan already ended forcing and must not be overwritten."""
    s = setup
    await s.session.start(120)
    s.state.upload_ok = False
    with pytest.raises(s.m.NativeMaxChargeError):
        await s.session.stop()
    await s.session._cancel_watch()
    owner = {'code': 'REAL', 'name': 'Owner plan', 'energy_charges': {'x': 1}}
    s.state.tariff = deepcopy(owner)
    s.state.upload_ok = True
    s.state.events.clear()
    recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at, monotonic=lambda: s.state.at)
    try:
        assert await recovered.recover()
        assert [v for k, v in s.state.events if k == 'tariff'] == []
        assert s.state.tariff == owner
        assert s.store.data is None
    finally:
        await recovered._cancel_watch()


@pytest.mark.asyncio
async def test_snapshot_restore_foreign_temporary_tariff_still_blocks_uncertain_baseline(setup):
    s = setup
    await s.session.start(120)
    s.state.upload_ok = False
    with pytest.raises(s.m.NativeMaxChargeError):
        await s.session.stop()
    await s.session._cancel_watch()
    s.state.tariff = {'code': 'OTHER_VENDOR_TEMP'}
    s.state.upload_ok = True
    s.state.events.clear()
    recovered = type(s.session)(s.adapter, s.store, clock=lambda: s.state.at, monotonic=lambda: s.state.at)
    try:
        with pytest.raises(s.m.NativeMaxChargeError):
            await recovered.recover()
        assert [v for k, v in s.state.events if k == 'tariff'] == []
        assert s.store.data['tariff_intent'] == 'baseline'
    finally:
        await recovered._cancel_watch()
