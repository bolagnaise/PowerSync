"""Near-term plan repair against fresh 5-minute prices on slow hosts.

A full 48-hour solve can take minutes on small Home Assistant hosts. Two
contracts keep decisions current anyway:

* a price interval that arrives while another solve holds the lock is queued
  and re-solved afterwards, never dropped;
* the committed plan's next two hours are repaired against the live price
  without leaving the plan's end state, EV charging or Cost Neutral exports.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from test_battery_optimizer_export_guard import (
    _SENTINEL,
    _STUB_MODULE_NAMES as _OPTIMIZER_STUBS,
    _install_stubs as _install_optimizer_stubs,
)
from test_disable_and_double_command import (  # noqa: F401 - pytest fixture
    _price_update_coordinator,
    opt_module,
)

T0 = datetime(2026, 5, 4, 0, 0, tzinfo=timezone.utc)
SLOTS = 72


@pytest.fixture()
def modules():
    names = (*_OPTIMIZER_STUBS, "power_sync.optimization.near_term")
    saved = {name: sys.modules.get(name, _SENTINEL) for name in names}
    for name in names:
        sys.modules.pop(name, None)
    _install_optimizer_stubs()
    optimizer = importlib.import_module("power_sync.optimization.battery_optimizer")
    near_term = importlib.import_module("power_sync.optimization.near_term")
    try:
        yield SimpleNamespace(optimizer=optimizer, near_term=near_term)
    finally:
        for name in names:
            if saved[name] is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved[name]


def _row(channel, start, minutes, cents, *, current=False):
    return {
        "type": "CurrentInterval" if current else "ForecastInterval",
        "channelType": channel,
        "nemTime": (start + timedelta(minutes=minutes)).isoformat(),
        "duration": minutes,
        "perKwh": cents,
    }


def _rows(feed_in_now, *, import_now=30.0, minutes=5):
    return [
        _row("general", T0, minutes, import_now, current=True),
        _row("feedIn", T0, minutes, feed_in_now, current=True),
        _row("general", T0 + timedelta(minutes=minutes), 30, 30.0),
        _row("feedIn", T0 + timedelta(minutes=minutes), 30, -8.0),
    ]


def _plan(modules, *, export=True, soc=0.6, load=1.0):
    optimizer = modules.optimizer.BatteryOptimizer(
        capacity_wh=13500,
        max_charge_w=7000,
        max_discharge_w=7000,
        backup_reserve=0.1,
        interval_minutes=5,
        horizon_hours=SLOTS * 5 // 60,
    )
    timestamps = [T0 + timedelta(minutes=5 * i) for i in range(SLOTS)]
    inputs = dict(
        import_prices=[0.30] * SLOTS,
        export_prices=[0.08] * SLOTS,
        solar_forecast=[0.0] * SLOTS,
        load_forecast=[load] * SLOTS,
        current_soc=soc,
        allow_battery_export=export,
        schedule_timestamps=timestamps,
    )
    result = optimizer.optimize(**inputs)
    assert result.solver_used == "highs" and result.feasible
    return optimizer, inputs, result


def _snapshot(modules, optimizer, inputs, result, **overrides):
    values = dict(
        committed_at=T0,
        interval_minutes=5,
        timestamps=list(inputs["schedule_timestamps"]),
        import_prices=list(inputs["import_prices"]),
        export_prices=list(inputs["export_prices"]),
        solar_kw=list(inputs["solar_forecast"]),
        load_kw=list(inputs["load_forecast"]),
        cost_function="cost",
        acquisition_cost_kwh=0.0,
        battery_export_allowed=inputs["allow_battery_export"],
        battery_charge_blocked=[False] * SLOTS,
        allow_grid_charge=True,
        grid_charge_allowed=[True] * SLOTS,
        priority_export_slots=[False] * SLOTS,
        disable_idle=False,
        grid_export_limits_w=None,
        prevent_simultaneous_grid_flow=False,
        profit_max_solar_export_slots=[False] * SLOTS,
        price_valid_slots=None,
        acquisition_cost_known_zero=False,
        cost_neutral_active=False,
        backup_reserve=result.modeled_backup_reserve,
        export_reserve_floor=result.modeled_export_reserve_floor,
        export_reserve_floor_slots=None,
        pre_window_slot=None,
        pre_window_soc_target=0.0,
        plan_actions=list(result.schedule.actions),
        plan_battery_to_grid_w=list(result.battery_to_grid_w),
        plan_grid_export_w=list(result.grid_export_w),
        price_rows=_rows(-8.0),
        optimizer_template=optimizer,
    )
    values.update(overrides)
    return modules.near_term.NearTermSnapshot(**values)


def _repair(modules, snapshot, live_rows, *, soc=0.6, now=T0 + timedelta(minutes=1)):
    nt = modules.near_term
    inputs = nt.build_near_term_inputs(snapshot, now=now, soc=soc, live_rows=live_rows)
    if inputs is None:
        return None, None
    optimizer = nt.prepare_near_term_optimizer(snapshot, inputs.start, inputs.window)
    result = optimizer.optimize(**inputs.kwargs)
    return inputs, result


def test_live_export_spike_exports_now_and_keeps_the_plan_end_state(modules):
    optimizer, inputs, plan = _plan(modules)
    assert plan.schedule.actions[0].action != "export"
    snapshot = _snapshot(modules, optimizer, inputs, plan)

    repair, result = _repair(modules, snapshot, _rows(-200.0))

    assert modules.near_term.near_term_result_usable(result, repair) is None
    assert repair.window == modules.near_term.NEAR_TERM_WINDOW_SLOTS
    assert repair.export_delta == pytest.approx(1.92)
    assert result.schedule.actions[0].action == "export"
    plan_end = plan.schedule.actions[repair.window - 1].soc
    assert result.schedule.actions[-1].soc >= plan_end - 0.006
    # The template optimizer that produced the committed plan is untouched.
    assert optimizer.terminal_weight == 1.0


def test_price_change_below_threshold_leaves_the_plan_alone(modules):
    optimizer, inputs, plan = _plan(modules)
    snapshot = _snapshot(modules, optimizer, inputs, plan)

    built = modules.near_term.build_near_term_inputs(
        snapshot, now=T0 + timedelta(minutes=1), soc=0.6, live_rows=_rows(-8.3)
    )

    assert built is None


def test_live_price_reaches_only_the_settled_interval(modules):
    optimizer, inputs, plan = _plan(modules)
    snapshot = _snapshot(
        modules, optimizer, inputs, plan, price_rows=_rows(-8.0, minutes=30)
    )

    built = modules.near_term.build_near_term_inputs(
        snapshot,
        now=T0 + timedelta(minutes=12),
        soc=0.6,
        live_rows=_rows(-100.0, minutes=30),
    )

    # Slot 2 (00:10) through 00:30 carry the live 30-minute price; later
    # slots keep the forecast the full plan used.
    assert built.start == 2
    prices = built.kwargs["export_prices"]
    assert prices[:4] == pytest.approx([1.0] * 4)
    assert prices[4:] == pytest.approx([0.08] * (built.window - 4))


def test_cost_neutral_repair_never_adds_battery_export(modules):
    optimizer, inputs, plan = _plan(modules)
    assert max(plan.battery_to_grid_w[:24]) < 100.0
    snapshot = _snapshot(modules, optimizer, inputs, plan, cost_neutral_active=True)

    repair, result = _repair(modules, snapshot, _rows(-200.0))

    assert repair.kwargs["allow_battery_export"] == [False] * repair.window
    assert modules.near_term.near_term_result_usable(result, repair) is None
    assert all(action.action != "export" for action in result.schedule.actions)
    assert max(result.battery_to_grid_w) < 100.0


def test_cost_neutral_export_is_capped_at_the_planned_slot_export(modules):
    optimizer, inputs, plan = _plan(modules)
    battery = [0.0] * SLOTS
    grid = [0.0] * SLOTS
    battery[0] = grid[0] = 2000.0
    snapshot = _snapshot(
        modules, optimizer, inputs, plan,
        cost_neutral_active=True,
        plan_battery_to_grid_w=battery,
        plan_grid_export_w=grid,
    )

    repair, result = _repair(modules, snapshot, _rows(-200.0))

    assert repair.kwargs["allow_battery_export"][:2] == [True, False]
    assert repair.kwargs["grid_export_limits_w"][0] == pytest.approx(2050.0)
    assert result.grid_export_w[0] <= 2050.0 + 1e-6
    assert max(result.battery_to_grid_w[1:]) < 100.0


def test_planned_ev_draw_is_fixed_demand_and_survives_the_patch(modules):
    optimizer, inputs, plan = _plan(modules)
    plan_actions = [
        replace(action, ev_charge_w=7000.0 if index < 6 else 0.0)
        for index, action in enumerate(plan.schedule.actions)
    ]
    snapshot = _snapshot(modules, optimizer, inputs, plan, plan_actions=plan_actions)

    repair, result = _repair(modules, snapshot, _rows(-200.0))
    patched = modules.near_term.patch_schedule(
        replace(plan.schedule, actions=plan_actions),
        plan_actions,
        repair.start,
        result.schedule.actions,
    )

    assert repair.kwargs["load_forecast"][:6] == pytest.approx([8.0] * 6)
    assert repair.kwargs["load_forecast"][6] == pytest.approx(1.0)
    assert [a.ev_charge_w for a in patched.actions[:7]] == [7000.0] * 6 + [0.0]
    assert [a.timestamp for a in patched.actions] == [a.timestamp for a in plan_actions]
    assert patched.actions[repair.window:] == plan_actions[repair.window:]


def test_charge_deadline_moves_with_the_window_or_is_released(modules):
    optimizer, inputs, plan = _plan(modules)
    nt = modules.near_term
    inside = _snapshot(
        modules, optimizer, inputs, plan, pre_window_slot=10, pre_window_soc_target=0.9
    )
    beyond = _snapshot(
        modules, optimizer, inputs, plan, pre_window_slot=60, pre_window_soc_target=0.9
    )

    shifted = nt.prepare_near_term_optimizer(inside, 3, 24)
    released = nt.prepare_near_term_optimizer(beyond, 3, 24)

    assert (shifted.pre_window_slot, shifted.pre_window_soc_target) == (7, 0.9)
    assert (released.pre_window_slot, released.pre_window_soc_target) == (None, 0.0)
    assert shifted.terminal_weight == 0.0 and shifted is not optimizer


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"solver_used": "greedy"}, "solver_greedy"),
        ({"feasible": False}, "infeasible"),
        ({"lp_stats": {"soc_targets_dropped": True}}, "terminal_floor_dropped"),
        ({"lp_stats": {"fallback_reason": "lp_exception"}}, "lp_exception"),
    ],
)
def test_unusable_repairs_are_discarded(modules, change, reason):
    optimizer, inputs, plan = _plan(modules)
    snapshot = _snapshot(modules, optimizer, inputs, plan)
    repair, result = _repair(modules, snapshot, _rows(-200.0))

    assert modules.near_term.near_term_result_usable(replace(result, **change), repair) == reason


def test_repair_missing_the_terminal_floor_is_discarded(modules):
    optimizer, inputs, plan = _plan(modules)
    snapshot = _snapshot(modules, optimizer, inputs, plan)
    repair, result = _repair(modules, snapshot, _rows(-200.0))
    actions = list(result.schedule.actions)
    actions[-1] = replace(actions[-1], soc=repair.terminal_floor - 0.02)

    broken = replace(result, schedule=replace(result.schedule, actions=actions))

    assert modules.near_term.near_term_result_usable(broken, repair) == "terminal_floor_missed"


# --- Coordinator contracts -------------------------------------------------


def test_price_interval_during_a_solve_is_queued_not_dropped(opt_module, monkeypatch):
    async def scenario():
        coordinator, _ = _price_update_coordinator(
            opt_module,
            current_interval_end="2026-09-04T09:45:00+00:00",
            last_generation=None,
        )
        coordinator.hass = SimpleNamespace(
            async_create_background_task=lambda coro, name: asyncio.create_task(coro, name=name)
        )
        clock = [datetime(2026, 9, 4, 9, 41, 30, tzinfo=timezone.utc)]
        monkeypatch.setattr(opt_module.dt_util, "utcnow", lambda: clock[0])
        entered, release = asyncio.Event(), asyncio.Event()
        solves = []

        async def run_optimization(force=False, *, execution_trigger=None):
            rows = coordinator.price_coordinator.data["current"]
            solves.append((rows[0]["nemTime"], force, execution_trigger))
            if len(solves) == 1:
                entered.set()
                await release.wait()
            return True

        coordinator._run_optimization = run_optimization
        coordinator._on_price_update()
        await entered.wait()
        first_task = coordinator._price_reoptimize_task

        # The next interval settles while the first solve is still running.
        clock[0] += timedelta(minutes=4)
        for row in coordinator.price_coordinator.data["current"]:
            row["nemTime"] = "2026-09-04T09:50:00+00:00"
        coordinator._on_price_update()
        coordinator._on_price_update()  # Companion callback for the same interval.
        assert coordinator._price_reoptimize_task is first_task

        release.set()
        await first_task
        assert solves == [
            ("2026-09-04T09:45:00+00:00", True, "price_update"),
            ("2026-09-04T09:50:00+00:00", True, "price_update"),
        ]

        coordinator._enabled = False
        coordinator._on_price_update()
        assert len(solves) == 2

    asyncio.run(scenario())


def _near_term_coordinator(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._enabled = True
    coordinator._near_term_snapshot = object()
    coordinator._optimization_lock = asyncio.Lock()
    coordinator._last_full_cycle_s = 2.0
    scheduled = []

    def schedule(coro, name):
        coro.close()
        scheduled.append(name)
        return SimpleNamespace(done=lambda: False)

    coordinator.hass = SimpleNamespace(async_create_background_task=schedule)
    return coordinator, scheduled


def test_near_term_refresh_waits_for_a_busy_or_slow_full_solve(opt_module):
    async def scenario():
        coordinator, scheduled = _near_term_coordinator(opt_module)

        coordinator._schedule_near_term_refresh()
        assert scheduled == []  # A fast idle host just runs the full solve.

        await coordinator._optimization_lock.acquire()
        coordinator._schedule_near_term_refresh()
        coordinator._schedule_near_term_refresh()  # Coalesced into the same task.
        assert scheduled == ["powersync_near_term_refresh"]

        coordinator._optimization_lock.release()
        coordinator._near_term_task = None
        coordinator._last_full_cycle_s = 45.0
        coordinator._schedule_near_term_refresh()
        assert scheduled == ["powersync_near_term_refresh"] * 2

        coordinator._near_term_task = None
        coordinator._near_term_snapshot = None
        coordinator._schedule_near_term_refresh()
        assert len(scheduled) == 2

    asyncio.run(scenario())


def _applying_coordinator(opt_module, modules_ns, monkeypatch, *, on_solve=None):
    # The coordinator fixture stubs the solver; plan with the real one.
    optimizer, inputs, plan = _plan(modules_ns)
    snapshot = _snapshot(modules_ns, optimizer, inputs, plan, plan_revision=4)
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._enabled = True
    coordinator._near_term_snapshot = snapshot
    coordinator._plan_revision = 4
    coordinator._economic_mode_revision = 0
    coordinator._current_schedule = plan.schedule
    coordinator._last_optimizer_result = plan
    coordinator._energy_telemetry_ready = lambda: True
    coordinator._battery_provenance_is_usable = lambda: False
    coordinator._battery_provenance_solar_kwh = 0.0

    async def battery_state():
        return 0.6, 13500.0

    coordinator._get_battery_state = battery_state
    coordinator.price_coordinator = SimpleNamespace(
        data={"current": _rows(-200.0)[:2], "forecast": _rows(-200.0)[2:]}
    )

    async def executor_job(target):
        result = target()
        if on_solve is not None:
            on_solve(coordinator)
        return result

    coordinator.hass = SimpleNamespace(async_add_executor_job=executor_job)
    monkeypatch.setattr(opt_module.dt_util, "now", lambda: T0 + timedelta(minutes=1))
    return coordinator, plan


def test_applied_repair_replaces_only_the_window(opt_module, modules, monkeypatch):
    async def scenario():
        coordinator, plan = _applying_coordinator(opt_module, modules, monkeypatch)

        assert await coordinator._apply_near_term_refresh(reason="price_update") is True

        actions = coordinator._current_schedule.actions
        assert actions[0].action == "export"
        assert actions[24:] == plan.schedule.actions[24:]
        status = coordinator._near_term_status
        assert status["state"] == "applied"
        assert status["export_price_change_c"] == pytest.approx(192.0)
        result = coordinator._last_optimizer_result
        assert result.schedule is coordinator._current_schedule
        assert result.battery_to_grid_w[0] > 100.0
        assert result.lp_stats["near_term_refresh"] is status
        # The committed full plan is not mutated.
        assert plan.schedule.actions[0].action != "export"

    asyncio.run(scenario())


@pytest.mark.parametrize("planned_c, live_c, free", [(30.0, -0.5, True), (-5.0, 12.0, False)])
def test_repaired_slot_is_free_by_its_live_price(
    opt_module, modules, monkeypatch, planned_c, live_c, free
):
    """ticket-276: import settled at -0.5c within a slot planned at a paid price.

    The repair planned the slot as charge, but the full-Powerwall hold still
    read the superseded price and was skipped, so the battery fed the home.
    """
    async def scenario():
        coordinator, _plan_result = _applying_coordinator(opt_module, modules, monkeypatch)
        snapshot = coordinator._near_term_snapshot
        count = len(snapshot.timestamps)
        # The LP price can carry an adjustment that the tariff does not.
        coordinator._near_term_snapshot = replace(
            snapshot,
            price_rows=_rows(-8.0, import_now=planned_c),
            display_import_prices=[planned_c / 100.0] * count,
        )
        coordinator._config = SimpleNamespace(interval_minutes=5)
        coordinator._pending_price_timestamps = None
        coordinator._last_price_timestamps = list(snapshot.timestamps)
        coordinator._last_display_import_prices = [planned_c / 100.0] * count
        live = _rows(-8.0, import_now=live_c)
        coordinator.price_coordinator.data = {"current": live[:2], "forecast": live[2:]}

        before = coordinator._current_schedule.actions[0]
        assert coordinator._current_import_price_is_free(before) is not free
        assert await coordinator._apply_near_term_refresh(reason="price_update") is True
        current, following = coordinator._current_schedule.actions[:2]
        assert coordinator._current_import_price_is_free(current) is free
        assert coordinator._current_import_price_is_free(following) is not free

        # The next full plan brings its own prices.
        coordinator._plan_revision += 1
        assert coordinator._current_import_price_is_free(current) is not free

    asyncio.run(scenario())


def test_repair_publishes_home_use_without_the_planned_battery_loss(
    opt_module, modules, monkeypatch
):
    async def scenario():
        published = {}
        for loss_kw in (0.0, 0.2):
            coordinator, _plan_result = _applying_coordinator(
                opt_module, modules, monkeypatch
            )
            # The snapshot's 1 kW load already contains the planned loss.
            coordinator._near_term_snapshot = replace(
                coordinator._near_term_snapshot, idle_loss_kw=[loss_kw] * SLOTS
            )
            assert await coordinator._apply_near_term_refresh(reason="price_update")
            published[loss_kw] = coordinator._current_schedule.actions

        with_loss, without = published[0.2], published[0.0]
        assert with_loss[0].action == "export"
        assert with_loss[0].power_w == without[0].power_w
        # The next slot serves the home: 0.8 kW of real use, same charge level.
        assert without[1].battery_discharge_w == pytest.approx(1000.0, abs=0.2)
        assert with_loss[1].battery_discharge_w == pytest.approx(800.0, abs=0.2)
        assert with_loss[1].soc == without[1].soc

    asyncio.run(scenario())


def test_a_newer_full_plan_wins_over_an_in_flight_repair(opt_module, modules, monkeypatch):
    def commit_newer_plan(coordinator):
        coordinator._plan_revision += 1

    async def scenario():
        coordinator, plan = _applying_coordinator(
            opt_module, modules, monkeypatch, on_solve=commit_newer_plan
        )

        assert await coordinator._apply_near_term_refresh(reason="price_update") is False
        assert coordinator._current_schedule is plan.schedule
        assert coordinator._last_optimizer_result is plan

    asyncio.run(scenario())


def test_stale_plan_is_not_repaired(opt_module, modules, monkeypatch):
    async def scenario():
        coordinator, plan = _applying_coordinator(opt_module, modules, monkeypatch)
        monkeypatch.setattr(opt_module.dt_util, "now", lambda: T0 + timedelta(minutes=61))

        assert await coordinator._apply_near_term_refresh(reason="price_update") is False
        assert coordinator._near_term_status == {"state": "skipped", "reason": "plan_too_old"}
        assert coordinator._current_schedule is plan.schedule

    asyncio.run(scenario())


def test_cached_execution_runs_during_a_solve_only_for_a_repair(opt_module):
    async def scenario():
        coordinator = object.__new__(opt_module.OptimizationCoordinator)
        coordinator._enabled = True
        coordinator._executor = object()
        coordinator._optimization_lock = asyncio.Lock()
        await coordinator._optimization_lock.acquire()
        reads = []
        coordinator._get_current_action = lambda: reads.append(True)

        await coordinator._execute_cached_current_action_if_changed()
        assert reads == []
        await coordinator._execute_cached_current_action_if_changed(allow_during_solve=True)
        assert reads == [True]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("attribute", "value", "reason"),
    [
        ("provider", "flow_power", "provider_not_amber"),
        ("battery_system", "amber_smartshift", "amber_smartshift"),
        ("_last_zerohero_bonus_prices", [0.0, 0.1], "provider_quota"),
        ("_calibration_reserve_override", 0.05, "controlled_calibration"),
    ],
)
def test_plans_that_cannot_be_repaired_locally_are_excluded(
    opt_module, attribute, value, reason
):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    provider = value if attribute == "provider" else "amber"
    coordinator._electricity_provider = lambda: provider
    coordinator._should_spread_import_schedule = lambda: False
    coordinator._should_spread_export_schedule = lambda: False
    coordinator._external_energy_resource_config = lambda: None
    coordinator.battery_system = "tesla"
    if attribute != "provider":
        setattr(coordinator, attribute, value)
    result = SimpleNamespace(
        degraded=False, solver_used="highs", feasible=True, free_import_command_slots=[]
    )

    assert coordinator._near_term_exclusion(
        result, manual_control_active=False, calibration_active=False
    ) == reason
    assert coordinator._near_term_exclusion(
        result, manual_control_active=True, calibration_active=False
    ) in {reason, "manual_control"}


def test_queued_price_replan_defers_to_a_queued_settings_replan(opt_module):
    async def scenario():
        coordinator = object.__new__(opt_module.OptimizationCoordinator)
        coordinator._enabled = True
        coordinator._price_replan_pending = True
        coordinator._economic_replan_pending = True
        solves = []

        async def run_optimization(force=False, *, execution_trigger=None):
            solves.append(execution_trigger)

        coordinator._run_optimization = run_optimization
        await coordinator._run_price_updates()
        assert solves == []
        assert coordinator._price_replan_pending is False

        coordinator._economic_replan_pending = False
        coordinator._price_replan_pending = True
        await coordinator._run_price_updates()
        assert solves == ["price_update"]

    asyncio.run(scenario())


@pytest.mark.parametrize("car_w, command_w", [(7200.0, 2400.0), (0.0, 8000.0)])
def test_charge_command_records_when_live_import_room_holds_it_below_plan(
    opt_module, car_w, command_w
):
    # EV control reads this record so a battery PowerSync commanded down beside
    # a charging car is not mistaken for one that cannot take more (ticket 478).
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._config = SimpleNamespace(max_charge_w=21000.0)
    coordinator._supports_target_charge_power = lambda: True
    coordinator._should_spread_import_schedule = lambda: True
    coordinator._current_import_price_is_free = lambda _action: True
    coordinator._home_power_mains_charge_limit_w = lambda: None
    coordinator._effective_charge_and_import_limits = lambda: (21000.0, 12100.0)
    coordinator.energy_coordinator = object()
    coordinator._get_energy_data = lambda: {
        "solar_power": 1.0, "load_power": 3.5 + car_w / 1000,
    }

    assert coordinator._charge_command_power_w(
        SimpleNamespace(power_w=8000.0)
    ) == pytest.approx(command_w)
    _commanded_at, planned, commanded = coordinator._charge_command_import_limit
    assert (planned, commanded) == (8000.0, pytest.approx(command_w))
