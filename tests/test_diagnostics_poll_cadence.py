"""Idle diagnostics grants must not poll the authority every loop.

Each authority call is a billed Worker request, Durable Object request and
SQLite row writes; ~8 idle grants polling every 2 s cost ~US$20/month.
"""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = '_poll_cadence_test'
package = ModuleType(PACKAGE)
package.__path__ = [str(ROOT / 'custom_components/power_sync/diagnostics_access')]
sys.modules[PACKAGE] = package
spec = importlib.util.spec_from_file_location(PACKAGE + '.runtime', Path(package.__path__[0]) / 'runtime.py')
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


def runtime_with(grants):
    runtime = module.AccessRuntime(None, None, None, None)
    runtime.identity = {'root': 'r', 'public': 'p', 'private': 'k'}
    runtime.grants = {grant['id']: grant for grant in grants}
    return runtime


def grant(grant_id, kind='ha_read'):
    return {'id': grant_id, 'active': True, 'ceiling': {'kind': kind}, 'boot': {'attempt': 'a', 'sequence': 0}}


async def run_loop(runtime, monkeypatch, seconds):
    """Drive the loop over `seconds` of simulated time in LOOP_SECONDS steps."""
    clock = [1000.0]
    wall = [1_700_000_000.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(module.time, 'time', lambda: wall[0])
    steps = int(seconds / module.LOOP_SECONDS)
    done = asyncio.Event()
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        clock[0] += delay
        wall[0] += delay
        if clock[0] - 1000.0 >= steps * module.LOOP_SECONDS:
            runtime.closed = True
            done.set()
        await real_sleep(0)

    monkeypatch.setattr(module.asyncio, 'sleep', fake_sleep)
    await runtime.loop()
    return wall


@pytest.mark.asyncio
async def test_idle_read_grant_polls_and_heartbeats_far_less_than_every_loop(monkeypatch):
    runtime = runtime_with([grant('g1')])
    calls = []

    async def command(selected, command, purpose='installation'):
        calls.append(command['type'])
        if command['type'] == 'heartbeat':
            return {'expires_at': module.time.time() + 90}
        if command['type'] == 'poll':
            return {'status': 'idle'}
        raise AssertionError(command)

    runtime.command = command
    await run_loop(runtime, monkeypatch, 600)
    polls, beats = calls.count('poll'), calls.count('heartbeat')
    # The old loop sent 300 polls + 300 heartbeats in 10 minutes.
    assert polls <= 600 / module.IDLE_POLL_SECONDS + 1
    assert beats <= 600 / (90 - module.HEARTBEAT_MARGIN_SECONDS) + 1
    # Due checks run each loop, so the idle gap rounds up to a loop multiple.
    assert polls >= 600 / (module.IDLE_POLL_SECONDS + module.LOOP_SECONDS) - 1, 'idle grants must still be reachable'


@pytest.mark.asyncio
async def test_lease_never_lapses_while_idle(monkeypatch):
    runtime = runtime_with([grant('g1')])
    lapses = []

    async def command(selected, command, purpose='installation'):
        now = module.time.time()
        if command['type'] == 'heartbeat':
            return {'expires_at': now + 90}
        if command['type'] == 'poll':
            if selected.get('lease', 0) <= now:
                lapses.append(now)
            return {'status': 'idle'}
        raise AssertionError(command)

    runtime.command = command
    await run_loop(runtime, monkeypatch, 900)
    assert not lapses


@pytest.mark.asyncio
async def test_grant_in_use_polls_every_loop_then_relaxes(monkeypatch):
    runtime = runtime_with([grant('g1')])
    polls = []
    served = [0]

    async def command(selected, command, purpose='installation'):
        if command['type'] == 'heartbeat':
            return {'expires_at': module.time.time() + 90}
        raise AssertionError(command)

    async def poll(selected):
        await runtime.renew_lease(selected)
        polls.append(module.time.time())
        if served[0] < 5:
            served[0] += 1
            return True
        return False

    runtime.command = command
    runtime.poll = poll
    await run_loop(runtime, monkeypatch, 600)
    gaps = [b - a for a, b in zip(polls, polls[1:])]
    # Five reads, then fast polling for the active window, then idle cadence.
    assert gaps[:5] == [module.LOOP_SECONDS] * 5
    assert any(gap >= module.IDLE_POLL_SECONDS for gap in gaps)
    fast = sum(1 for gap in gaps if gap == module.LOOP_SECONDS)
    assert fast <= 5 + module.ACTIVE_WINDOW_SECONDS / module.LOOP_SECONDS + 1


@pytest.mark.asyncio
async def test_failing_grant_backs_off_instead_of_retrying_every_loop(monkeypatch):
    runtime = runtime_with([grant('g1')])
    attempts = []

    async def poll(selected):
        attempts.append(module.time.time())
        raise OSError('authority unavailable')

    runtime.poll = poll
    await run_loop(runtime, monkeypatch, 1200)
    assert runtime.last_error == 'connection_unconfirmed'
    assert len(attempts) <= 20, 'old loop retried 600 times in 20 minutes'
    gaps = [b - a for a, b in zip(attempts, attempts[1:])]
    assert max(gaps) <= module.FAILURE_BACKOFF_MAX_SECONDS


@pytest.mark.asyncio
async def test_optimizer_grant_job_poll_follows_idle_cadence(monkeypatch):
    runtime = runtime_with([grant('g2', 'optimizer_contribution')])
    calls = []

    async def command(selected, command, purpose='installation'):
        calls.append(command['type'])
        if command['type'] == 'heartbeat':
            return {'expires_at': module.time.time() + 90}
        if command['type'] == 'job_poll':
            return {'state': 'idle'}
        raise AssertionError(command)

    runtime.command = command
    await run_loop(runtime, monkeypatch, 600)
    assert calls.count('job_poll') <= 600 / module.IDLE_POLL_SECONDS + 1
