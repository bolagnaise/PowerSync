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
SETUP_SOURCE = SOURCE.with_name("__init__.py")
BASE = datetime(2026, 12, 3, 6, 0, tzinfo=timezone.utc)


class UpdateFailed(Exception):
    pass


class FakeCoordinator:
    def async_update_listeners(self):
        self.notifications += 1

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
        "_localvolts_single_end",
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
    coordinator.notifications = 0
    coordinator.hass = SimpleNamespace(
        async_create_background_task=lambda coro, _name: asyncio.ensure_future(coro),
    )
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
        assert all(row["price_available"] for row in result["forecast"])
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


def test_retries_every_ten_seconds_for_three_minutes_per_interval(environment):
    _, coordinator, clock = environment
    coordinator.client = FakeClient([[] for _ in range(30)])

    async def run():
        for seconds in range(10, 300, 10):
            clock.now = BASE + timedelta(seconds=seconds)
            await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 18
        clock.now = BASE + timedelta(minutes=5)
        await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 18
        clock.now += timedelta(seconds=10)
        await coordinator._async_boundary_poll(clock.now)
        assert coordinator.client.calls == 19
    asyncio.run(run())


@pytest.mark.parametrize("response", [
    [interval(BASE + timedelta(minutes=5), sell=None)],
    [interval(BASE, buy=1, sell=2)],
    [interval(BASE + timedelta(minutes=5), quality="Fcst")],
])
def test_previous_pair_expires_after_one_minute_and_recovers(environment, response):
    _, coordinator, clock = environment
    coordinator.client = FakeClient([
        [interval(BASE)], response, response,
        [interval(BASE + timedelta(minutes=5), buy=8, sell=4)],
    ])

    async def run():
        clock.now = BASE - timedelta(seconds=10)
        coordinator.data = await coordinator._async_update_data()
        previous = coordinator.data["current"]
        clock.now = BASE + timedelta(seconds=59)
        coordinator.data = await coordinator._async_update_data()
        assert coordinator.data["current"] == previous
        clock.now = BASE + timedelta(seconds=60)
        coordinator.data = await coordinator._async_update_data()
        assert coordinator.data["current"] == []
        clock.now += timedelta(seconds=10)
        coordinator.data = await coordinator._async_update_data()
        assert [row["perKwh"] for row in coordinator.data["current"]] == [8, -4]
    asyncio.run(run())


def test_failed_requests_expire_retained_prices_while_poll_is_inflight(environment):
    _, coordinator, clock = environment
    started = asyncio.Event()
    release = asyncio.Event()

    class Client:
        async def get_intervals(self, _nmi):
            started.set()
            await release.wait()
            return []

    coordinator.client = FakeClient([[interval(BASE)]])

    async def run():
        clock.now = BASE - timedelta(seconds=10)
        coordinator.data = await coordinator._async_update_data()
        coordinator.client = Client()
        clock.now = BASE + timedelta(seconds=50)
        task = asyncio.create_task(coordinator._async_boundary_poll(clock.now))
        await started.wait()
        clock.now = BASE + timedelta(seconds=60)
        await coordinator._async_boundary_poll(clock.now)
        assert coordinator.data["current"] == []
        assert coordinator.notifications == 1
        release.set()
        await task
        assert not coordinator.last_update_success
        assert coordinator.data["current"] == []
    asyncio.run(run())


def test_no_active_pair_never_exposes_historical_or_future_prices(environment):
    _, coordinator, clock = environment
    coordinator.client = FakeClient([[
        interval(BASE), interval(BASE + timedelta(minutes=10)),
    ]])
    clock.now = BASE + timedelta(seconds=10)
    result = asyncio.run(coordinator._async_update_data())
    assert result["current"] == []


def test_missing_forecast_values_are_not_represented_as_zero(environment):
    _, coordinator, clock = environment
    coordinator.client = FakeClient([[
        interval(BASE + timedelta(minutes=5), buy=0, sell=0),
        interval(BASE + timedelta(minutes=10), quality="Fcst", buy=None, sell=None),
    ]])
    clock.now = BASE + timedelta(seconds=10)
    result = asyncio.run(coordinator._async_update_data())
    assert [row["perKwh"] for row in result["current"]] == [0, 0]
    assert result["forecast"] == []


def test_setup_registers_polling_unload_callback(environment):
    _, coordinator, _ = environment
    tree = ast.parse(SETUP_SOURCE.read_text())
    setup = next(node for node in tree.body if getattr(node, "name", None) == "async_setup_entry")
    registration = next(
        node for node in ast.walk(setup)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "localvolts_coordinator"
        and any(isinstance(child, ast.Attribute) and child.attr == "async_start_boundary_polling"
                for child in ast.walk(node))
    )
    stops = []
    coordinator.async_start_boundary_polling = lambda: coordinator.async_stop_boundary_polling
    namespace = {
        "localvolts_coordinator": coordinator,
        "entry": SimpleNamespace(async_on_unload=stops.append),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[registration], type_ignores=[])),
                 str(SETUP_SOURCE), "exec"), namespace)
    assert stops == [coordinator.async_stop_boundary_polling]
    stops[0]()
    assert coordinator._boundary_poll_stopped


def test_tariff_sync_stops_when_localvolts_current_prices_are_missing():
    tree = ast.parse(SETUP_SOURCE.read_text())
    setup = next(node for node in tree.body if getattr(node, "name", None) == "async_setup_entry")
    branch = next(
        node for node in ast.walk(setup)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "use_localvolts"
        and any(isinstance(child, ast.Attribute) and child.attr == "async_request_refresh"
                for child in ast.walk(node))
    )
    function = ast.AsyncFunctionDef(
        name="sync", args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[],
                                      kw_defaults=[], defaults=[]),
        body=[*branch.body, ast.Return(value=ast.Constant(value="continued"))],
        decorator_list=[],
    )
    namespace = {"_LOGGER": logging.getLogger(__name__)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])),
                 str(SETUP_SOURCE), "exec"), namespace)

    class Coordinator:
        data = {"current": [], "forecast": [{"perKwh": 0}]}

        async def async_request_refresh(self):
            pass

    namespace["localvolts_coordinator"] = Coordinator()
    assert asyncio.run(namespace["sync"]()) is None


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


def test_settled_price_sync_runs_for_localvolts_without_a_stored_schedule():
    """A Localvolts-only entry has no Amber/AEMO coordinator; its sync must still run."""
    tree = ast.parse(SETUP_SOURCE.read_text())
    check = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_sync_rest_api_check"
    )
    guard = next(node for node in check.body if isinstance(node, ast.If))
    skipped_without = {
        operand.operand.id
        for operand in guard.test.values
        if isinstance(operand, ast.UnaryOp) and isinstance(operand.operand, ast.Name)
    }
    assert "localvolts_coordinator" in skipped_without


def test_ev_price_recommendation_reads_localvolts_earnings_as_positive():
    """Amber-format feedIn rows are negative when earning; the recommendation wants earnings."""
    source = SETUP_SOURCE.read_text()
    tree = ast.parse(source)
    view = next(node for node in tree.body
                if isinstance(node, ast.ClassDef) and node.name == "PriceRecommendationView")
    view_source = ast.get_source_segment(source, view)
    assert 'electricity_provider in ("amber", "flow_power", "localvolts", "tesla_electric")' in view_source
    assert '"localvolts_coordinator"' in view_source
    assert 'export_price_cents = -price.get("perKwh", -8.0)' in view_source


def test_p2p_figures_never_delay_prices_and_publish_when_they_arrive(environment):
    _, coordinator, clock = environment
    end = BASE + timedelta(minutes=5)
    responses = [[interval(end)], [interval(end)], [interval(end + timedelta(minutes=5))]]
    release = asyncio.Event()

    class Client:
        p2p_calls = 0

        async def get_intervals(self, _nmi):
            return responses.pop(0)

        async def p2p_for_interval(self, _nmi, interval_end):
            Client.p2p_calls += 1
            if interval_end == end:
                await release.wait()
                return {"export": {"share": 0.5}}
            raise RuntimeError("v2 unavailable")

    coordinator.client = Client()

    async def run():
        clock.now = BASE + timedelta(seconds=20)
        await coordinator.async_refresh()
        # Prices are published while the P2P request is still outstanding.
        assert coordinator.data["current"] and coordinator.data["p2p"] == {}
        assert coordinator.notifications == 0
        release.set()
        await coordinator._p2p_task
        assert coordinator.data["p2p"]["circuits"]["export"]["share"] == 0.5
        assert coordinator.notifications == 1
        await coordinator.async_refresh()
        assert Client.p2p_calls == 1
        assert coordinator.data["p2p"]["interval_end"] == end.isoformat()
        clock.now = end + timedelta(seconds=20)
        await coordinator.async_refresh()
        await coordinator._p2p_task
        assert coordinator.data["p2p"] == {} and Client.p2p_calls == 2
        assert coordinator.data["current"]
    asyncio.run(run())
