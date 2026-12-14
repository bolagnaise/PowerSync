"""A tariff Tesla will not confirm is parked behind Self-Powered, not held forever.

Ticket 244: after a tariff-route force discharge, Tesla's rate-plan service
stopped accepting tariff writes (OpticasterExe). Reserve, export and mode were
restored, but the force tariff could not be replaced, so cleanup blocked every
battery control for days. With Local V1R selected, the stuck tariff is parked:
the gateway is held in Self-Powered (which ignores the tariff), Local V1R
control continues, and the restore keeps retrying until Tesla confirms it.
"""
import asyncio
from copy import deepcopy
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

root = Path(__file__).parents[1] / 'custom_components/power_sync/powerwall_local'
spec = importlib.util.spec_from_file_location('native_max_tariff_park_test', root / 'native_max_charge.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

PARK = m.TARIFF_PARK_AFTER_SECONDS


class Store:
    def __init__(self):
        self.data = None

    async def async_load(self):
        return deepcopy(self.data)

    async def async_save(self, data):
        self.data = deepcopy(data)


class Adapter:
    identity = 'paired-site-and-key'

    def __init__(self, store):
        self.store = store
        self.tariff_accepted = False
        self.park_ok = True
        self.mode = 'autonomous'
        self.mode_write_ok = True
        self.settled_ok = False  # Local V1R may be dispatching after the park.
        self.events = []
        self.barrier = None

    def authority(self):
        return True

    def tariff_park_allowed(self):
        return self.park_ok

    async def read_operation_mode(self):
        return self.mode

    async def write_operation_mode(self, target, expected, fence, *, write_intent):
        fence()
        self.events.append(('mode', expected, target))
        if self.mode_write_ok and self.mode == expected:
            self.mode = target
            return True
        return False

    async def restore(self, baseline, before_write, *, write_intent):
        # Everything but the tariff is already restored.
        cleanup = {'mode_released': True, 'reserve_released': True, 'export_released': True,
                   'tariff_released': self.tariff_accepted}
        fence = await before_write(cleanup)
        fence()
        self.events.append('restore')
        if self.tariff_accepted:
            await write_intent('tariff_confirmed')
        return self.tariff_accepted

    async def settled(self, baseline):
        self.events.append('settled')
        return self.settled_ok

    async def release(self, token):
        self.events.append('release')
        return True


def journal(**extra):
    data = {
        'version': 1, 'id': 'force-1', 'identity': Adapter.identity, 'phase': 'restoring',
        'expires_at': 500.0, 'tariff_intent': 'baseline',
        'baseline': {'mode': 'autonomous', 'reserve': 20, 'tariff': {'name': 'Amber'},
                     'forcing_tariff': {'name': 'force'}, 'direction': 'discharge',
                     'export_rule_source': 'cloud', 'export_rule': 'battery_ok'},
        'cleanup': {'mode_released': True, 'reserve_released': True, 'export_released': True},
    }
    data.update(extra)
    return data


def setup(**extra):
    store = Store()
    store.data = journal(**extra)
    adapter = Adapter(store)
    clock = SimpleNamespace(now=1000.0)
    session = m.NativeMaxChargeSession(adapter, store, clock=lambda: clock.now,
                                       monotonic=lambda: clock.now, interval=.01)
    return session, adapter, store, clock


async def recover(session):
    try:
        return await session.recover()
    finally:
        await session._cancel_watch()


@pytest.mark.asyncio
async def test_unconfirmable_tariff_is_parked_behind_self_powered_after_grace():
    s, a, store, clock = setup()
    with pytest.raises(m.NativeMaxChargeError):
        await recover(s)
    assert s.pending and not s.parked and a.mode == 'autonomous'
    assert store.data['tariff_unconfirmed_since'] == 1000.0

    clock.now += PARK + 1
    assert await recover(s) is True
    assert s.parked and not s.pending
    assert a.mode == 'self_consumption'
    assert a.events.count(('mode', 'autonomous', 'self_consumption')) == 1
    # The tariff obligation is kept, not forgotten.
    assert store.data['phase'] == 'restoring'
    assert store.data['tariff_park_mode'] == 'autonomous'
    assert store.data['cleanup']['tariff_released'] is False
    status = s.status()
    assert status['tariff_parked'] is True and 'phase' not in status
    assert status['direction'] == 'discharge'


@pytest.mark.asyncio
async def test_parked_journal_survives_restart_without_blocking_control():
    s, a, store, clock = setup(tariff_unconfirmed_since=0.0)
    assert await recover(s) is True and s.parked

    restarted = m.NativeMaxChargeSession(a, store, clock=lambda: clock.now,
                                         monotonic=lambda: clock.now, interval=.01)
    assert await recover(restarted) is True
    assert restarted.parked and not restarted.pending
    assert a.events.count(('mode', 'autonomous', 'self_consumption')) == 1


@pytest.mark.asyncio
async def test_confirmed_tariff_unparks_returns_mode_and_skips_settling():
    s, a, store, clock = setup(tariff_unconfirmed_since=0.0)
    assert await recover(s) is True and s.parked

    a.tariff_accepted = True
    a.events.clear()
    assert await recover(s) is True
    assert store.data is None and not s.pending and not s.parked
    assert a.mode == 'autonomous'
    assert ('mode', 'self_consumption', 'autonomous') in a.events
    # A running Local V1R command must not hold the final release.
    assert 'settled' not in a.events and 'release' in a.events


@pytest.mark.asyncio
async def test_owner_mode_change_while_parked_is_left_alone():
    s, a, store, clock = setup(tariff_unconfirmed_since=0.0)
    assert await recover(s) is True and s.parked
    a.mode = 'backup'
    a.tariff_accepted = True
    a.events.clear()
    assert await recover(s) is True
    assert store.data is None and a.mode == 'backup'
    assert not any(isinstance(event, tuple) for event in a.events)


@pytest.mark.asyncio
async def test_already_self_powered_parks_without_owning_the_mode():
    s, a, store, clock = setup(tariff_unconfirmed_since=0.0)
    a.mode = 'self_consumption'
    assert await recover(s) is True and s.parked
    assert 'tariff_park_mode' not in store.data
    a.tariff_accepted = True
    assert await recover(s) is True
    assert store.data is None and a.mode == 'self_consumption'
    assert not any(isinstance(event, tuple) for event in a.events)


@pytest.mark.asyncio
@pytest.mark.parametrize('blocker', ['not_local_v1r', 'reserve', 'export_intent', 'forcing_intent',
                                     'mode_write_failed', 'mode_unreadable'])
async def test_parking_needs_local_v1r_a_tariff_only_cleanup_and_self_powered(blocker):
    extra = {'tariff_unconfirmed_since': 0.0}
    if blocker == 'export_intent':
        extra['export_intent'] = 'battery_ok'
    if blocker == 'forcing_intent':
        extra['tariff_intent'] = 'forcing'
    s, a, store, clock = setup(**extra)
    if blocker == 'not_local_v1r':
        a.park_ok = False
    if blocker == 'mode_write_failed':
        a.mode_write_ok = False
    if blocker == 'mode_unreadable':
        a.mode = None
    if blocker == 'reserve':
        restore = a.restore

        async def reserve_still_owned(baseline, before_write, *, write_intent):
            await restore(baseline, before_write, write_intent=write_intent)
            fence = await before_write({'mode_released': True, 'reserve_released': False,
                                        'export_released': True, 'tariff_released': False})
            fence()
            return False
        a.restore = reserve_still_owned
    with pytest.raises(m.NativeMaxChargeError):
        await recover(s)
    assert s.pending and not s.parked


@pytest.mark.asyncio
async def test_tariff_forcing_cannot_replace_a_parked_journal():
    s, a, store, clock = setup(tariff_unconfirmed_since=0.0)
    assert await recover(s) is True and s.parked
    with pytest.raises(m.NativeMaxChargeError, match='parked'):
        await s.start(60)
    await s._cancel_watch()
    assert store.data['id'] == 'force-1' and s.parked


@pytest.mark.asyncio
async def test_parked_watch_retries_slowly(monkeypatch):
    s, a, store, clock = setup(tariff_unconfirmed_since=0.0)
    assert await recover(s) is True and s.parked
    sleeps = []
    real_sleep = asyncio.sleep

    async def advance(seconds):
        sleeps.append(seconds)
        clock.now += seconds
        if a.events.count('restore') >= 3:
            a.tariff_accepted = True
        await real_sleep(0)

    monkeypatch.setattr(m.asyncio, 'sleep', advance)
    await s._watch(s.record['id'], s._generation)
    assert store.data is None and a.mode == 'autonomous'
    restores = a.events.count('restore')
    assert restores >= 4
    # About one retry per TARIFF_PARK_RETRY_SECONDS, never a tight loop.
    assert sum(sleeps) >= (restores - 1) * (m.TARIFF_PARK_RETRY_SECONDS - 1)


@pytest.mark.asyncio
async def test_close_stops_parked_retries_and_keeps_the_journal():
    s, a, store, clock = setup(tariff_unconfirmed_since=0.0)
    await s.recover()
    assert s.parked and s._watch_task is not None
    await s.close()
    assert s._watch_task is None and store.data['tariff_parked']

