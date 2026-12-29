"""Native Powerwall force falls back to cloud tariff control when the gateway
cannot be read before any native write (live 2026-12-01: two optimizer
exports were lost while the gateway's Wi-Fi dropped)."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def _window_end():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone.utc) + timedelta(minutes=30)


def _routing(start_error=None, guard=True, guard_error=None, reason=None, pending=False):
    from test_powerwall_battery_dispatch import load_routing
    ns, local, client, _ = load_routing(tesla_control_method='auto')
    # A stale local poll makes Auto select the native tariff route.
    ns['_local_powerwall_runtime']['powerwall_local']['coordinator'].last_success_monotonic = 0
    adapter = SimpleNamespace(guard_denial_reason=reason, direction=None,
                              guard=AsyncMock(return_value=guard, side_effect=guard_error))
    session = SimpleNamespace(pending=False, record=None, adapter=adapter)

    async def start(*_args, **_kwargs):
        if pending:
            session.pending = True
        raise start_error

    session.start = AsyncMock(side_effect=start)
    ns.update(_native_max_context={'call': None},
              _get_tesla_site_configs=lambda *_: [('site', 'token', 'provider')],
              _get_native_max_charge=AsyncMock(return_value=session),
              _create_discharge_tariff=lambda _: ({'code': 'temporary'}, None),
              _create_charge_tariff=lambda _: ({'code': 'temporary'}, _window_end()))
    ns['_local_powerwall_runtime']['powerwall_native_max_charge'] = session
    return ns, local, client, session


@pytest.mark.asyncio
@pytest.mark.parametrize('direction', ['charge', 'discharge'])
async def test_unreadable_baseline_uses_cloud_tariff(direction):
    from test_powerwall_battery_dispatch import call
    ns, local, client, session = _routing()
    session.start.side_effect = ns['NativeMaxChargeError']('Exact native Max restoration baseline is unavailable')
    request = call(source='optimizer', power_w=0)
    assert await ns['_try_local_powerwall_force'](direction, request, 5, 0) is None
    session.start.assert_awaited_once()
    client.dispatch_battery_power.assert_not_awaited()
    assert 'gateway_unreadable_cloud_call' not in ns['_local_powerwall_runtime']
    # The fallback applies to that request only.
    assert ns['_cloud_tariff_control_requested'](request) is False
    assert not local.pending


@pytest.mark.asyncio
async def test_unreachable_gateway_during_admission_uses_cloud_tariff():
    from test_powerwall_battery_dispatch import call
    ns, _, client, session = _routing()
    session.adapter.guard.side_effect = ns['PowerwallUnreachableError']('Timed out')
    assert await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 5, 0) is None
    session.start.assert_not_awaited()
    client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_gateway_evidence_denial_uses_cloud_tariff():
    from test_powerwall_battery_dispatch import call
    ns, _, _, session = _routing(guard=False, reason='native_limit_evidence_unavailable')
    assert await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 5, 0) is None
    session.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_denial_still_refuses():
    from test_powerwall_battery_dispatch import call
    ns, _, _, _ = _routing(guard=False, reason='native_max_license_denied')
    with pytest.raises(RuntimeError, match='native_max_license_denied'):
        await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 5, 0)


@pytest.mark.asyncio
async def test_failure_after_a_native_write_keeps_native_cleanup():
    from test_powerwall_battery_dispatch import call
    ns, _, _, session = _routing(pending=True)
    session.start.side_effect = None
    error = ns['NativeMaxChargeError']('Native Max restore was not confirmed')

    async def start(*_args, **_kwargs):
        session.pending = True
        raise error
    session.start.side_effect = start
    with pytest.raises(RuntimeError, match='restore was not confirmed'):
        await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 5, 0)
    assert 'gateway_unreadable_cloud_call' not in ns['_local_powerwall_runtime']


@pytest.mark.asyncio
async def test_cloud_fallback_renewal_stays_on_cloud_while_gateway_is_unread():
    from test_powerwall_battery_dispatch import call
    ns, _, client, session = _routing()
    ns['force_discharge_state'].update(active=True, source='optimizer')
    ns['handle_restore_normal'] = AsyncMock(side_effect=AssertionError('must not restore the cloud force'))
    assert await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 5, 0) is None
    ns['_get_native_max_charge'].assert_not_awaited()
    client.dispatch_battery_power.assert_not_awaited()


@pytest.mark.asyncio
async def test_cloud_fallback_renewal_returns_to_native_once_gateway_polls_again():
    import time
    from test_powerwall_battery_dispatch import call
    ns, _, _, session = _routing()
    ns['force_discharge_state'].update(active=True, source='optimizer')
    ns['_local_powerwall_runtime']['powerwall_local']['coordinator'].last_success_monotonic = time.monotonic()
    ns['_local_powerwall_runtime']['powerwall_local']['coordinator'].data = None
    session.start.side_effect = None
    session.start.return_value = {'expires_at': 2000}
    session.adapter.guard = AsyncMock(return_value=True)

    async def restore(_call):
        ns['force_discharge_state']['active'] = False
    ns['handle_restore_normal'] = AsyncMock(side_effect=restore)
    result = await ns['_try_local_powerwall_force']('discharge', call(source='optimizer', power_w=0), 5, 0)
    assert result['control_path'] == 'powerwall_native_tariff'
    ns['handle_restore_normal'].assert_awaited_once()


@pytest.mark.asyncio
async def test_public_charge_handler_reaches_cloud_after_one_native_attempt():
    from test_powerwall_battery_dispatch import call
    ns, _, client, session = _routing()
    session.start.side_effect = ns['NativeMaxChargeError']('Exact native Max restoration baseline is unavailable')
    prepare = ns['_prepare_cloud_tariff_control']
    reached = []

    async def prepare_then_stop(direction, request):
        reached.append(await prepare(direction, request))
        # Stop here: the remaining cloud tariff path is covered elsewhere.
        raise LookupError('cloud tariff path reached')

    ns['_prepare_cloud_tariff_control'] = prepare_then_stop
    with pytest.raises(LookupError, match='cloud tariff path reached'):
        await ns['handle_force_charge'](call(source='optimizer', power_w=0, duration=5))
    assert reached == [True]
    session.start.assert_awaited_once()
    client.dispatch_battery_power.assert_not_awaited()
    assert 'gateway_unreadable_cloud_call' not in ns['_local_powerwall_runtime']


@pytest.mark.asyncio
async def test_public_charge_handler_renews_cloud_charge_without_restoring_it():
    from test_powerwall_battery_dispatch import call
    ns, _, _, session = _routing()
    ns['force_charge_state'].update(active=True, source='optimizer')
    ns['handle_restore_normal'] = AsyncMock(side_effect=AssertionError('must not restore the cloud charge'))
    prepare = ns['_prepare_cloud_tariff_control']
    reached = []

    async def prepare_then_stop(direction, request):
        reached.append(await prepare(direction, request))
        raise LookupError('cloud tariff path reached')

    ns['_prepare_cloud_tariff_control'] = prepare_then_stop
    with pytest.raises(LookupError, match='cloud tariff path reached'):
        await ns['handle_force_charge'](call(source='optimizer', power_w=0, duration=5))
    assert reached == [True]
    ns['_get_native_max_charge'].assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_watt_request_keeps_fresh_local_admission_during_cloud_force():
    from test_powerwall_battery_dispatch import call
    ns, local, client, _ = _routing()
    ns['force_discharge_state'].update(active=True, source='optimizer')
    assert ns['_cloud_renewal_while_gateway_unread']('discharge', call(source='user', power_w=500)) is False
    assert ns['_cloud_renewal_while_gateway_unread']('discharge', call(source='optimizer', power_w=0)) is True
