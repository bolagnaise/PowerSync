"""A running Local V1R command is not repeated while it still fits the site."""
import asyncio

import pytest

from test_powerwall_battery_dispatch import config, controller, module, site_snapshot, snapshot


class Clock:
    """Shared monotonic and wall clock for lease arithmetic without waiting."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(module, 'time', clock)
    return clock


async def started(mode, target, *, seconds=3600, sample=None, cfg=None, **kwargs):
    c, client, _ = controller()
    if sample is not None:
        client.get_snapshot.return_value = sample
    if cfg is not None:
        c.config = lambda: cfg
    await c.start(mode, target, seconds, **kwargs)
    await c._cancel_task()  # Each test drives the checks itself.
    return c, client


def writes(client):
    return [call.args[0] for call in client.dispatch_battery_power.await_args_list]


def test_steady_export_is_written_only_as_its_lease_runs_down(clock):
    async def run():
        c, client = await started('discharge', 2000, sample=snapshot(battery_w=2790))
        for _ in range(60):  # ten minutes of checks
            clock.now += module.RENEW_SECONDS
            await c._write(retry_stale_snapshot=True)
            assert c._lease_until > clock.now + 2 * module.RENEW_SECONDS
        assert client.get_snapshot.await_count == 61
        assert len(writes(client)) <= 8  # 61 before
        assert set(writes(client)) == {2800}
        await c.stop()
        client.resume_battery_operation.assert_awaited_once()
    asyncio.run(run())


def test_every_command_still_ends_by_itself(clock):
    async def run():
        c, client = await started('discharge', 2000)
        assert client.dispatch_battery_power.await_args.args[1] == module.LEASE_SECONDS <= 120
        await c.stop()
    asyncio.run(run())


def test_small_load_changes_do_not_write_and_larger_ones_do(clock):
    async def run():
        c, client = await started('discharge', 2000)
        client.get_snapshot.return_value = snapshot(load_w=1200)
        assert await c._write() == 2800
        assert writes(client) == [2800]
        client.get_snapshot.return_value = snapshot(load_w=2000)
        assert await c._write() == 3800
        assert writes(client) == [2800, 3800]
        await c.stop()
    asyncio.run(run())


@pytest.mark.parametrize('mode,first,then,cfg,expected', [
    # Load falls while exporting at the site export limit: less than the
    # target tolerance, but over the limit.
    ('discharge', site_snapshot(export_kw=-2), site_snapshot(export_kw=-2, load_w=850), {}, [2800, 2650]),
    # Load rises while charging at the site import limit.
    ('charge', snapshot(load_w=4000), snapshot(load_w=4150), {}, [-2200, -2050]),
])
def test_exceeding_a_limit_writes_at_once(clock, mode, first, then, cfg, expected):
    async def run():
        c, client = await started(mode, 9000, sample=first, cfg=config(**cfg))
        client.get_snapshot.return_value = then
        await c._write()
        assert writes(client) == expected
        await c.stop()
    asyncio.run(run())


def test_solar_only_charge_follows_rising_solar_under_an_export_cap(clock):
    """A charge that stays too small leaves solar exporting past the cap."""
    async def run():
        def sample(solar):
            return site_snapshot(export_kw=0, load_w=1000, solar_w=solar, grid_charging_enabled=False)
        c, client = await started('charge', 2000, sample=sample(2800), target_basis='battery_output')
        client.get_snapshot.return_value = sample(3000)
        assert await c._write() == -2000
        assert writes(client) == [-1800, -2000]
        await c.stop()
    asyncio.run(run())


def test_a_tighter_network_envelope_writes_at_once(clock):
    async def run():
        approved = [2000]
        async def guard(write, controlled_export=0):
            return await write(approved[0])
        c, client = await started('discharge', 2000, guarded_write=guard)
        approved[0] = 1850
        await c._write()
        assert writes(client) == [2800, 2650]
        await c.stop()
    asyncio.run(run())


@pytest.mark.parametrize('sample', [
    snapshot(soc=20), snapshot(grid_status='SystemIslandedActive'), snapshot(soc=None)])
def test_checks_still_refuse_while_the_command_is_unchanged(clock, sample):
    async def run():
        c, client = await started('discharge', 2000)
        client.get_snapshot.return_value = sample
        with pytest.raises(ValueError):
            await c._write()
        assert len(writes(client)) == 1
        await c.stop()
    asyncio.run(run())


def test_new_start_and_ev_reservation_refresh_always_write(clock):
    async def run():
        c, client = await started('charge', 2000, target_basis='grid_import')
        assert len(writes(client)) == 1
        assert (await c.refresh_current_generation(c.charge_generation))['battery_power_w'] == -1200
        assert len(writes(client)) == 2
        await c._write()
        assert len(writes(client)) == 2
        await c.start('charge', 2000, 3600, target_basis='grid_import')
        assert len(writes(client)) == 3
        await c.stop()
    asyncio.run(run())


def test_unchanged_command_reports_its_real_remaining_lease(clock):
    async def run():
        acknowledged = []
        async def ack(watts, seconds):
            acknowledged.append((watts, seconds))
        c, client, _ = controller()
        c.acknowledged = ack
        await c.start('discharge', 2000, 3600)
        await c._cancel_task()
        client.get_snapshot.return_value = snapshot(battery_w=2800)
        clock.now += 30
        await c._write()
        assert acknowledged == [(2800, module.LEASE_SECONDS), (2800, module.LEASE_SECONDS - 30)]
        await c.stop()
    asyncio.run(run())


def test_lease_that_reaches_the_deadline_is_not_extended(clock):
    async def run():
        c, client = await started('discharge', 2000, seconds=90, sample=snapshot(battery_w=2800))
        for _ in range(8):
            clock.now += module.RENEW_SECONDS
            await c._write()
        assert len(writes(client)) == 1
        await c.stop()
    asyncio.run(run())


@pytest.mark.parametrize('measured,expected', [(2700, 1), (1000, 2), (-1500, 2), (None, 1)])
def test_a_command_the_battery_is_not_following_is_sent_again(clock, measured, expected):
    """The gateway may end a long command early; do not wait for the lease."""
    async def run():
        c, client = await started('discharge', 2000, sample=snapshot(battery_w=0))
        clock.now += module.RENEW_SECONDS
        await c._write()  # Still ramping: too soon to judge.
        assert len(writes(client)) == 1
        client.get_snapshot.return_value = snapshot(battery_w=measured)
        clock.now += module.HOLD_VERIFY_SECONDS
        await c._write()
        clock.now += module.RENEW_SECONDS
        await c._write()  # At most one repeat per verify interval.
        assert len(writes(client)) == expected
        await c.stop()
    asyncio.run(run())


def test_release_retries_outlast_a_lease():
    assert module.RELEASE_ATTEMPTS * module.RENEW_SECONDS >= (
        module.LEASE_SECONDS + module.DISPATCH_SIGNATURE_TTL_SECONDS + module._LEASE_BOUND_MARGIN_SECONDS)
