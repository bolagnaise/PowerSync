"""LocalVolts price polling and interval-selection regressions."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import logging
import math
from pathlib import Path
import sys
from types import SimpleNamespace
import types

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "custom_components/power_sync/coordinator.py"
BASE = datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc)


class UpdateFailed(Exception):
    pass


class FakeCoordinator:
    async def async_refresh(self):
        try:
            self.data = await self._async_update_data()
            self.last_update_success = True
        except UpdateFailed:
            self.last_update_success = False


class FakeClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0

    async def get_intervals(self, _nmi):
        self.calls += 1
        return next(self.responses)


@pytest.fixture
def environment():
    tree = ast.parse(SOURCE.read_text())
    names = {
        "_parse_localvolts_price",
        "_localvolts_interval_start",
        "_localvolts_interval_is_current",
        "_localvolts_has_current_prices",
        "LocalvoltsPriceCoordinator",
    }
    nodes = [node for node in tree.body if getattr(node, "name", None) in names]
    clock = SimpleNamespace(now=BASE)
    namespace = {
        "__name__": "localvolts_test",
        "DataUpdateCoordinator": FakeCoordinator,
        "UpdateFailed": UpdateFailed,
        "datetime": datetime,
        "timedelta": timedelta,
        "math": math,
        "asyncio": asyncio,
        "dt_util": SimpleNamespace(utcnow=lambda: clock.now),
        "_LOGGER": logging.getLogger(__name__),
    }
    future = ast.ImportFrom(
        module="__future__", names=[ast.alias(name="annotations")], level=0,
    )
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    exec(compile(module, str(SOURCE), "exec"), namespace)
    coordinator = namespace["LocalvoltsPriceCoordinator"].__new__(
        namespace["LocalvoltsPriceCoordinator"]
    )
    coordinator.nmi = "test"
    coordinator._boundary_poll_lock = asyncio.Lock()
    coordinator._last_boundary_poll = None
    coordinator._boundary_poll_task = None
    coordinator._boundary_poll_cancel = None
    coordinator._boundary_poll_stopped = False
    coordinator.data = None
    coordinator.last_update_success = False
    return namespace, coordinator, clock


def interval(end, *, quality="Exp", buy=10, sell=5):
    return {
        "intervalEnd": end.isoformat(), "quality": quality,
        "costsFlexUp": buy, "earningsFlexUp": sell,
    }


def test_boundary_retries_until_both_current_prices_then_next_boundary(environment):
    namespace, coordinator, clock = environment
    old = interval(BASE)
    current = interval(BASE + timedelta(minutes=5))
    partial = interval(BASE + timedelta(minutes=5), sell=None)
    later = interval(BASE + timedelta(minutes=10), buy=10, sell=5)
    coordinator.client = FakeClient([[old], [old, partial], [old, current], [current, later]])

    async def run():
        await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 0
        for seconds, expected in ((10, 1), (20, 2), (30, 3), (40, 3)):
            clock.now = BASE + timedelta(seconds=seconds)
            await coordinator._async_boundary_poll(clock.now)
            assert coordinator.client.calls == expected
        assert namespace["_localvolts_has_current_prices"](coordinator.data, clock.now)
        assert [row["nemTime"] for row in coordinator.data["current"]] == [
            current["intervalEnd"], current["intervalEnd"],
        ]
        clock.now = BASE + timedelta(minutes=5, seconds=10)
        await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 4
        assert coordinator.data["current"][0]["nemTime"] == later["intervalEnd"]
    asyncio.run(run())


def test_errors_and_forecasts_keep_retrying_and_zero_is_valid(environment):
    _, coordinator, clock = environment
    end = BASE + timedelta(minutes=5)
    coordinator.client = FakeClient([[], [interval(end, quality="Fcst")], [interval(end, buy=0, sell=0)]])

    async def run():
        for seconds in (10, 20, 30, 40):
            clock.now = BASE + timedelta(seconds=seconds)
            await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 3
        assert coordinator.data["current"][0]["perKwh"] == 0
        assert coordinator.last_update_success
    asyncio.run(run())


def test_current_interval_isolated_from_historical_and_future(environment):
    _, coordinator, clock = environment
    current = interval(BASE + timedelta(minutes=5), buy=22, sell=9)
    coordinator.client = FakeClient([[
        interval(BASE, buy=1), current,
        interval(BASE + timedelta(minutes=10), buy=99),
    ]])
    clock.now = BASE + timedelta(seconds=10)
    result = asyncio.run(coordinator._async_update_data())
    assert [row["perKwh"] for row in result["current"]] == [22, -9]
    assert len(result["forecast"]) == 4


def test_current_interval_takes_precedence_over_same_interval_forecast(environment):
    _, coordinator, clock = environment
    end = BASE + timedelta(minutes=5)
    coordinator.client = FakeClient([[
        interval(end, quality="Fcst", buy=99, sell=99),
        interval(end, buy=22, sell=9),
    ]])
    clock.now = BASE + timedelta(seconds=10)
    result = asyncio.run(coordinator._async_update_data())
    assert [row["perKwh"] for row in result["current"]] == [22, -9]
    assert result["forecast"] == []


def test_missing_then_valid_duplicate_uses_valid_current_price(environment):
    _, coordinator, clock = environment
    end = BASE + timedelta(minutes=5)
    coordinator.client = FakeClient([[
        interval(end, buy=None, sell=None),
        interval(end, buy=0, sell=7),
    ]])
    clock.now = BASE + timedelta(seconds=10)
    result = asyncio.run(coordinator._async_update_data())
    assert [row["perKwh"] for row in result["current"]] == [0, -7]
    assert all(row["price_available"] for row in result["current"])


def test_incomplete_current_interval_does_not_replace_previous_prices(environment):
    _, coordinator, clock = environment
    old = interval(BASE)
    partial = interval(BASE + timedelta(minutes=5), sell=None)
    coordinator.client = FakeClient([[old], [partial]])

    async def run():
        clock.now = BASE - timedelta(seconds=10)
        coordinator.data = await coordinator._async_update_data()
        previous = coordinator.data["current"]
        clock.now = BASE + timedelta(seconds=10)
        result = await coordinator._async_update_data()
        assert result["current"] == previous
        assert any(not row["price_available"] for row in result["forecast"])
    asyncio.run(run())


@pytest.mark.parametrize("value", ["not-a-time", "2026-12-03T06:05:00", None])
def test_ambiguous_or_invalid_timestamps_never_satisfy_poll(environment, value):
    namespace, _, _ = environment
    assert not namespace["_localvolts_interval_is_current"](value, BASE)


def test_concurrent_ticks_do_not_issue_overlapping_requests(environment):
    _, coordinator, clock = environment
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowClient:
        calls = 0

        async def get_intervals(self, _nmi):
            self.calls += 1
            started.set()
            await release.wait()
            return [interval(BASE + timedelta(minutes=5))]

    coordinator.client = SlowClient()

    async def run():
        clock.now = BASE + timedelta(seconds=10)
        first = asyncio.create_task(coordinator._async_boundary_poll(clock.now))
        await started.wait()
        clock.now += timedelta(seconds=10)
        await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 1
        release.set()
        await first
    asyncio.run(run())


def test_retries_at_every_tick_until_next_interval(environment):
    _, coordinator, clock = environment
    coordinator.client = FakeClient([[] for _ in range(30)])

    async def run():
        for seconds in range(10, 300, 10):
            clock.now = BASE + timedelta(seconds=seconds)
            await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 29
        clock.now = BASE + timedelta(minutes=5)
        await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 29
        clock.now += timedelta(seconds=10)
        await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 30
    asyncio.run(run())


def test_start_registers_ten_second_utc_timer_and_stop_unsubscribes(environment, monkeypatch):
    _, coordinator, _ = environment
    captured = {}
    cancelled = []
    events = types.ModuleType("homeassistant.helpers.event")

    def track(hass, callback, *, second):
        captured.update(hass=hass, callback=callback, second=second)
        return lambda: cancelled.append(True)

    events.async_track_utc_time_change = track
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.event", events)
    coordinator.hass = object()
    stop = coordinator.async_start_boundary_polling()
    assert captured["hass"] is coordinator.hass
    assert captured["callback"] == coordinator._async_boundary_poll
    assert captured["second"] == [0, 10, 20, 30, 40, 50]
    stop()
    stop()
    assert cancelled == [True]


def test_stop_cancels_timer_and_inflight_poll(environment):
    _, coordinator, clock = environment
    started = asyncio.Event()
    cancelled = []
    coordinator._boundary_poll_cancel = lambda: cancelled.append(True)

    class SlowClient:
        async def get_intervals(self, _nmi):
            started.set()
            await asyncio.Event().wait()

    coordinator.client = SlowClient()

    async def run():
        clock.now = BASE + timedelta(seconds=10)
        task = asyncio.create_task(coordinator._async_boundary_poll(clock.now))
        await started.wait()
        coordinator.async_stop_boundary_polling()
        with pytest.raises(asyncio.CancelledError):
            await task
        await coordinator._async_boundary_poll(clock.now)
        assert cancelled == [True]
        assert coordinator._boundary_poll_task is None
    asyncio.run(run())
