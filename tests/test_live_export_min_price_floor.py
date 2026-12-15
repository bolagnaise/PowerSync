"""Ticket #246: the minimum battery export price applies to the live price.

Localvolts publish each 5-minute price 10-40 s after the boundary solve, so the
solve plans the interval on its forecast. A GoodWe export started on a 20.1c
forecast kept running at a live 16.7c, below an 18c floor, because price
updates were ignored while an optimizer force was active and the execution
guard read only the planned slot price.
"""
import ast
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

SOURCE = Path(__file__).parents[1] / "custom_components/power_sync/optimization/coordinator.py"
POLICY = SOURCE.with_name("export_policy.py")


def _export_policy():
    tree = ast.parse(POLICY.read_text())
    tree.body = [n for n in tree.body if not (isinstance(n, ast.ImportFrom) and n.module == "const")]
    namespace = {"__name__": "export_policy", "DEFAULT_OPTIMIZATION_MIN_EXPORT_PRICE": 0.0,
                 "CONF_OPTIMIZATION_MIN_EXPORT_PRICE": "optimization_min_export_price"}
    exec(compile(tree, str(POLICY), "exec"), namespace)
    return namespace


_POLICY = _export_policy()
normalize_min_export_price = _POLICY["normalize_min_export_price"]
export_price_allows_battery_export = _POLICY["export_price_allows_battery_export"]
METHODS = (
    "_powerwall_control_method", "_live_current_prices_c", "_powerwall_price_flip",
    "_live_current_export_row", "_live_current_export_c", "_live_export_below_min_price", "_action_covers_now",
    "_as_utc_datetime", "_on_price_update",
)
NOW = datetime(2026, 12, 15, 9, 8, tzinfo=timezone.utc)
START = NOW.replace(minute=5)


class _StripImports(ast.NodeTransformer):
    def visit_ImportFrom(self, node):
        return ast.copy_location(ast.Pass(), node)


class LocalvoltsPriceCoordinator(SimpleNamespace):
    pass


class FlowPowerKWatchPriceCoordinator(SimpleNamespace):
    pass


def _constant(name):
    tree = ast.parse(SOURCE.read_text())
    node = next(n for n in tree.body if isinstance(n, ast.Assign)
                and any(getattr(t, "id", None) == name for t in n.targets))
    return eval(compile(ast.Expression(node.value), str(SOURCE), "eval"))


def _localvolts(export_c, start=START):
    end = start + timedelta(minutes=5)
    rows = []
    for channel, value in (("general", 36.4), ("feedIn", -export_c)):
        rows.append({
            "type": "CurrentInterval", "channelType": channel, "perKwh": value,
            "startTime": start.isoformat(), "nemTime": end.isoformat(), "duration": 5,
        })
    return {"current": rows}


def _harness(floor=0.18, battery_system="goodwe"):
    tree = ast.parse(SOURCE.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OptimizationCoordinator")
    body = [_StripImports().visit(n) for n in cls.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in METHODS]
    assert {n.name for n in body} == set(METHODS)
    namespace = {
        "math": math, "time": time, "datetime": datetime, "timedelta": timedelta, "Any": object,
        "_LOGGER": logging.getLogger("ticket-246-test"),
        "POWERWALL_PRICE_FLIP_CENTS": 10.0,
        "LIVE_SETTLEMENT_EXPORT_PROVIDERS": _constant("LIVE_SETTLEMENT_EXPORT_PROVIDERS"),
        "normalize_min_export_price": normalize_min_export_price,
        "export_price_allows_battery_export": export_price_allows_battery_export,
        "dt_util": SimpleNamespace(now=lambda: NOW, utcnow=lambda: NOW, UTC=timezone.utc),
    }
    module = ast.fix_missing_locations(ast.Module(body=[ast.ClassDef(
        name="Harness", bases=[], keywords=[], body=body, decorator_list=[])], type_ignores=[]))
    exec(compile(module, str(SOURCE), "exec"), namespace)
    obj = namespace["Harness"]()
    obj.battery_system = battery_system
    obj._config = SimpleNamespace(interval_minutes=5, min_export_price=floor)
    obj._enabled = True
    obj._is_dynamic_pricing = True
    obj._seconds_until_initial_optimization_allowed = lambda: 0
    obj._get_active_force_state = lambda: {"active": True, "source": "optimizer", "type": "discharge"}
    # The boundary solve saw last interval's price, then planned this one on
    # the 20.1c forecast.
    obj.price_coordinator = LocalvoltsPriceCoordinator(data=_localvolts(20.1, START - timedelta(minutes=5)))
    obj._solve_live_prices_c = obj._live_current_prices_c()
    obj._price_update_generation_key = lambda: ("t",)
    started = []
    obj._run_optimization = lambda **kw: ("run", kw)
    obj.hass = SimpleNamespace(
        async_create_background_task=lambda coro, name: started.append((coro, name))
        or SimpleNamespace(done=lambda: True))
    return obj, started


def test_live_price_below_floor_resolves_an_active_goodwe_export_once():
    obj, started = _harness()
    obj.price_coordinator.data = _localvolts(16.7)
    obj._on_price_update()
    assert [name for _, name in started] == ["powersync_price_flip_reoptimize"]
    # Queued behind any solve holding the lock, never dropped.
    assert started[0][0] == ("run", {"execution_trigger": "price_flip", "force": True})
    # The re-solve recorded this live price; repeated polls do not churn.
    obj._on_price_update()
    assert len(started) == 1


def test_same_price_in_the_next_interval_still_resolves():
    # Codex review: equal prices in consecutive intervals are not proof the
    # new interval was planned against its live price.
    obj, started = _harness()
    obj.price_coordinator.data = _localvolts(16.7, START - timedelta(minutes=5))
    obj._solve_live_prices_c = obj._live_current_prices_c()
    obj.price_coordinator.data = _localvolts(16.7)
    obj._on_price_update()
    assert len(started) == 1


def test_below_floor_price_during_a_running_solve_is_retried():
    # Codex review: a price seen while another re-solve runs is not consumed.
    obj, started = _harness()
    running = SimpleNamespace(finished=False)
    obj._price_reoptimize_task = SimpleNamespace(done=lambda: running.finished)
    obj.price_coordinator.data = _localvolts(16.7)
    obj._on_price_update()
    assert started == []
    running.finished = True
    obj._on_price_update()
    assert [name for _, name in started] == ["powersync_price_flip_reoptimize"]


def test_flow_power_wholesale_rows_do_not_override_the_contract_rate():
    obj, started = _harness()
    obj.price_coordinator = FlowPowerKWatchPriceCoordinator(data=_localvolts(5.0))
    assert obj._live_current_export_c() is None
    obj._on_price_update()
    assert started == []


@pytest.mark.parametrize("case", ["above_floor", "floor_off", "charge", "stale_row"])
def test_live_price_floor_leaves_other_cases_alone(case):
    obj, started = _harness(floor=0.0 if case == "floor_off" else 0.18)
    if case == "charge":
        obj._get_active_force_state = lambda: {"active": True, "source": "optimizer", "type": "charge"}
    if case == "stale_row":
        # The previous interval's row, retained just past its end, is not now.
        obj.price_coordinator.data = _localvolts(16.7, START - timedelta(minutes=5))
    else:
        obj.price_coordinator.data = _localvolts(19.0 if case == "above_floor" else 16.7)
    obj._on_price_update()
    assert started == []


def test_execution_guard_uses_live_price_for_the_current_interval():
    obj, _ = _harness()
    obj.price_coordinator.data = _localvolts(16.7)
    assert obj._live_current_export_c() == pytest.approx(16.7)
    assert obj._action_covers_now(SimpleNamespace(timestamp=START)) is True
    assert obj._action_covers_now(SimpleNamespace(timestamp=START + timedelta(minutes=5))) is False

    source = SOURCE.read_text()
    guard = source[source.index("live_export_c = (\n                    self._live_current_export_c()"):
                   source.index("battery export blocked by minimum real export")]
    assert "self._action_covers_now(action)" in guard
    assert "real_export_price = live_export_c / 100.0" in guard
