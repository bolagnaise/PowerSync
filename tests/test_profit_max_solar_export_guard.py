"""Solve-level regression for the Profit Max solar-export funding guard.

Ticket #383: a Sigenergy/Amber site's own 24-hour plan exported morning solar
at ~2.4c/kWh and, in the same horizon, grid-charged at ~9.6c/kWh to refill the
battery. ``_profit_max_solar_export_slots`` books each deferral against raw
future charge headroom, so on a charge-capacity-constrained day it funds the
hold from capacity the plan already needed. The hold is a hard pre-LP charge
block, so the LP cannot reject the trade.

These tests run the shipped selector (AST-extracted, no reimplementation)
against the real HiGHS LP and assert the post-solve guard removes the losing
holds while leaving a genuinely profitable high-feed-in hold alone.
"""

from __future__ import annotations

import ast
import importlib
import asyncio
import logging
import math
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
_SENTINEL = object()
_STUBS = (
    "homeassistant",
    "homeassistant.util",
    "homeassistant.util.dt",
    "power_sync",
    "power_sync.optimization",
    "power_sync.optimization.battery_optimizer",
    "power_sync.optimization.schedule_reader",
)

_METHODS = (
    "_profit_max_solar_export_slots", "_revise_solar_export_holds",
    "_check_solar_export_counterfactual", "_effective_charge_and_import_limits",
    "_solar_hold_delays_deadline_charge",
)

INTERVAL_MINUTES = 5
SLOTS = 288
CAPACITY_WH = 48000
MAX_CHARGE_W = 25000
EFFICIENCY = 0.92


@pytest.fixture()
def optimizer_module():
    """Import the real LP optimizer with only Home Assistant stubbed out."""
    saved = {name: sys.modules.get(name, _SENTINEL) for name in _STUBS}
    for name in _STUBS:
        sys.modules.pop(name, None)
    ha = types.ModuleType("homeassistant")
    util = types.ModuleType("homeassistant.util")
    dt = types.ModuleType("homeassistant.util.dt")
    dt.now = lambda: datetime(2026, 8, 18, 22, 35, tzinfo=timezone.utc)
    dt.utcnow = dt.now
    dt.UTC = timezone.utc
    util.dt = dt
    ha.util = util
    package = types.ModuleType("power_sync")
    package.__path__ = [str(COMPONENT_ROOT)]
    optimization = types.ModuleType("power_sync.optimization")
    optimization.__path__ = [str(COMPONENT_ROOT / "optimization")]
    sys.modules.update(
        {
            "homeassistant": ha,
            "homeassistant.util": util,
            "homeassistant.util.dt": dt,
            "power_sync": package,
            "power_sync.optimization": optimization,
        }
    )
    module = importlib.import_module("power_sync.optimization.battery_optimizer")
    try:
        yield module
    finally:
        for name, value in saved.items():
            if value is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


@pytest.fixture(scope="module")
def coordinator_methods():
    """Exec the two coordinator methods standalone, without a coordinator."""
    path = COMPONENT_ROOT / "optimization" / "coordinator.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    class_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "OptimizationCoordinator"
    )
    methods = [
        node
        for node in class_node.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in _METHODS
    ]
    assert {node.name for node in methods} == set(_METHODS)
    namespace: dict[str, Any] = {
        "Any": Any, "math": math, "OptimizerResult": Any,
        "ACTION_THRESHOLD_W": 100.0,
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(
        compile(
            ast.fix_missing_locations(
                ast.Module(body=methods, type_ignores=[])
            ),
            str(path),
            "exec",
        ),
        namespace,
    )
    return namespace


def _fake_coordinator(export_limit_kw: float = 15.0):
    coordinator = SimpleNamespace()
    coordinator.profit_max_mode = True
    coordinator.charge_by_time_enabled = False
    coordinator._config = SimpleNamespace(
        interval_minutes=INTERVAL_MINUTES,
        max_charge_w=MAX_CHARGE_W,
        battery_capacity_wh=CAPACITY_WH,
        allow_grid_charge=True,
        max_grid_import_w=MAX_CHARGE_W,
    )
    coordinator._optimizer = SimpleNamespace(
        efficiency=EFFICIENCY, pre_window_slot=None
    )
    coordinator._solar_export_capability = lambda: {
        "supported": True,
        "reason": "supported",
        "adapter": "sigenergy.modbus.charge_limit.v1",
        "export_limit_kw": export_limit_kw,
    }
    coordinator._sync_solar_export_capability_notice = lambda *_args: None
    # Bind the shipped effective-cap resolver, as a real coordinator does.
    tree = ast.parse((COMPONENT_ROOT / "optimization/coordinator.py").read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_effective_charge_and_import_limits")
    namespace = {"math": math}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<effective-caps>", "exec"), namespace)
    coordinator._local_powerwall_plan_limits = lambda: {}
    coordinator._normalize_optional_power_w = lambda value: value
    coordinator._effective_charge_and_import_limits = types.MethodType(namespace["_effective_charge_and_import_limits"], coordinator)
    return coordinator


def _minutes(hour: int, minute: int = 0) -> int:
    return hour * 60 + minute


def _slot_minutes(index: int) -> int:
    return _minutes(8, 35) + index * INTERVAL_MINUTES


def _reported_prices() -> tuple[list[float], list[float]]:
    """Import prices reproducing every window on the reporter's plan card."""
    import_prices: list[float] = []
    for index in range(SLOTS):
        minute = _slot_minutes(index)
        if minute < _minutes(9, 50):
            price = 0.1001
        elif minute < _minutes(12):
            price = 0.1052
        elif minute < _minutes(13):
            price = 0.0964
        elif minute < _minutes(16):
            price = 0.2110
        elif minute < _minutes(16, 30):
            price = 0.1763
        else:
            price = 0.2872
        import_prices.append(price)
    # Amber's fixed network/retail spread between import and feed-in.
    export_prices = [round(max(0.0, price - 0.076), 6) for price in import_prices]
    return import_prices, export_prices


def _high_feed_in_prices() -> tuple[list[float], list[float]]:
    """A morning the feature is actually designed for: 33c feed-in, 5c grid."""
    import_prices: list[float] = []
    for index in range(SLOTS):
        minute = _slot_minutes(index)
        if minute < _minutes(10):
            price = 0.35
        elif minute < _minutes(15):
            price = 0.05
        elif minute < _minutes(21):
            price = 0.45
        else:
            price = 0.20
        import_prices.append(price)
    export_prices = [round(max(0.0, price - 0.02), 6) for price in import_prices]
    return import_prices, export_prices


def _solar(peak_kw: float) -> list[float]:
    values: list[float] = []
    for index in range(SLOTS):
        minute = _slot_minutes(index) % 1440
        if _minutes(6) <= minute <= _minutes(18):
            offset = (minute - _minutes(12, 30)) / _minutes(3)
            values.append(round(peak_kw * math.exp(-0.5 * offset * offset), 4))
        else:
            values.append(0.0)
    return values


def _solve(optimizer_module, prices, solar, load, soc, mask):
    import_prices, export_prices = prices
    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=CAPACITY_WH,
        max_charge_w=MAX_CHARGE_W,
        max_discharge_w=MAX_CHARGE_W,
        max_grid_import_w=MAX_CHARGE_W,
        max_grid_export_w=15000,
        efficiency=EFFICIENCY,
        backup_reserve=0.05,
        interval_minutes=INTERVAL_MINUTES,
        horizon_hours=24,
    )
    base = datetime(2026, 8, 18, 22, 35, tzinfo=timezone.utc)
    timestamps = [
        base + timedelta(minutes=INTERVAL_MINUTES * index) for index in range(SLOTS)
    ]
    return optimizer.optimize(
        import_prices,
        export_prices,
        solar,
        load,
        soc,
        "cost",
        0.0,
        False,
        list(mask),
        True,
        [True] * SLOTS,
        None,
        None,
        None,
        None,
        None,
        timestamps,
        None,
        False,
        False,
        None,
        False,
        None,
        None,
        0.0,
        None,
        None,
        list(mask),
        None,
    )


def _net_cost(result, prices) -> float:
    import_prices, export_prices = prices
    hours = INTERVAL_MINUTES / 60.0
    grid_import = list(result.grid_import_w) or [0.0] * SLOTS
    grid_export = list(result.grid_export_w) or [0.0] * SLOTS
    imported = sum(
        grid_import[index] / 1000.0 * hours * import_prices[index]
        for index in range(SLOTS)
    )
    exported = sum(
        grid_export[index] / 1000.0 * hours * export_prices[index]
        for index in range(SLOTS)
    )
    return imported - exported


def _select(coordinator_methods, coordinator, prices, solar, load, soc):
    import_prices, export_prices = prices
    return coordinator_methods["_profit_max_solar_export_slots"](
        coordinator,
        import_prices,
        export_prices,
        solar,
        load,
        soc,
        [False] * SLOTS,
        [True] * SLOTS,
    )


def test_reported_variant_hold_is_dropped_and_recovers_the_lost_spread(
    optimizer_module, coordinator_methods
):
    """The #383 shape: charge-capacity constrained, low morning feed-in."""
    prices = _reported_prices()
    solar = _solar(6.0)
    load = [0.6] * SLOTS
    soc = 0.33
    coordinator = _fake_coordinator()

    held_mask = _select(coordinator_methods, coordinator, prices, solar, load, soc)
    # The unguarded selector still holds the cheap morning; that is the trigger.
    assert sum(held_mask) > 0
    assert held_mask[0] is True

    held = _solve(optimizer_module, prices, solar, load, soc, held_mask)
    assert held.feasible

    revised_mask = coordinator_methods["_revise_solar_export_holds"](
        coordinator, held, prices[0], prices[1], held_mask
    )
    assert sum(revised_mask) < sum(held_mask)
    # The 2.14-2.72c morning window the reporter complained about is released.
    assert revised_mask[0] is False

    revised = _solve(optimizer_module, prices, solar, load, soc, revised_mask)
    assert revised.feasible

    # Strictly cheaper day at no worse terminal SOC — the invariant the hold
    # violated. Without the guard the plan sells solar below what it then pays
    # to buy the same energy back.
    assert _net_cost(revised, prices) < _net_cost(held, prices) - 0.01
    assert revised.schedule.actions[-1].soc >= held.schedule.actions[-1].soc - 1e-6


def test_high_feed_in_hold_survives_the_guard_and_still_pays(
    optimizer_module, coordinator_methods
):
    """Guard must not disable Profit Max where the deferral genuinely pays."""
    prices = _high_feed_in_prices()
    solar = _solar(10.0)
    load = [0.6] * SLOTS
    soc = 0.33
    coordinator = _fake_coordinator()

    held_mask = _select(coordinator_methods, coordinator, prices, solar, load, soc)
    assert sum(held_mask) > 0

    held = _solve(optimizer_module, prices, solar, load, soc, held_mask)
    assert held.feasible

    revised_mask = coordinator_methods["_revise_solar_export_holds"](
        coordinator, held, prices[0], prices[1], held_mask
    )
    assert revised_mask == held_mask

    unheld = _solve(optimizer_module, prices, solar, load, soc, [False] * SLOTS)
    assert _net_cost(held, prices) < _net_cost(unheld, prices)

    async def run_optimizer(_reserve, **kwargs):
        assert kwargs["charge_blocked_slots"] == [False] * SLOTS
        assert kwargs["solar_export_slots"] == [False] * SLOTS
        return unheld

    chosen, chosen_mask = asyncio.run(
        coordinator_methods["_check_solar_export_counterfactual"](
            coordinator, held, held_mask, [False] * SLOTS, run_optimizer, None
        )
    )
    assert chosen is held
    assert chosen_mask == held_mask


def test_solar_repayment_after_valuable_export_does_not_fund_hold(
    optimizer_module, coordinator_methods
):
    """#128: cheaper native solar after the peak cannot repay missed export."""
    imports = [0.20, 0.30, 0.20]
    exports = [0.068, 0.15, 0.02]
    solar = [5.0, 0.0, 5.0]
    load = [1.0] * 3
    coordinator = _fake_coordinator()
    coordinator._config.battery_capacity_wh = 1000
    coordinator._config.max_charge_w = 5000
    coordinator._config.max_grid_import_w = 10000
    mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator, imports, exports, solar, load, 0.2,
        [False] * 3, [True] * 3,
    )
    assert mask == [True, False, False]

    def solve(held_slots):
        optimizer = optimizer_module.BatteryOptimizer(
            capacity_wh=1000, max_charge_w=5000, max_discharge_w=5000,
            max_grid_import_w=10000, max_grid_export_w=10000,
            efficiency=EFFICIENCY, backup_reserve=0.1, hardware_reserve=0.1,
            interval_minutes=5, horizon_hours=1,
        )
        return optimizer.optimize(
            import_prices=imports, export_prices=exports,
            solar_forecast=solar, load_forecast=load, current_soc=0.2,
            allow_battery_export=True, block_battery_charge=held_slots,
            profit_max_solar_export_slots=held_slots,
        )

    held = solve(mask)
    unheld = solve([False] * 3)
    assert held.feasible and unheld.feasible
    assert not any(a.action == "charge" for a in held.schedule.actions)
    assert unheld.objective_value < held.objective_value - 0.01
    assert unheld.schedule.actions[-1].soc == held.schedule.actions[-1].soc
    # The grid-only revision misses this native-solar repayment variant.
    revised = coordinator_methods["_revise_solar_export_holds"](
        coordinator, held, imports, exports, mask
    )
    assert revised == mask
    calls = []

    async def run_optimizer(reserve, *, charge_blocked_slots, solar_export_slots):
        calls.append((reserve, charge_blocked_slots, solar_export_slots))
        return solve(charge_blocked_slots)

    chosen, chosen_mask = asyncio.run(
        coordinator_methods["_check_solar_export_counterfactual"](
            coordinator, held, mask, [False] * 3, run_optimizer, 0.1
        )
    )
    assert chosen_mask == [False] * 3
    assert chosen.objective_value == pytest.approx(unheld.objective_value)
    assert chosen.schedule.actions[0].battery_charge_w > 0
    assert calls == [(0.1, [False] * 3, [False] * 3)]
    assert coordinator._solar_export_capability_status["selected_slots"] == 0
    assert coordinator._solar_export_capability_status["current_slot"]["selected"] is False


@pytest.mark.parametrize("offset", [0, 1, 2])
def test_rolling_48_hour_holds_cannot_use_tomorrow_to_miss_todays_energy(
    optimizer_module, coordinator_methods, offset
):
    """Successive five-minute replans keep today's useful solar available."""
    slots = 576
    base = datetime(2026, 10, 28, 8, tzinfo=timezone.utc)
    timestamps = [base + timedelta(minutes=5 * (i + offset)) for i in range(slots)]
    imports = [0.30] * slots
    exports = []
    solar = []
    for ts in timestamps:
        if ts.date() == base.date():
            solar.append(6.8 if 8 <= ts.hour < 10 else 0.0)
            exports.append(0.15 if 20 <= ts.hour < 21 else 0.068)
        else:
            solar.append(13.8 if 10 <= ts.hour < 16 else 0.0)
            exports.append(0.02 if 10 <= ts.hour < 16 else 0.068)
    load = [0.5] * slots
    coordinator = _fake_coordinator()
    coordinator._config.battery_capacity_wh = 48000
    mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator, imports, exports, solar, load, 0.127,
        [False] * slots, [True] * slots,
    )
    assert mask[0]

    def solve(charge_blocks, holds):
        optimizer = optimizer_module.BatteryOptimizer(
            capacity_wh=48000, max_charge_w=25000, max_discharge_w=25000,
            max_grid_import_w=25000, max_grid_export_w=15000,
            efficiency=EFFICIENCY, backup_reserve=0.20, hardware_reserve=0.10,
            interval_minutes=5, horizon_hours=48,
        )
        return optimizer.optimize(
            import_prices=imports, export_prices=exports,
            solar_forecast=solar, load_forecast=load, current_soc=0.127,
            allow_battery_export=True, block_battery_charge=charge_blocks,
            profit_max_solar_export_slots=holds, schedule_timestamps=timestamps,
        )

    held = solve(mask, mask)
    assert held.feasible
    assert not any(a.action == "charge" for a in held.schedule.actions)
    assert coordinator_methods["_revise_solar_export_holds"](
        coordinator, held, imports, exports, mask
    ) == mask

    async def run_optimizer(_reserve, **kwargs):
        return solve(kwargs["charge_blocked_slots"], kwargs["solar_export_slots"])

    chosen, chosen_mask = asyncio.run(
        coordinator_methods["_check_solar_export_counterfactual"](
            coordinator, held, mask, [False] * slots, run_optimizer, None
        )
    )
    assert not any(chosen_mask)
    assert chosen.objective_value < held.objective_value - 0.01
    assert chosen.schedule.actions[0].battery_charge_w > 0
    assert chosen.schedule.actions[-1].soc >= held.schedule.actions[-1].soc - 1e-4


@pytest.mark.parametrize("variant", ["worse", "tie", "infeasible", "fallback", "nan"])
def test_counterfactual_rejects_unproven_improvements_and_preserves_hard_blocks(
    coordinator_methods, variant
):
    held = SimpleNamespace(feasible=True, solver_used="highs", objective_value=-1.0)
    unheld = SimpleNamespace(feasible=True, solver_used="highs", objective_value=-2.0)
    if variant == "worse":
        unheld.objective_value = -0.5
    elif variant == "tie":
        unheld.objective_value = -1.0000001
    elif variant == "infeasible":
        unheld.feasible = False
    elif variant == "fallback":
        unheld.solver_used = "greedy"
    else:
        unheld.objective_value = math.nan
    calls = []

    async def run_optimizer(reserve, **kwargs):
        calls.append((reserve, kwargs))
        return unheld

    chosen, mask = asyncio.run(
        coordinator_methods["_check_solar_export_counterfactual"](
            _fake_coordinator(), held, [True, False], [False, True], run_optimizer, 0.2
        )
    )
    assert chosen is held
    assert mask == [True, False]
    assert calls == [(0.2, {
        "charge_blocked_slots": [False, True], "solar_export_slots": [False, False],
    })]


def test_pre_deadline_hold_preserves_reachable_charge_by_time_target(
    optimizer_module, coordinator_methods
):
    """Profit Max must not lower a reachable explicit SOC deadline."""
    imports = [0.20, 0.20]
    exports = [0.08, 0.067]
    solar = [5.0, 5.0]
    load = [1.0, 1.0]
    soc = 0.196
    target_soc = 0.70
    coordinator = _fake_coordinator()
    coordinator.charge_by_time_enabled = True
    coordinator._config.max_charge_w = 5000
    coordinator._config.battery_capacity_wh = 1000
    coordinator._config.max_grid_import_w = 10000
    coordinator._optimizer = SimpleNamespace(
        efficiency=EFFICIENCY,
        pre_window_slot=2,
        pre_window_soc_target=target_soc,
    )

    held_mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator,
        imports,
        exports,
        solar,
        load,
        soc,
        [False, False],
        [True, True],
    )
    assert held_mask == [False, False]

    optimizer = optimizer_module.BatteryOptimizer(
        capacity_wh=1000,
        max_charge_w=5000,
        max_discharge_w=5000,
        max_grid_import_w=10000,
        max_grid_export_w=10000,
        efficiency=EFFICIENCY,
        backup_reserve=0.15,
        hardware_reserve=0.05,
        terminal_weight=0.3,
        interval_minutes=5,
        horizon_hours=1,
    )
    optimizer.pre_window_slot = 2
    optimizer.pre_window_soc_target = target_soc
    result = optimizer.optimize(
        import_prices=imports,
        export_prices=exports,
        solar_forecast=solar,
        load_forecast=load,
        current_soc=soc,
        acquisition_cost_kwh=0.0,
        acquisition_cost_known_zero=True,
        allow_battery_export=True,
        allow_grid_charge=True,
        block_battery_charge=held_mask,
        profit_max_solar_export_slots=held_mask,
        price_valid_slots=[True, True],
        schedule_timestamps=[
            datetime(2026, 10, 5, 10, tzinfo=timezone(timedelta(hours=10)))
            + timedelta(minutes=5 * index)
            for index in range(2)
        ],
    )
    assert result.feasible
    assert result.schedule.actions[-1].soc >= target_soc - 1e-6


def test_equal_value_replans_use_available_solar_toward_charge_deadline(
    optimizer_module, coordinator_methods
):
    """A 0.3c spread can repeatedly defer today's charge without improving the plan."""
    start = datetime(2026, 10, 13, 7, tzinfo=timezone.utc)
    soc = 0.26
    target = 0.50
    slots = 576
    for offset in (0, 12):
        timestamps = [start + timedelta(minutes=5 * (offset + i)) for i in range(slots)]
        hours = [timestamp.hour + timestamp.minute / 60 for timestamp in timestamps]
        imports = [0.30] * slots
        exports = [0.091 if hour < 14.5 else 0.088 for hour in hours]
        solar = [
            8 + 9 * max(0.0, math.sin((hour - 7) * math.pi / 9))
            if 7 <= hour < 16.1 else 0.0
            for hour in hours
        ]
        load = [1.0] * slots
        hard_blocks = [False] * slots
        optimizer = optimizer_module.BatteryOptimizer(
            capacity_wh=46800, max_charge_w=22000, max_discharge_w=22000,
            max_grid_import_w=22000, max_grid_export_w=22000,
            efficiency=EFFICIENCY, backup_reserve=0.15, hardware_reserve=0.05,
            terminal_weight=0.3, interval_minutes=5, horizon_hours=48,
        )
        optimizer.pre_window_slot = 108 - offset
        optimizer.pre_window_soc_target = target
        coordinator = _fake_coordinator(export_limit_kw=22.0)
        coordinator._optimizer = optimizer
        coordinator.charge_by_time_enabled = True
        coordinator._config.battery_capacity_wh = 46800
        coordinator._config.max_charge_w = 22000
        coordinator._config.max_grid_import_w = 22000
        coordinator._solar_hold_delays_deadline_charge = types.MethodType(
            coordinator_methods["_solar_hold_delays_deadline_charge"], coordinator
        )
        held_mask = coordinator_methods["_profit_max_solar_export_slots"](
            coordinator, imports, exports, solar, load, soc, hard_blocks, [True] * slots
        )
        assert held_mask[0]

        def solve(charge_blocks, solar_holds):
            return optimizer.optimize(
                import_prices=imports, export_prices=exports, solar_forecast=solar,
                load_forecast=load, current_soc=soc, schedule_timestamps=timestamps,
                acquisition_cost_kwh=0.12, allow_battery_export=True,
                grid_charge_allowed=[True] * slots, price_valid_slots=[True] * slots,
                block_battery_charge=charge_blocks, profit_max_solar_export_slots=solar_holds,
                export_reserve_floor=0.15,
            )

        held = solve(held_mask, held_mask)

        async def run_optimizer(_reserve, *, charge_blocked_slots, solar_export_slots):
            assert charge_blocked_slots == hard_blocks
            return solve(charge_blocked_slots, solar_export_slots)

        chosen, mask = asyncio.run(coordinator_methods["_check_solar_export_counterfactual"](
            coordinator, held, held_mask, hard_blocks, run_optimizer, None, current_soc=soc
        ))
        assert chosen.objective_value == pytest.approx(held.objective_value, rel=0, abs=1e-6)
        assert held.schedule.actions[0].action == "solar_export"
        assert chosen.schedule.actions[0].battery_charge_w > 100
        assert chosen.schedule.actions[optimizer.pre_window_slot - 1].soc >= target
        assert not any(mask)
        assert coordinator._solar_export_capability_status["post_solve_comparison"]["reason"] == (
            "equivalent_plan_charges_earlier"
        )


@pytest.mark.parametrize("variant", [
    "later_target", "held_misses_target", "target_already_met", "mode_not_converged",
    "no_soc_gain", "grid_charge", "missing_soc", "nonfinite_soc",
])
def test_deadline_preference_requires_native_charge_now_and_both_plans_on_time(
    coordinator_methods, variant
):
    start = datetime(2026, 10, 13, 7, tzinfo=timezone.utc)

    def plan(action, charge_w, levels):
        return SimpleNamespace(
            lp_stats={"mode_converged": True},
            schedule=SimpleNamespace(actions=[
                SimpleNamespace(timestamp=start + timedelta(minutes=5 * i),
                                action=action, battery_charge_w=charge_w, soc=level)
                for i, level in enumerate(levels)
            ]),
        )

    held = plan("solar_export", 0, [0.30, 0.50, 0.50])
    unheld = plan("self_consumption", 1500, [0.35, 0.50, 0.50])
    coordinator = _fake_coordinator()
    coordinator.charge_by_time_enabled = True
    coordinator._optimizer.pre_window_slot = 2
    coordinator._optimizer.pre_window_soc_target = 0.50
    current_soc = 0.30
    prefers = coordinator_methods["_solar_hold_delays_deadline_charge"]
    assert prefers(coordinator, held, unheld, current_soc)

    if variant == "later_target":
        unheld.schedule.actions[1].soc = 0.49
    elif variant == "held_misses_target":
        held.schedule.actions[1].soc = 0.49
    elif variant == "target_already_met":
        current_soc = 0.50
    elif variant == "mode_not_converged":
        unheld.lp_stats["mode_converged"] = False
    elif variant == "no_soc_gain":
        unheld.schedule.actions[0].soc = 0.30
    elif variant == "grid_charge":
        unheld.schedule.actions[0].action = "charge"
    elif variant == "missing_soc":
        held.schedule.actions[0].soc = None
    else:
        unheld.schedule.actions[1].soc = math.nan

    assert not prefers(coordinator, held, unheld, current_soc)


def test_pre_deadline_hold_remains_allowed_when_target_is_unreachable(
    optimizer_module, coordinator_methods
):
    """Do not suppress a hold when hard limits make the target unreachable."""
    coordinator = _fake_coordinator()
    coordinator.charge_by_time_enabled = True
    coordinator._config.max_charge_w = 5000
    coordinator._config.battery_capacity_wh = 1000
    coordinator._config.max_grid_import_w = 10000
    coordinator._optimizer = SimpleNamespace(
        efficiency=EFFICIENCY,
        pre_window_slot=2,
        pre_window_soc_target=1.0,
    )

    held_mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator,
        [0.20, 0.20],
        [0.08, 0.067],
        [5.0, 5.0],
        [1.0, 1.0],
        0.196,
        [False, False],
        [True, True],
    )
    assert held_mask == [True, False]


def test_native_zero_import_cannot_fund_a_profitable_solar_hold(coordinator_methods):
    coordinator = _fake_coordinator()
    args = ([0.20, 0.0], [0.50, 0.0], [5.0, 0.0], [1.0, 1.0], 0.33, [False, False], [True, True])
    assert coordinator_methods['_profit_max_solar_export_slots'](coordinator, *args)[0] is True
    coordinator._local_powerwall_plan_limits = lambda: {'max_grid_import_w': 0}
    assert coordinator_methods['_profit_max_solar_export_slots'](coordinator, *args) == [False, False]


def test_existing_profit_max_uses_otherwise_clipped_solar_as_free_replenishment(coordinator_methods):
    """Keep room for known surplus that cannot reach the configured grid cap."""
    coordinator = _fake_coordinator(export_limit_kw=5.0)
    coordinator._config.max_charge_w = 5000
    coordinator._config.max_grid_export_w = 5000
    mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator,
        [0.30] * 3, [0.10, 0.20, 0.01],
        [4.0, 10.0, 0.0], [0.0] * 3, 0.90,
        [False] * 3, [False] * 3,
    )
    assert mask[0], coordinator._solar_export_capability_status



@pytest.mark.parametrize(
    "capability_cap,slot_cap,source_solar,charge_kw,morning_kw,source_price,blocked,expected",
    [
        (5.0, None, 10.0, 5.0, 4.0, 0.20, False, True),
        (None, 5000, 10.0, 5.0, 4.0, 0.20, False, True),
        (None, None, 10.0, 5.0, 4.0, 0.20, False, False),
        (5.0, 0, 5.0, 5.0, 4.0, 0.20, False, True),
        (5.0, 2000, 5.0, 5.0, 3.0, 0.20, False, True),
        (5.0, None, 5.0, 5.0, 3.0, 0.20, False, False),
        (8.0, None, 10.0, 5.0, 2.0, 0.20, False, True),
        (8.0, None, 10.0, 5.0, 3.0, 0.20, False, False),
        (5.0, None, 20.0, 2.0, 3.0, 0.20, False, True),
        (5.0, None, 10.0, 5.0, 4.0, 0.20, True, False),
        (5.0, None, 10.0, 5.0, 4.0, 0.05, False, True),
    ],
)
def test_clipped_replenishment_respects_limits_and_opportunity_cost(
    coordinator_methods, capability_cap, slot_cap, source_solar, charge_kw,
    morning_kw, source_price, blocked, expected,
):
    coordinator = _fake_coordinator(export_limit_kw=capability_cap)
    coordinator._config.max_charge_w = charge_kw * 1000
    mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator, [0.30] * 3, [0.10, source_price, 0.01],
        [morning_kw, source_solar, 0.0], [0.0] * 3, 0.20,
        [False, blocked, False], [False] * 3,
        [5000, slot_cap, 5000],
    )
    assert mask[0] is expected


@pytest.mark.parametrize("source_price", [0.20, 0.05])
def test_two_holds_share_free_and_priced_replenishment_capacity(
    coordinator_methods, source_price,
):
    coordinator = _fake_coordinator(export_limit_kw=5.0)
    coordinator._config.max_charge_w = 5000
    mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator, [0.30] * 4, [0.10, 0.10, source_price, 0.01],
        [4.0, 4.0, 6.0, 0.0], [0.0] * 4, 0.20,
        [False] * 4, [False] * 4, [5000] * 4,
    )
    # Only 1 kW of the source is free; the remaining 4 kW earns the FiT.
    # When it is cheap enough, the first 4 kW hold consumes 1 free + 3 priced.
    # The second hold cannot reuse that capacity.
    assert mask[:2] == ([False, False] if source_price > 0.10 else [True, False])


def test_committed_clipped_recharge_is_not_itself_held(coordinator_methods):
    coordinator = _fake_coordinator(export_limit_kw=5.0)
    coordinator._config.max_charge_w = 5000
    mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator, [0.30] * 3, [0.10, 0.20, 0.01],
        [4.0, 10.0, 10.0], [0.0] * 3, 0.20,
        [False] * 3, [False] * 3, [5000] * 3,
    )
    assert mask == [True, False, False]
    assert coordinator._solar_export_capability_status["rejection_counts"] == {
        "reserved_clipped_solar_replenishment": 1,
    }


def test_clipping_aware_holds_preserve_headroom_in_full_plan(
    optimizer_module, coordinator_methods,
):
    n = 60
    solar = [10.0] * 12 + [20.0] * 24 + [0.0] * 24
    load = [1.0] * n
    imports = [0.30] * 36 + [0.50] * 24
    exports = [0.10] * 12 + [0.12] * 24 + [0.05] * 24
    coordinator = _fake_coordinator()
    coordinator._config.battery_capacity_wh = 34960
    coordinator._config.max_charge_w = 15000
    mask = coordinator_methods["_profit_max_solar_export_slots"](
        coordinator, imports, exports, solar, load, 0.75,
        [False] * n, [True] * n, [15000] * n,
    )

    def solve(held):
        optimizer = optimizer_module.BatteryOptimizer(
            capacity_wh=34960, max_charge_w=15000, max_discharge_w=15000,
            max_grid_export_w=15000, efficiency=EFFICIENCY, backup_reserve=0.10,
        )
        return optimizer.optimize(
            imports, exports, solar, load, 0.75, allow_battery_export=False,
            block_battery_charge=held, profit_max_solar_export_slots=held,
        )

    held = solve(mask)
    unheld = solve([False] * n)
    assert held.feasible and unheld.feasible
    assert held.solver_used == unheld.solver_used == "highs"
    assert any(mask[:12])
    morning = held.schedule.actions[:12]
    assert morning[0].action == "solar_export"
    assert morning[0].battery_charge_w == 0
    assert morning[-1].soc < 0.90
    assert any(action.battery_charge_w > 0 for action in held.schedule.actions[12:36])
    assert held.objective_value <= unheld.objective_value + 1e-6
    # The LP already knows how to preserve headroom. The selector must make
    # that choice executable as an explicit charge hold, without worsening it.
    assert sum(held.solar_curtailment_w) == pytest.approx(0)
    assert sum(unheld.solar_curtailment_w) == pytest.approx(0)
    assert morning[0].soc == pytest.approx(0.75)

    async def run_optimizer(reserve, *, charge_blocked_slots, solar_export_slots):
        return solve(charge_blocked_slots)

    revised = coordinator_methods["_revise_solar_export_holds"](
        coordinator, held, imports, exports, mask,
    )
    assert revised == mask
    chosen, chosen_mask = asyncio.run(
        coordinator_methods["_check_solar_export_counterfactual"](
            coordinator, held, mask, [False] * n, run_optimizer, 0.10,
        )
    )
    assert chosen_mask == mask
    assert chosen.schedule.actions[0].action == "solar_export"
    assert chosen is held


@pytest.mark.parametrize("site_cap_w,slot_caps", [
    (4500, None),
    (None, [4500] * 24),
])
def test_hold_never_wastes_its_own_solar_above_the_export_cap(
    coordinator_methods, site_cap_w, slot_caps,
):
    """Ticket 233: flat 3c FiT, 4.5 kW cap, surplus already above the cap.

    Each hold was funded by later solar above the cap, but blocked charging
    from the same kind of solar now. The first slot was chosen on every
    five-minute replan, so the battery never reached its charging slots.
    """
    n = 24
    coordinator = _fake_coordinator(export_limit_kw=18.0)
    coordinator._config.max_grid_export_w = site_cap_w
    args = ([0.3212] * n, [0.03] * n)
    tail = ([0.5] * n, 0.27, [False] * n, [False] * n, slot_caps)
    select = coordinator_methods["_profit_max_solar_export_slots"]

    assert select(coordinator, *args, [7.0] * n, *tail) == [False] * n
    status = coordinator._solar_export_capability_status
    assert status["current_slot"]["reason"] == "insufficient_cheaper_replenishment"

    # Exporting a surplus the cap can carry, ahead of clipped solar, still pays.
    below_cap_now = [4.0] + [9.0] * (n - 1)
    assert select(coordinator, *args, below_cap_now, *tail) == [True] + [False] * (n - 1)

    # So does a genuinely better price now, after counting the wasted part.
    def first(price):
        return select(
            coordinator, args[0], [price] + [0.03] * (n - 1), [7.0] * n, *tail
        )[0]

    assert first(0.33) is True
    assert first(0.04) is False  # 4.5 of 6.5 kW exported: worth 2.8c, below 3c
