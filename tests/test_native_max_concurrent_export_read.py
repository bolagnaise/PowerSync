"""Ticket #236: an overlapping watchdog read must not deny the writer's fresh proof.

At 17:30 on 2026-12-18 the Automatic route's tariff writer fence read cloud
export permission while the Native Max watchdog guard started its own read.
The writer's read completed with ``battery_ok`` but was superseded, so it was
discarded; the only published proof was ~24 s old and the write was refused
with ``native_export_rule_invalid`` ("Native Max command readback was not
confirmed").
"""
import asyncio

import pytest

from tests.test_powerwall_native_max_adapter import cloud_export_fallback, setup  # noqa: F401


async def _overlap(s, first_rule, second_rule):
    adapter = s.adapter
    gates = [asyncio.Event(), asyncio.Event()]
    entered = [asyncio.Event(), asyncio.Event()]
    rules = [first_rule, second_rule]
    calls = {'n': 0}

    async def read():
        index = calls['n']
        calls['n'] += 1
        entered[index].set()
        await gates[index].wait()
        return rules[index]

    adapter.read_export_rule = read
    config = s.state.config
    writer = asyncio.create_task(adapter._observe_export_rule(config))
    await asyncio.wait_for(entered[0].wait(), 1)
    watchdog = asyncio.create_task(adapter._observe_export_rule(config))
    await asyncio.wait_for(entered[1].wait(), 1)
    return writer, watchdog, gates


@pytest.mark.asyncio
async def test_superseded_valid_read_still_proves_permission_while_newer_read_pending(setup):
    s = setup
    cloud_export_fallback(s, 'battery_ok')
    adapter = s.adapter
    assert await adapter.guard()
    # The capture-time proof is now well outside the 5 s window.
    s.state.at += 24
    assert adapter._export_rule(s.state.config) is None
    writer, watchdog, gates = await _overlap(s, 'battery_ok', 'battery_ok')
    try:
        gates[0].set()
        await asyncio.wait_for(writer, 1)
        # The writer's own completed read is fresh proof for its fence.
        assert adapter._export_rule(s.state.config) == 'battery_ok'
        gates[1].set()
        assert await asyncio.wait_for(watchdog, 1) == 'battery_ok'
        assert adapter._export_rule(s.state.config) == 'battery_ok'
    finally:
        for gate in gates:
            gate.set()
        await asyncio.gather(writer, watchdog, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('newer', ['never', 'pv_only', None])
async def test_newer_adverse_read_still_revokes_older_valid_proof(setup, newer):
    s = setup
    cloud_export_fallback(s, 'battery_ok')
    adapter = s.adapter
    assert await adapter.guard()
    s.state.at += 24
    writer, watchdog, gates = await _overlap(s, 'battery_ok', newer)
    try:
        gates[0].set()
        await asyncio.wait_for(writer, 1)
        gates[1].set()
        await asyncio.wait_for(watchdog, 1)
        assert adapter._export_rule(s.state.config) == newer
    finally:
        for gate in gates:
            gate.set()
        await asyncio.gather(writer, watchdog, return_exceptions=True)


@pytest.mark.asyncio
async def test_older_valid_read_cannot_override_completed_newer_failure(setup):
    s = setup
    cloud_export_fallback(s, 'battery_ok')
    adapter = s.adapter
    assert await adapter.guard()
    s.state.at += 24
    writer, watchdog, gates = await _overlap(s, 'battery_ok', None)
    try:
        gates[1].set()
        await asyncio.wait_for(watchdog, 1)
        gates[0].set()
        await asyncio.wait_for(writer, 1)
        assert adapter._export_rule(s.state.config) is None
    finally:
        for gate in gates:
            gate.set()
        await asyncio.gather(writer, watchdog, return_exceptions=True)
