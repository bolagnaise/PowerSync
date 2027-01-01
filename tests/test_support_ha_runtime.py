"""Execute the real HA adapter with controlled lifecycle, registry and storage."""
from __future__ import annotations

import ast
import asyncio
import copy
from contextlib import suppress
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
import pytest

from test_support_contract import ROOT, NAME, p, c, s, h, frame


class MemoryStore:
    def __init__(self, *args, **kwargs): self.value = {}
    async def async_load(self): return copy.deepcopy(self.value)
    async def async_save(self, value): self.value = copy.deepcopy(value)
    async def async_remove(self): self.value = {}


def adapter():
    source = ast.parse((ROOT / 'ha.py').read_text())
    nodes = [node for node in source.body if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef))]
    class View: pass
    ns = {'__package__': NAME, '__file__':str(ROOT/'ha.py'), 'asyncio':asyncio,'suppress':suppress,'datetime':datetime,'timezone':timezone,
        'json':json,'math':math,'time':time,'Path':Path,'web':web,'HomeAssistantView':View,'Store':MemoryStore,
        'snapshot':c.snapshot,'select':c.select,'action_event':c.action_event,'Recorder':h.Recorder,'Session':s.Session,
        'BROKER':p.BROKER,'CATEGORIES':p.CATEGORIES,'MAX_RESULT':p.MAX_RESULT,'ROLES':p.ROLES,'SupportError':p.SupportError,
        'digest':p.digest,'encode':p.encode,'reference':p.reference,'number':p.number,'DATA':'power_sync_support','CONTRACT_DIGEST':p.CONTRACT_DIGEST}
    from collections import deque
    ns['deque'] = deque
    ns['ADMIN_DATA'] = 'power_sync_support_admin'
    ns['setup_admin_access'] = lambda hass: None
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(ROOT/'ha.py'),'exec'),ns)
    return ns


@pytest.fixture
def runtime(monkeypatch):
    registry = SimpleNamespace(entities={})
    helper = ModuleType('homeassistant.helpers'); er=ModuleType('homeassistant.helpers.entity_registry');er.async_get=lambda hass:registry;helper.entity_registry=er
    monkeypatch.setitem(sys.modules,'homeassistant.helpers',helper)
    monkeypatch.setitem(sys.modules,'homeassistant.helpers.entity_registry',er)
    notifications=ModuleType('homeassistant.components.persistent_notification');notifications.async_create=lambda *a,**k:None;notifications.async_dismiss=lambda *a,**k:None
    components=ModuleType('homeassistant.components');components.persistent_notification=notifications
    monkeypatch.setitem(sys.modules,'homeassistant.components',components)
    monkeypatch.setitem(sys.modules,'homeassistant.components.persistent_notification',notifications)
    namespace=adapter()
    force={'active':True,'type':'charge','expires_at':datetime(2000,1,1,tzinfo=timezone.utc),'power_w':250}
    class Optimizer:
        def __init__(self):
            self._optimizer_force_state=force
            self._config=SimpleNamespace(allow_grid_charge=False)
            self._current_schedule=SimpleNamespace(actions=[SimpleNamespace(timestamp=datetime.now(timezone.utc),action='charge',power_w=500,reason='CANARY_SECRET')])
            self._enabled=True;self._last_update_time=datetime.now(timezone.utc)
        def get_api_data(self): raise AssertionError('impure formatter must not execute')
        def _get_active_force_state(self): self._optimizer_force_state.clear();raise AssertionError('impure getter')
        async def async_request_refresh(self): raise AssertionError('device refresh forbidden')
    states={}
    unsubscribed=[]
    def listen(name, callback): return lambda:unsubscribed.append(name)
    hass=SimpleNamespace(data={'power_sync':{'entry-one':{'optimization_coordinator':Optimizer()}}},states=SimpleNamespace(get=states.get),
        services=SimpleNamespace(async_call=AsyncMock(side_effect=AssertionError('service call forbidden'))),bus=SimpleNamespace(async_listen=listen),
        async_create_task=asyncio.create_task,
        async_create_background_task=lambda coro, name: asyncio.create_task(coro, name=name),
        http=SimpleNamespace(register_view=lambda view:None),
        async_add_executor_job=AsyncMock(side_effect=lambda func,*args:func(*args)))
    entry=SimpleNamespace(entry_id='entry-one',data={'monitoring_mode':True,'api_key':'CANARY_SECRET'},options={})
    rt=namespace['SupportRuntime'](hass,entry);rt.version='2.12.1657'
    hass.data['power_sync_support']={'entry-one':rt}
    registry.entities['sensor.example_battery']=SimpleNamespace(config_entry_id='entry-one',disabled_by=None,unique_id='entry-one_battery_power',entity_id='sensor.example_battery')
    registry.entities['sensor.other']=SimpleNamespace(config_entry_id='entry-two',disabled_by=None,unique_id='other_grid_power',entity_id='sensor.other')
    states['sensor.example_battery']=SimpleNamespace(state='300',attributes={'unit_of_measurement':'W','token':'CANARY_SECRET'},last_reported=datetime.now(timezone.utc),last_updated=datetime.now(timezone.utc))
    return rt,registry,force,namespace,unsubscribed


def test_real_adapter_does_not_mutate_expired_force_state_or_poll_devices(runtime):
    rt,_,force,_,_=runtime; before=copy.deepcopy(force)
    result=rt.capture()
    assert force==before
    assert result['entities'][0]['value']==300
    assert len(result['entities'])==1,'other entry excluded'
    assert result['optimizer'][0]['state']['monitoring_mode'] is True
    assert result['control_trace'][0]['state']['active'] is True
    assert result['control_trace'][0]['state']['expires_at']==before['expires_at'].timestamp()
    assert 'CANARY_SECRET' not in json.dumps(result)
    rt.hass.services.async_call.assert_not_called()
    c.validate_evidence(result)


def test_native_site_limit_capture_reports_runtime_guard_without_gateway_io(runtime):
    rt, _, _, _, _ = runtime
    local = rt.hass.data['power_sync'][rt.entry.entry_id]
    local['native_site_limits_block_reason'] = lambda: 'self_consumption_active'
    local['native_site_limits_control'] = SimpleNamespace(read=AsyncMock(side_effect=AssertionError('gateway read forbidden')))
    local['pairing_secret'] = 'CANARY_SECRET'
    result = rt.capture()
    assert result['control_trace'][0]['state']['native_site_limit_guard'] == 'self_consumption_active'
    assert 'native_site_limit_guard' not in json.dumps(c.select(result, 'system'))
    assert 'CANARY_SECRET' not in json.dumps(result)
    local['native_site_limits_control'].read.assert_not_called()
    rt.hass.services.async_call.assert_not_called()
    c.validate_evidence(c.select(result, 'control_trace'))
    local['native_site_limits_block_reason'] = lambda: None
    assert rt.capture()['control_trace'][0]['state']['native_site_limit_guard'] == 'allowed'


def test_native_site_limit_capture_does_not_share_unknown_reasons_or_errors(runtime):
    rt, _, _, _, _ = runtime
    local = rt.hass.data['power_sync'][rt.entry.entry_id]
    local['native_site_limits_block_reason'] = lambda: 'CANARY_SECRET'
    assert 'CANARY_SECRET' not in json.dumps(rt.capture())
    def broken():
        raise ValueError('CANARY_SECRET')
    local['native_site_limits_block_reason'] = broken
    assert rt.capture()['control_trace'][0]['state']['native_site_limit_guard'] == 'unavailable'


def test_real_adapter_preserves_power_units_represented_by_string_enums(runtime):
    from enum import StrEnum

    class PowerUnit(StrEnum):
        WATT = 'W'

    rt, _, _, _, _ = runtime
    state = rt.hass.states.get('sensor.example_battery')
    state.attributes['unit_of_measurement'] = PowerUnit.WATT
    result = rt.capture()
    assert result['entities'][0]['value'] == 300
    assert result['entities'][0]['unit'] == 'W'
    assert type(result['entities'][0]['unit']) is str
    assert result['entities'][0]['availability'] == 'available'
    rt.hass.services.async_call.assert_not_called()
    c.validate_evidence(result)


@pytest.mark.asyncio
async def test_mapping_change_closes_permission_and_history_obeys_category_scope(runtime):
    rt,registry,_,_,_=runtime;rt.capture()
    rt.session.begin('owner',p.reference(rt.entry.entry_id+rt.mapping_digest),['history','entities'],time.time()-600,3600)
    rt.recorder.append(rt.frame)
    result=await rt.collect({'category':'history','start':time.time()-600,'end':time.time()})
    assert 'optimizer' not in result['records'][0] and 'system' not in result['records'][0]
    registry.entities['sensor.new']=SimpleNamespace(config_entry_id='entry-one',disabled_by=None,unique_id='entry-one_grid_power',entity_id='sensor.new')
    rt.capture();assert rt.session.key is None and rt.session.reason=='mapping_changed'


@pytest.mark.asyncio
async def test_persistent_recording_does_not_persist_session_or_ha_tokens(runtime):
    rt,_,_,_,_=runtime
    rt.recording=rt.persistent=True;rt.capture();rt.recorder.append(rt.frame)
    rt.session.begin('owner','entry_reference_00001',['entities'],time.time(),3600);rt.session.token='HA_TRANSPORT_CANARY'
    await rt.save();raw=json.dumps(rt.store.value)
    assert 'HA_TRANSPORT_CANARY' not in raw and 'private_key' not in raw and 'public_key' not in raw
    restored=rt.recorder.dump();assert restored and c.restore_frame(restored[0]) is not None


@pytest.mark.asyncio
async def test_offline_revoke_closes_locally_first_and_retains_delete_only_retry(runtime):
    rt,_,_,_,_=runtime
    rt.session.begin('owner','entry_reference_00001',['entities'],time.time(),3600);rt.session.token='HA_TOKEN'
    rt.revocations=[{'session_id':rt.session.id,'revoke_token':'DELETE_ONLY','expires_at':time.time()+3600}]
    async def offline(*args,**kwargs):
        assert rt.session.key is None and rt.session.token is None
        raise OSError('offline')
    rt.request=offline
    await rt.revoke()
    assert rt.session.state=='closed'
    assert rt.error=='stopped_locally_central_confirmation_pending'
    assert rt.store.value['revocations'][0]['revoke_token']=='DELETE_ONLY'
    assert 'HA_TOKEN' not in json.dumps(rt.store.value)


@pytest.mark.asyncio
async def test_restart_restores_recording_but_never_support_access_and_unsubscribes(runtime):
    rt,_,_,_,unsubscribed=runtime
    rt.capture()
    rt.store.value={'recording':True,'persistent':True,'mapping_digest':rt.mapping_digest,'records':[rt.frame,{'token':'CANARY_SECRET'}]}
    await rt.setup()
    assert rt.session.state=='closed' and rt.session.key is None
    assert rt.recording and rt.persistent
    assert rt.recorder.dump(), 'restore really ran'
    assert 'CANARY_SECRET' not in json.dumps(rt.recorder.dump())
    await rt.stop()
    assert rt.task.done()
    assert sorted(unsubscribed)==['power_sync_ev_command','power_sync_optimizer_action']


@pytest.mark.asyncio
async def test_recorder_does_not_block_ha_startup_and_unload_cancels_it(runtime):
    rt, _, _, _, _ = runtime
    startup_tasks = set()
    background_tasks = set()

    def track(coro, name=None, *, tasks):
        task = asyncio.create_task(coro, name=name)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    # HA core tracks ordinary tasks for async_block_till_done; background
    # tasks are excluded from that barrier and cancelled on shutdown.
    rt.hass.async_create_task = lambda coro: track(coro, tasks=startup_tasks)
    rt.hass.async_create_background_task = lambda coro, name: track(coro, name, tasks=background_tasks)
    try:
        await rt.setup()
        await asyncio.sleep(0)
        assert not startup_tasks, 'lifetime recorder must not enter HA startup barrier'
        assert rt.task in background_tasks and not rt.task.done()
        assert rt.ready and rt.session.state == 'closed'
    finally:
        await rt.stop()
    assert rt.task.done()
    assert not background_tasks


def startup_retry_harness(runtime, monkeypatch):
    """Exercise real timeout/cancellation with a gated HA storage read."""
    rt, _, _, ns, _ = runtime
    callbacks, tasks, attempts, views = [], [], [], []
    started = ModuleType('homeassistant.helpers.start')

    def at_started(hass, callback):
        callbacks.append(callback)
        return lambda: callbacks.remove(callback) if callback in callbacks else None

    started.async_at_started = at_started
    monkeypatch.setitem(sys.modules, started.__name__, started)
    original_wait = asyncio.wait_for

    async def short_wait(awaitable, timeout):
        return await original_wait(awaitable, timeout=0.02 if timeout == 5 else 0.1)

    ns['asyncio'] = SimpleNamespace(**{name: getattr(asyncio, name) for name in dir(asyncio)})
    ns['asyncio'].wait_for = short_wait
    real_type = ns['SupportRuntime']

    def construct(hass, entry):
        candidate = real_type(hass, entry)
        attempts.append(candidate)
        if len(attempts) == 1:
            async def busy_storage():
                await asyncio.Event().wait()
            candidate.store.async_load = busy_storage
        return candidate

    def background(coro, name, **kwargs):
        task = asyncio.create_task(coro, name=name)
        tasks.append(task)
        return task

    ns['SupportRuntime'] = construct
    rt.hass.data.pop('power_sync_support')
    rt.hass.async_create_background_task = background
    rt.hass.http.register_view = views.append
    return rt, ns, callbacks, tasks, attempts, views


@pytest.mark.asyncio
async def test_slow_startup_storage_recovers_support_after_ha_started(runtime, monkeypatch):
    rt, ns, callbacks, tasks, attempts, views = startup_retry_harness(runtime, monkeypatch)
    try:
        with pytest.raises(TimeoutError):
            await ns['setup'](rt.hass, rt.entry)
        await asyncio.sleep(0)
        assert callbacks, 'transient startup timeout must schedule recovery'
        assert len(attempts) == 1 and attempts[0].closed
        assert not views, 'partially initialized support must not be exposed'
        assert not rt.hass.data['power_sync_support']
        await callbacks[0](rt.hass)
        await asyncio.sleep(0)
        await asyncio.wait_for(tasks[0], 1)
        recovered = rt.hass.data['power_sync_support'][rt.entry.entry_id]
        assert recovered is attempts[1] and recovered.ready
        assert recovered.session.key is None and recovered.session.state == 'closed'
        assert len(views) == 1
        response = await views[0].get({'hass_user': SimpleNamespace(is_admin=True)})
        assert response.status == 200 and rt.entry.entry_id in response.text
        rt.hass.services.async_call.assert_not_called()
    finally:
        await ns['unload'](rt.hass, rt.entry)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('during_retry', [False, True])
async def test_unload_cancels_pending_support_startup_recovery(runtime, monkeypatch, during_retry):
    rt, ns, callbacks, tasks, attempts, views = startup_retry_harness(runtime, monkeypatch)
    with pytest.raises(TimeoutError):
        await ns['setup'](rt.hass, rt.entry)
    await asyncio.sleep(0)
    assert callbacks, 'timeout must retain one cancellable recovery'
    if during_retry:
        # A second storage read may still be in flight when the entry unloads.
        async def blocked_load(self):
            await asyncio.Event().wait()
        monkeypatch.setattr(MemoryStore, 'async_load', blocked_load)
        await callbacks[0](rt.hass)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    await ns['unload'](rt.hass, rt.entry)
    assert tasks[0].done() and tasks[0].cancelled()
    assert not callbacks and not views
    assert not rt.hass.data['power_sync_support']
    assert all(candidate.closed for candidate in attempts)
    assert not rt.hass.data.get('power_sync_support_pending')


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [TimeoutError, ValueError])
async def test_support_startup_recovery_is_bounded_and_logs_no_secrets(runtime, monkeypatch, caplog, failure):
    rt, ns, callbacks, tasks, attempts, views = startup_retry_harness(runtime, monkeypatch)
    with pytest.raises(TimeoutError):
        await ns['setup'](rt.hass, rt.entry)
    await asyncio.sleep(0)

    async def failed_storage(self):
        raise failure('CANARY_PRIVATE_STORAGE_PATH')

    monkeypatch.setattr(MemoryStore, 'async_load', failed_storage)
    await callbacks[0](rt.hass)
    await asyncio.wait_for(tasks[0], 1)
    assert len(attempts) == 2 and len(tasks) == 1
    assert all(candidate.closed and candidate.session.key is None for candidate in attempts)
    assert not views and not callbacks
    assert not rt.hass.data['power_sync_support']
    assert not rt.hass.data.get('power_sync_support_pending')
    assert failure.__name__ in caplog.text
    assert 'CANARY_PRIVATE_STORAGE_PATH' not in caplog.text


@pytest.mark.asyncio
async def test_non_timeout_support_setup_failure_does_not_retry(runtime):
    rt, _, _, ns, _ = runtime
    rt.hass.data['power_sync_support'].clear()
    ns['SupportRuntime'] = lambda hass, entry: rt
    rt.store.async_load = AsyncMock(side_effect=ValueError('invalid storage'))
    with pytest.raises(ValueError):
        await ns['setup'](rt.hass, rt.entry)
    assert rt.closed and not rt.hass.data['power_sync_support']
    assert not rt.hass.data.get('power_sync_support_pending')


def test_existing_event_observer_filters_entry_and_never_copies_identifiers(runtime):
    rt,_,_,_,_=runtime;rt.recording=True
    data={'entry_id':'entry-other','timestamp':datetime.now(timezone.utc).isoformat(),'command':'stop','success':True,'vehicle_id':'CANARY_VIN'}
    rt.observe(SimpleNamespace(event_type='power_sync_ev_command',data=data));assert not rt.recorder.dump()
    data['entry_id']='entry-one';rt.observe(SimpleNamespace(event_type='power_sync_ev_command',data=data))
    raw=json.dumps(rt.recorder.dump());assert 'CANARY_VIN' not in raw and 'command_result' in raw


@pytest.mark.asyncio
async def test_local_views_are_admin_only_and_not_a_prompt_endpoint(runtime):
    rt,_,_,ns,_=runtime;view=ns['SupportView'](rt.hass)
    class Request(dict):
        def __init__(self,user,body=None): super().__init__(hass_user=user);self.content=SimpleNamespace(read=AsyncMock(side_effect=[json.dumps(body).encode(),b'']))
    assert (await view.get(Request(SimpleNamespace(is_admin=False)))).status==403
    assert (await view.post(Request(SimpleNamespace(is_admin=False),{}))).status==403
    assert (await view.post(Request(SimpleNamespace(is_admin=True,id='owner'),{'entry_id':'entry-one','action':'ask','prompt':'question'}))).status==409
    assert (await view.post(Request(SimpleNamespace(is_admin=True,id='owner'),{'entry_id':'entry-two','action':'bundle'}))).status==409


def test_solve_observation_owns_actual_input_values_and_is_bounded(runtime):
    rt,_,_,_,_=runtime;rt.capture();rt.recording=True
    action=SimpleNamespace(timestamp=datetime.now(timezone.utc),action='charge',power_w=500)
    schedule=SimpleNamespace(actions=[action]);config=SimpleNamespace(backup_reserve=.2,api_key='CANARY')
    result=SimpleNamespace(solver_used='highs',feasible=True,solve_time_s=.1)
    prices=[.25];solar=[2.0];load=[1.0]
    rt.publish_plan(schedule,prices,prices,solar,load,config,result)
    prices[0]=99;action.power_w=999;config.backup_reserve=.9
    rt.drain_plans()
    projection=rt.frame['optimizer'][0]
    assert projection['input_provenance']=='solve_commit'
    assert projection['schedule'][0]['import_price']==.25
    assert projection['schedule'][0]['power_w']==500
    assert 'CANARY' not in json.dumps(rt.recorder.dump())
    for _ in range(10): rt.publish_plan(schedule,prices,prices,solar,load,config,result)
    assert len(rt.pending_plans)==4 and rt.recorder.dropped==6


def test_source_solve_hook_failure_is_expendable_and_disabled_has_no_work():
    from conftest import load_source_node
    source=ROOT.parent/'optimization/coordinator.py'
    function=load_source_node(source,'_run_optimization')
    assignments=[node for node in ast.walk(function) if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='support_observer' for t in node.targets)]
    assert len(assignments)==1
    guard=next(node for node in ast.walk(function) if isinstance(node,ast.If) and isinstance(node.test,ast.Compare) and isinstance(node.test.left,ast.Name) and node.test.left.id=='support_observer')
    program=compile(ast.fix_missing_locations(ast.Module(body=[assignments[0],guard],type_ignores=[])),str(source),'exec')
    for observer in (None,lambda *args:(_ for _ in ()).throw(RuntimeError('recorder failed'))):
        namespace={'self':SimpleNamespace(_support_plan_observer=observer,_config=SimpleNamespace()),'result':SimpleNamespace(schedule=[]),
            'import_prices':[],'export_prices':[],'solar_forecast':[],'load_forecast':[]}
        exec(program,namespace)


@pytest.mark.asyncio
async def test_archive_lost_response_and_restart_preserve_all_delete_only_credentials(runtime):
    rt,_,_,_,_=runtime;rt.capture()
    rt.session.begin('owner','entry_reference_00001',['history','entities'],time.time()-600,3600)
    rt.session.state='active';rt.session.token='READ_TOKEN_CANARY'
    sid=rt.session.id
    rt.archives={'older-session':{'session_id':'older-session','revoke_token':'OLD_DELETE','expires_at':time.time()+600,'shared':True},
        sid:{'session_id':sid,'revoke_token':'NEW_DELETE','expires_at':time.time()+90000,'pending':False,'shared':False}}
    async def lost(path,body=None,**kwargs):
        assert rt.store.value['archives'][sid]['revoke_token']=='NEW_DELETE','persisted before upload'
        assert rt.store.value['archives']['older-session']['revoke_token']=='OLD_DELETE'
        raise OSError('response lost after commit')
    rt.request=lost
    with pytest.raises(OSError): await rt.share_archive('owner',600)
    assert rt.archives[sid]['shared'] is True
    assert 'READ_TOKEN_CANARY' not in json.dumps(rt.store.value)
    await rt.revoke_archive()
    assert all(x['pending'] for x in rt.archives.values())
    assert rt.error=='archive_revocation_pending'
    rt.request=AsyncMock(return_value={'revoked':True,'receipt':[{'event':'archive_revoked_locally'}]})
    await rt.drain_archives()
    assert not rt.archives
    assert rt.store.value['receipt'][0]['event']=='archive_revoked_locally'


@pytest.mark.asyncio
async def test_recorder_import_needs_both_history_and_entities_approval(runtime):
    rt,*_=runtime;rt.capture()
    rt.session.begin('owner','entry_reference_00001',['history'],time.time()-600,3600,include_recorder=True)
    rt.recorder_import=AsyncMock(side_effect=AssertionError('unapproved read'))
    with pytest.raises(p.SupportError,match='category_denied'):
        await rt.collect({'category':'history','source':'ha_recorder','start':time.time()-600,'end':time.time()})
    rt.recorder_import.assert_not_called()


@pytest.mark.asyncio
async def test_confirmation_requires_displayed_descriptor_digest(runtime):
    rt,*_=runtime;rt.descriptor={'actor':'investigator'};rt.policy={'policy_digest':'abc'}
    rt.request=AsyncMock(side_effect=AssertionError('must not send activation'))
    with pytest.raises(p.SupportError,match='invitation_changed'):
        await rt.confirm('owner','older-screen')
    rt.request.assert_not_called()


@pytest.mark.parametrize('state', ['pending', 'active', 'closed'])
def test_customer_status_uses_support_contact_without_changing_authority(runtime, state):
    rt, *_ = runtime
    rt.session.begin('owner', 'entry_reference_00001', ['system'], time.time() - 60, 3600)
    descriptor = {'actor': 'private-operator@example.invalid',
        'ticket': 'discord:12345678901234567', 'reporter': '12345678901234568',
        'phrase': 'MATCHING', 'scope_digest': rt.session.scope_digest, 'policy_digest': 'policy'}
    rt.descriptor = descriptor
    rt.session.descriptor = dict(descriptor)
    # This also represents receipts restored from storage after an upgrade.
    rt.receipt = [{'at': 123, 'event': 'ticket_verified_and_claimed', **descriptor},
        {'at': 124, 'event': 'live_access_closed_locally', 'actor': 'ha'},
        {'at': 125, 'event': 'session_ended', 'actor': 'authority'}]
    before = copy.deepcopy(rt.receipt)
    rt.session.state = state

    status = rt.status()

    assert 'private-operator@example.invalid' not in json.dumps(status)
    assert status['descriptor'] == {**descriptor, 'actor': 'dev@powersync.cc'}
    assert status['access_receipt'] == [{**before[0], 'actor': 'dev@powersync.cc'}, *before[1:]]
    assert rt.receipt == before
    assert rt.session.descriptor == descriptor
    if state != 'closed':
        assert status['invitation'] == {**descriptor, 'actor': 'dev@powersync.cc'}
        assert status['descriptor_digest'] == p.digest(descriptor)
        assert rt.descriptor == descriptor
    # Display copies cannot modify retained audit records or authorization.
    status['access_receipt'][0]['actor'] = 'changed'
    status['descriptor']['actor'] = 'changed'
    assert rt.receipt == before
    assert rt.session.descriptor == descriptor


@pytest.mark.asyncio
async def test_branded_status_still_confirms_exact_operator_descriptor(runtime):
    rt, *_ = runtime
    rt.session.begin('owner', 'entry_reference_00001', ['system'], time.time() - 60, 3600)
    rt.descriptor = {'actor': 'private-operator@example.invalid',
        'ticket': 'discord:12345678901234567', 'reporter': '12345678901234568',
        'phrase': 'MATCHING', 'scope_digest': rt.session.scope_digest, 'policy_digest': 'policy'}
    rt.policy = {'policy_digest': 'policy'}
    rt.request = AsyncMock(return_value={'scope_digest': rt.session.scope_digest})
    status = rt.status()
    assert status['invitation']['actor'] == 'dev@powersync.cc'

    await rt.confirm('owner', status['descriptor_digest'])

    assert rt.session.state == 'active'
    assert rt.session.descriptor['actor'] == 'private-operator@example.invalid'
    packet = rt.request.call_args.args[1]
    signed = json.loads(p.unb64(packet['signed']))
    rt.session.key.public_key().verify(p.unb64(packet['signature']), p.unb64(packet['signed']))
    assert signed['descriptor_digest'] == p.digest(rt.descriptor)


def test_registry_exact_identity_excludes_ev_suffix_collision(runtime):
    rt,registry,*_=runtime
    registry.entities['sensor.ev_battery']=SimpleNamespace(config_entry_id='entry-one',disabled_by=None,unique_id='entry-one_ev_battery_level',entity_id='sensor.ev_battery')
    assert 'battery_level' not in rt.resolve_manifest()


@pytest.mark.asyncio
async def test_recorder_import_is_bounded_and_excludes_changed_identity(runtime, monkeypatch):
    from enum import StrEnum

    class PowerUnit(StrEnum):
        WATT = 'W'

    rt,registry,*_=runtime;rt.capture()
    start=time.time()-600;end=time.time()
    row=registry.entities['sensor.example_battery'];row.created_at=datetime.fromtimestamp(start-100,timezone.utc);row.modified_at=row.created_at
    recorder=ModuleType('homeassistant.components.recorder');history=ModuleType('homeassistant.components.recorder.history')
    calls=[]
    def read(hass,lo,hi,**kwargs):
        calls.append(kwargs)
        return {kwargs['entity_id']:[SimpleNamespace(state='12.5',attributes={'unit_of_measurement':PowerUnit.WATT,'secret':'CANARY'},last_updated=datetime.fromtimestamp(start+1,timezone.utc))]*1500}
    history.state_changes_during_period=read;recorder.get_instance=lambda hass:hass
    monkeypatch.setitem(sys.modules,'homeassistant.components.recorder',recorder)
    monkeypatch.setitem(sys.modules,'homeassistant.components.recorder.history',history)
    result=await rt.recorder_import({'start':start,'end':end})
    assert len(result['records'])<=1000
    assert result['records'] and all(row['value'] == 12.5 and type(row['unit']) is str and row['unit'] == 'W' for row in result['records'])
    assert calls[0]['limit']==1000 and calls[0]['include_start_time_state'] is False
    assert 'CANARY' not in json.dumps(result)
    calls.clear();row.modified_at=datetime.now(timezone.utc)
    result=await rt.recorder_import({'start':start,'end':end})
    assert result['availability']=='unsupported' and calls==[]


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [p.SupportError('support_service_unavailable'), OSError('offline'), asyncio.CancelledError()])
async def test_failed_registration_restores_preparation_without_granting_access(runtime, failure):
    rt, _, _, ns, _ = runtime
    body = {'action': 'start', 'entry_id': rt.entry.entry_id, 'categories': ['entities', 'system'],
            'duration': 3600, 'history_seconds': 0, 'invitation_token': 'synthetic'}
    rt.request = AsyncMock(side_effect=[{'disclosure': 'synthetic', 'policy_digest': 'policy'}, failure])
    if isinstance(failure, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await rt.start('owner', body)
    else:
        view = ns['SupportView'](rt.hass)
        # The actual HTTP adapter uses both mapping access and a streamed body.
        class Request(dict):
            content = SimpleNamespace(read=AsyncMock(side_effect=[json.dumps(body).encode(), b'']))
        response = await view.post(Request(hass_user=SimpleNamespace(is_admin=True, id='owner')))
        assert response.status in {409, 503}
    status = rt.status()
    assert status['state'] == 'closed', 'failed registration must reveal the invitation form again'
    assert status['code'] is None and status['invitation'] is None
    assert rt.session.key is None and rt.session.token is None
    assert rt.transport_task is None
    with pytest.raises(p.SupportError, match='invitation_not_claimed'):
        await rt.confirm('owner', None)
    rt.hass.services.async_call.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(('status', 'error', 'expected'), [
    (403, 'operator_invitation_required', 'support_invitation_expired'),
    (409, 'contract_mismatch', 'support_version_mismatch'),
    (429, 'pilot_capacity', 'support_capacity'),
    (403, 'private broker detail', 'support_service_unavailable'),
    (503, None, 'support_service_unavailable'),
])
async def test_registration_refusal_reports_an_actionable_reason(runtime, monkeypatch, status, error, expected):
    rt, *_ = runtime
    class Response:
        def __init__(self):
            self.status = status
            self.content = SimpleNamespace(read=AsyncMock(side_effect=[json.dumps({'error': error}).encode(), b'']))
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            return None
    session = SimpleNamespace(request=lambda *_args, **_kwargs: Response())
    monkeypatch.setitem(type(rt).request.__globals__, 'async_get_clientsession', lambda _hass: session)
    monkeypatch.setitem(type(rt).request.__globals__, 'ClientTimeout', lambda **_kwargs: None)
    with pytest.raises(p.SupportError, match=f'^{expected}$'):
        await rt.request('/support/v1/register', {})
    with pytest.raises(p.SupportError, match='^support_service_unavailable$'):
        await rt.request('/support/v1/activate', {})


@pytest.mark.asyncio
async def test_registration_can_retry_after_failure_and_still_requires_claim_and_consent(runtime):
    rt, *_ = runtime
    body = {'categories': ['entities', 'system'], 'duration': 3600, 'history_seconds': 0,
            'invitation_token': 'synthetic'}
    policy = {'disclosure': 'synthetic', 'policy_digest': 'policy'}
    rt.request = AsyncMock(side_effect=[policy, OSError('offline'), policy,
        {'token': 'transport', 'code': 'PAIRING', 'live_revoke_token': 'delete-live', 'archive_revoke_token': 'delete-archive'}])
    with pytest.raises(OSError):
        await rt.start('owner', body)
    first_id = rt.session.id
    # Hold the real background transport before any synthetic broker polling.
    waiting = asyncio.Event()
    async def poll(generation):
        await waiting.wait()
    rt.poll_loop = poll
    try:
        await rt.start('owner', body)
        status = rt.status()
        assert rt.session.id != first_id
        assert status['state'] == 'pending' and status['code'] == 'PAIRING'
        assert status['invitation'] is None
        with pytest.raises(p.SupportError, match='invitation_not_claimed'):
            await rt.confirm('owner', None)
        with pytest.raises(p.SupportError, match='session_inactive'):
            rt.session.check()
        assert rt.transport_task is not None
    finally:
        await rt.revoke()


@pytest.mark.asyncio
async def test_old_registration_failure_cannot_close_a_replacement_session(runtime):
    rt, *_ = runtime
    replacement_id = None
    async def request(path, body=None, **kwargs):
        nonlocal replacement_id
        if path.endswith('/policy'):
            return {'disclosure': 'synthetic', 'policy_digest': 'policy'}
        rt.session.begin('other-owner', 'replacement_reference', ['system'], time.time(), 3600)
        replacement_id = rt.session.id
        rt.session.token = 'replacement-transport'
        raise OSError('old request failed')
    rt.request = request
    with pytest.raises(OSError):
        await rt.start('owner', {'categories': ['entities'], 'duration': 3600, 'history_seconds': 0})
    assert rt.session.id == replacement_id and rt.session.state == 'pending'
    assert rt.session.token == 'replacement-transport' and rt.session.key is not None


@pytest.mark.asyncio
async def test_simultaneous_starts_on_two_entries_only_register_one(runtime):
    rt,_,_,ns,_=runtime
    other=ns['SupportRuntime'](rt.hass,SimpleNamespace(entry_id='entry-two',data={},options={}))
    other.version=rt.version;rt.hass.data['power_sync_support']['entry-two']=other
    waiting=0;both=asyncio.Event();register_release=asyncio.Event();registrations=[]
    async def request(path,body=None,**kwargs):
        nonlocal waiting
        if path.endswith('/policy'):
            waiting+=1
            if waiting==2: both.set()
            await both.wait()
            return {'disclosure':'synthetic','policy_digest':'policy'}
        registrations.append(body)
        await register_release.wait()
        raise OSError('synthetic transport stop')
    rt.request=other.request=request
    args={'categories':['entities'],'duration':3600,'history_seconds':0,'invitation_token':'synthetic'}
    tasks=[asyncio.create_task(value.start('owner',args)) for value in (rt,other)]
    await both.wait();await asyncio.sleep(0)
    assert len(registrations)==1
    register_release.set()
    results=await asyncio.gather(*tasks,return_exceptions=True)
    assert any(isinstance(x,p.SupportError) and str(x)=='another_session_active' for x in results)
    for value in (rt,other):value.session.close()


@pytest.mark.asyncio
async def test_disabled_default_diagnostics_do_not_rewrite_storage(runtime):
    rt,*_=runtime;rt.store.async_save=AsyncMock()
    await rt.drain_archives()
    rt.store.async_save.assert_not_called()


@pytest.mark.asyncio
async def test_setup_failure_cleanup_does_not_overwrite_unrestored_history(runtime):
    rt,*_=runtime;rt.recording=rt.persistent=True;rt.store.value={'records':['original']}
    await rt.stop()
    assert rt.store.value['records']==['original']


@pytest.mark.asyncio
async def test_never_shared_archive_slots_do_not_survive_session_close(runtime):
    rt,*_=runtime
    rt.archives={str(i):{'session_id':str(i),'revoke_token':'DELETE','expires_at':time.time()+90000,'shared':False,'pending':False} for i in range(8)}
    rt.request=AsyncMock(side_effect=AssertionError('no remote archive ever existed'))
    await rt.drain_archives()
    assert rt.archives=={}



def test_diagnostic_cleanup_does_not_delay_existing_hardware_unload():
    source=(ROOT.parent/'__init__.py').read_text()
    tree=ast.parse(source)
    node=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='async_unload_entry')
    awaits=sorted((n for n in ast.walk(node) if isinstance(n,ast.Await)),key=lambda n:n.lineno)
    close=next(n for n in ast.walk(node) if isinstance(n,ast.Call) and ast.unparse(n.func)=='support_runtime.session.close')
    assert close.lineno<awaits[0].lineno
    # These restores are the only hardware gates allowed before the shared shutdown:
    # each withholds the unload while its device would be left in a PowerSync mode.
    for gate in ('restore_meter(stop=True)','goodwe_import_hold.shutdown()'):
        assert ast.unparse(awaits[0].value)==gate;awaits=awaits[1:]
    assert ast.unparse(awaits[0].value).startswith('_stop_ev_auto_recovery(')
    assert ast.unparse(awaits[1].value).startswith('_stop_tesla_native_rate(')
    close=next(n for n in ast.walk(node) if isinstance(n,ast.Call) and ast.unparse(n.func)=='support_runtime.session.close')
    assert close.lineno<awaits[0].lineno
    platform=next(n for n in awaits if 'async_unload_platforms' in ast.unparse(n.value))
    diagnostic=next(n for n in awaits if ast.unparse(n.value).startswith('_unload_support('))
    assert diagnostic.lineno>platform.lineno


@pytest.mark.asyncio
@pytest.mark.parametrize('categories,recording,recorded', [
    (['system', 'entities'], False, False),
    (['control_trace'], False, True),
    (['logs'], False, True),
    (['history'], False, False),
    ([], True, True),
])
async def test_tesla_preparation_is_projected_and_scoped_without_device_reads(runtime, categories, recording, recorded):
    rt, _, _, _, _ = runtime
    now = time.time()
    rt.recording = recording
    rt.session.state = 'active'
    rt.session.scope = {'categories': categories, 'ha_recorder': False}
    raw = {'event': 'ev_preparation', 'timestamp': now, 'success': False,
        'reason': 'charge_timestamp_not_advanced', 'binding_result': 'verified',
        'vehicle_state': 'online', 'before_source_time': now - 1,
        'after_source_time': now - 1, 'refresh_started_at': now,
        'input_revision': 'a' * 64, 'vin': 'PRIVATE_VIN', 'exception': 'PRIVATE_ERROR'}
    rt.observe_preparation(raw)
    result = await rt.collect({'category': 'control_trace', 'start': now - 2, 'end': now + 2})
    assert bool(result['records']) is recorded
    if recorded:
        row = result['records'][0]['records'][0]
        assert row['reason'] == 'charge_timestamp_not_advanced'
        assert row['before_source_time'] == now - 1
        assert row['after_source_time'] == now - 1
        assert row['evidence_level'] == 'decision'
        assert row['physical_confirmation'] is False
        assert 'PRIVATE' not in json.dumps(result)
        c.validate_evidence(result)
        assert (await rt.collect({'category': 'logs', 'start': now - 2, 'end': now + 2}))['records']
    rt.hass.services.async_call.assert_not_called()
    rt.session.state = 'closed'
    rt.recording = False
    count = len(rt.recorder.dump())
    rt.observe_preparation(raw)
    assert len(rt.recorder.dump()) == count


@pytest.mark.asyncio
async def test_start_full_day_history_survives_clock_advance(runtime, monkeypatch):
    rt, *_ = runtime
    base = 1_800_000_000.0
    monkeypatch.setattr(time, 'time', lambda: base)
    rt.session.wall = lambda: base + .01
    async def request(path, body=None, **kwargs):
        if path.endswith('/policy'):
            return {'disclosure': 'test', 'policy_digest': 'a' * 64}
        assert path.endswith('/register')
        assert body['scope']['history_start'] == base + .01 - 86400
        raise OSError('registration reached')
    rt.request = request
    with pytest.raises(OSError, match='registration reached'):
        await rt.start('owner', {'categories': ['system'], 'history_seconds': 86400})


@pytest.mark.asyncio
async def test_battery_report_reads_hourly_statistics_only_when_approved(runtime, monkeypatch):
    rt,registry,*_=runtime;rt.capture()
    for key,entity in (('lifetime_battery_charged','sensor.charged'),('daily_battery_charge','sensor.daily_charge'),('daily_battery_discharge','sensor.daily_discharge'),('battery_health','sensor.health'),('battery_level','sensor.level')):
        registry.entities[entity]=SimpleNamespace(config_entry_id='entry-one',disabled_by=None,unique_id=f'entry-one_{key}',entity_id=entity)
    registry.entities['sensor.foreign']=SimpleNamespace(config_entry_id='entry-two',disabled_by=None,unique_id='entry-one_lifetime_battery_discharged',entity_id='sensor.foreign')
    rt.entry.options={'cloud_flow_battery_soc_entity':'sensor.foreign_soc'}
    registry.entities['sensor.foreign_soc']=SimpleNamespace(config_entry_id='entry-two',disabled_by=None,unique_id='foreign_soc',entity_id='sensor.foreign_soc')
    del registry.entities['sensor.level']
    assert 'battery_level' not in rt.resolve_battery_manifest(),'configured external sensors are never part of the battery report'
    registry.entities['sensor.level']=SimpleNamespace(config_entry_id='entry-one',disabled_by=None,unique_id='entry-one_battery_level',entity_id='sensor.level')
    manifest=rt.resolve_battery_manifest()
    assert manifest=={'battery_charged_energy':'sensor.charged','battery_discharged_energy':'sensor.daily_discharge','battery_health':'sensor.health','battery_level':'sensor.level'}
    recorder=ModuleType('homeassistant.components.recorder');statistics=ModuleType('homeassistant.components.recorder.statistics')
    calls=[];start=time.time()-3*86400;end=time.time()
    def during(hass,lo,hi,ids,period,units,types):
        calls.append((lo,hi,set(ids),period,set(types)))
        return {i:[{'start':start+3600,'change':0.5,'mean':97.0,'min':96.5,'max':97.5,'last_reset':'CANARY'}] for i in ids}
    statistics.statistics_during_period=during
    statistics.get_metadata=lambda hass,statistic_ids:{i:(1,{'unit_of_measurement':'%' if i in {'sensor.health','sensor.level'} else 'kWh','name':'CANARY'}) for i in statistic_ids}
    recorder.get_instance=lambda hass:hass
    monkeypatch.setitem(sys.modules,'homeassistant.components.recorder',recorder)
    monkeypatch.setitem(sys.modules,'homeassistant.components.recorder.statistics',statistics)
    rt.session.begin('owner','entry_reference_00001',['entities','history'],time.time()-600,3600,include_recorder=True)
    with pytest.raises(p.SupportError,match='category_denied'):
        await rt.collect({'category':'battery','start':start,'end':end})
    assert calls==[]
    rt.session.begin('owner','entry_reference_00001',['battery'],None,3600,history_seconds=0)
    result=await rt.collect({'category':'battery','start':start,'end':end})
    p.validate_evidence(result)
    assert calls[0][2]==set(manifest.values()) and calls[0][3]=='hour'
    assert {r['role'] for r in result['records']}==set(manifest)
    assert all(r['unit']=='kWh' and r['statistic']=='change' for r in result['records'] if r['role'].endswith('_energy'))
    assert 'CANARY' not in json.dumps(result)
