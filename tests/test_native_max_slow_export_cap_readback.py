"""Ticket #236: a slow export-cap readback must not expire cloud export proof."""
import asyncio

import pytest

from tests.test_powerwall_native_max_adapter import cloud_export_fallback, setup  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize('later_rule, allowed', [
    ('battery_ok', True), ('pv_only', True), (None, False), ('invalid', False)])
async def test_slow_export_cap_readback_rereads_cloud_export_permission(setup, later_rule, allowed):
    """The gateway took ~4.6 s for the post-write snapshot (17:01:52-57)."""
    s = setup
    cloud_export_fallback(s, 'battery_ok')
    s.settings.update(optimization_max_grid_export_w=10000)
    adapter, client = s.adapter, s.adapter.client
    assert await adapter.guard(preparing=True)
    baseline = await adapter.capture()
    assert baseline['export_rule_source'] == 'cloud'
    assert baseline['force_export_limit'] != baseline['export_limit']
    plain_snapshot = type(client).get_snapshot
    capped = {'done': False}

    async def elapse(seconds):
        start = s.state.at
        await asyncio.sleep(0)
        s.state.at = max(s.state.at, start + seconds)

    async def slow_snapshot(self):
        snapshot = await plain_snapshot(self)
        if s.state.config['site_info']['min_site_meter_power_ac'] == baseline['force_export_limit']:
            if not capped['done']:
                capped['done'] = True
                s.state.cloud_export_rule = later_rule
            await elapse(4.6)
        return snapshot

    async def cloud_read():
        s.state.cloud_reads += 1
        rule = s.state.cloud_export_rule
        await elapse(1.0)
        return rule

    async def fence(native_config=None):
        return lambda: None

    async def intent(*args):
        return None

    transport = type(client._transport)
    plain_read = transport.read_config

    async def slow_read(self, din):
        # 17:01:50.8 cap write, 17:01:52.6 config readback.
        await elapse(1.8)
        return await plain_read(self, din)

    type(client).get_snapshot = slow_snapshot
    transport.read_config = slow_read
    adapter.read_export_rule = cloud_read
    try:
        assert await adapter._prepare_export_limit(baseline, fence, intent) is allowed
        assert s.state.config['site_info']['min_site_meter_power_ac'] == baseline['force_export_limit']
        if not allowed:
            assert adapter.guard_denial_reason == 'native_export_rule_invalid'
    finally:
        type(client).get_snapshot = plain_snapshot
        transport.read_config = plain_read
