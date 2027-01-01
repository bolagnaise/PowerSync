"""Auto-Apply eases its export floor before a cheap or free refill window."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "optimization"
    / "pre_refill_floor.py"
)
_SPEC = importlib.util.spec_from_file_location("pre_refill_floor_under_test", _PATH)
assert _SPEC and _SPEC.loader
prf = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = prf
_SPEC.loader.exec_module(prf)

AEST = timezone(timedelta(hours=10))
STEP = timedelta(minutes=5)
DT = 5 / 60


def _local_day(ts):
    if not isinstance(ts, datetime) or ts.tzinfo is None:
        return None
    return ts.astimezone(AEST).date()


def _day(start: datetime, end: datetime, *, free=(11, 14), price=0.30, free_price=0.0,
         planned_charge=None):
    """Slots from start to end, free import between the given local hours."""
    actions, prices = [], []
    ts = start
    while ts < end:
        hour = ts.astimezone(AEST).hour
        in_free = free[0] <= hour < free[1]
        charge = planned_charge(ts) if planned_charge else False
        actions.append(SimpleNamespace(
            timestamp=ts,
            action="charge" if charge else "self_consumption",
            battery_charge_w=5000.0 if charge else 0.0,
            soc=None,
        ))
        prices.append(free_price if in_free else price)
        ts += STEP
    return actions, prices


def _index(actions, hour, minute=0):
    for idx, action in enumerate(actions):
        local = action.timestamp.astimezone(AEST)
        if (local.hour, local.minute) == (hour, minute):
            return idx
    raise AssertionError(f"no slot at {hour}:{minute:02d}")


def _plan(actions, prices, **overrides):
    kwargs = dict(
        actions=actions,
        net_import_prices=prices,
        grid_charge_ok=[True] * len(actions),
        load_kw=[0.5] * len(actions),
        solar_kw=[0.0] * len(actions),
        applied_floor=0.50,
        minimum_floor=0.23,
        capacity_kwh=20.0,
        max_charge_kw=5.0,
        max_grid_import_kw=None,
        efficiency=0.95,
        interval_hours=DT,
        refill_target=1.0,
        local_day=_local_day,
    )
    kwargs.update(overrides)
    return prf.build_pre_refill_floor_plan(**kwargs)


def test_ratall_case_eases_morning_floor_to_what_the_window_can_refill():
    """20 kWh, 5 kW, free 11:00-14:00: the floor drops from 50% to ~34%."""
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10))
    plan = _plan(actions, prices)

    assert plan is not None
    window_start = _index(actions, 11)
    assert [(w.start, w.end) for w in plan.windows] == [
        (window_start, _index(actions, 14))
    ]
    refill_floor = 1.0 - 5.0 * 0.95 * 3 / 20.0 + prf.REFILL_MARGIN
    assert plan.windows[0].refill_floor == pytest.approx(refill_floor)
    # The last slot before the window may end at the refill floor.
    assert plan.floors[window_start - 1] == pytest.approx(refill_floor)
    # At 10:00 it also covers the 55 minutes of home load still to come.
    hour_earlier = plan.floors[_index(actions, 10, 0)]
    assert hour_earlier == pytest.approx(refill_floor + 0.5 * (55 / 60) / (20 * 0.95), abs=1e-6)
    # The window and everything after it keep the normal Auto-Apply floor.
    assert all(value == 0.50 for value in plan.floors[window_start:])
    # Only lowers, never below the user's minimum.
    assert all(0.23 <= value <= 0.50 for value in plan.floors)
    assert plan.solve_reserve == pytest.approx(refill_floor)


def test_previous_evening_keeps_the_overnight_floor():
    start = datetime(2026, 12, 12, 18, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=20))
    plan = _plan(actions, prices)

    assert plan is not None
    midnight = _index(actions, 0, 0)
    assert all(value == 0.50 for value in plan.floors[:midnight])
    eased = plan.eased_slots(0.50)
    assert eased and min(eased) >= midnight


def test_floor_slides_up_with_distance_and_stops_at_the_applied_floor():
    start = datetime(2026, 12, 13, 0, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=15))
    plan = _plan(actions, prices, load_kw=[1.0] * len(actions))

    assert plan is not None
    eased = plan.eased_slots(0.50)
    window_start = _index(actions, 11)
    assert eased == list(range(eased[0], window_start))
    assert eased[0] > 0  # far enough back the overnight bridge wins
    values = [plan.floors[idx] for idx in eased]
    assert values == sorted(values, reverse=True)


def test_window_too_small_to_refill_leaves_the_floor_alone():
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10))
    assert _plan(actions, prices, max_charge_kw=1.5) is None


def test_grid_charge_cap_is_the_refill_target():
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10))
    plan = _plan(actions, prices, refill_target=0.80)

    assert plan is not None
    window_start = _index(actions, 11)
    # 0.80 - 0.7125 + 0.05 is below the minimum, so the minimum holds.
    assert plan.floors[window_start - 1] == pytest.approx(0.23)
    assert plan.windows[0].refill_target == pytest.approx(0.80)


def test_user_minimum_is_never_crossed():
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10))
    plan = _plan(actions, prices, minimum_floor=0.45)

    assert plan is not None
    assert min(plan.floors) == pytest.approx(0.45)


def test_grid_import_limit_shares_the_connection_with_home_load():
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10))
    plan = _plan(actions, prices, max_grid_import_kw=5.0, load_kw=[1.0] * len(actions))

    assert plan is not None
    expected = 1.0 - 4.0 * 0.95 * 3 / 20.0 + prf.REFILL_MARGIN
    assert plan.windows[0].refill_floor == pytest.approx(expected)


def test_no_window_when_grid_charging_is_not_allowed_there():
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10))
    assert _plan(actions, prices, grid_charge_ok=[False] * len(actions)) is None


def test_planned_cheap_charge_widens_to_equal_prices():
    """Amber-style: the plan charges 12-13 in a 10c dip that runs 11-14."""
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)

    def _charging(ts):
        return 12 <= ts.astimezone(AEST).hour < 13

    actions, prices = _day(
        start, start + timedelta(hours=10), free_price=0.10, planned_charge=_charging,
    )
    windows = prf.find_refill_windows(
        actions=actions,
        net_import_prices=prices,
        grid_charge_ok=[True] * len(actions),
    )
    assert windows == [(_index(actions, 11), _index(actions, 14))]


def test_dearer_slots_are_not_refill_windows():
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10), free_price=0.30)
    assert prf.find_refill_windows(
        actions=actions,
        net_import_prices=prices,
        grid_charge_ok=[True] * len(actions),
    ) == []


def _with_soc(actions, soc_by_index):
    return [
        SimpleNamespace(**{**vars(action), "soc": soc_by_index.get(idx, 0.6)})
        for idx, action in enumerate(actions)
    ]


def test_plan_meets_refill_requires_the_target_when_the_dip_is_used():
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10))
    plan = _plan(actions, prices)
    window = plan.windows[0]
    dipped = {window.start - 1: 0.36}

    short = _with_soc(actions, {**dipped, window.end - 1: 0.90})
    assert not prf.plan_meets_refill(plan, short, 0.50)

    full = _with_soc(actions, {**dipped, window.end - 1: 0.99})
    assert prf.plan_meets_refill(plan, full, 0.50)

    # A plan that never dips below the normal floor is not held to the target.
    unused = _with_soc(actions, {window.end - 1: 0.70})
    assert prf.plan_meets_refill(plan, unused, 0.50)


# --- coordinator: live export guard follows the committed eased floor ---


@pytest.fixture()
def opt_module():
    from test_battery_export_allowed_slots import opt_module as fixture  # noqa: PLC0415

    generator = fixture.__wrapped__()
    module = next(generator)
    try:
        yield module
    finally:
        generator.close()


def test_live_guard_and_bridged_battery_follow_the_eased_floor(opt_module):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator._config = SimpleNamespace(backup_reserve=0.50, interval_minutes=5)
    coordinator._calibration_reserve_override = None
    coordinator._auto_apply_reserve_enabled = True
    coordinator._manual_backup_reserve = 0.23
    coordinator._startup_backup_reserve = 20
    synced: list[float] = []
    coordinator.energy_coordinator = SimpleNamespace(set_min_soc_pct=synced.append)

    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)
    actions, prices = _day(start, start + timedelta(hours=10))
    plan = _plan(actions, prices)
    schedule = SimpleNamespace(actions=actions)
    coordinator._commit_pre_refill_export_floors(plan, schedule, None)

    before_window = actions[_index(actions, 10, 55)]
    in_window = actions[_index(actions, 12, 0)]
    eased = coordinator._force_discharge_reserve_floor(before_window)
    assert eased == pytest.approx(plan.windows[0].refill_floor)
    assert synced[-1] == pytest.approx(eased * 100)
    assert coordinator._force_discharge_reserve_floor(in_window) == pytest.approx(0.50)
    assert synced[-1] == pytest.approx(50.0)
    # No action means a plan-wide caller: it keeps the normal floor.
    assert coordinator._force_discharge_reserve_floor() == pytest.approx(0.50)
    status = coordinator._pre_refill_export_floor_status
    assert status["refill_target_percent"] == 100

    # Raising the minimum takes effect before the next plan replaces this one.
    coordinator._manual_backup_reserve = 0.45
    assert coordinator._force_discharge_reserve_floor(before_window) == pytest.approx(0.45)
    coordinator._manual_backup_reserve = 0.23

    coordinator._commit_pre_refill_export_floors(None, schedule, None)
    assert coordinator._force_discharge_reserve_floor(before_window) == pytest.approx(0.50)
    assert coordinator._pre_refill_export_floor_status is None


# --- solver: per-slot eased floors let the morning export, then refill ---


def test_solver_exports_before_free_window_only_with_eased_floors():
    import importlib  # noqa: PLC0415

    import test_schedule_soc_export_floor_clamp as harness  # noqa: PLC0415

    saved = {name: sys.modules.get(name) for name in harness._STUB_MODULE_NAMES}
    try:
        for name in harness._STUB_MODULE_NAMES:
            sys.modules.pop(name, None)
        harness._install_stubs()
        module = importlib.import_module("power_sync.optimization.battery_optimizer")

        def _optimizer(reserve):
            optimizer = module.BatteryOptimizer(
                capacity_wh=20000, max_charge_w=5000, max_discharge_w=5000,
                backup_reserve=reserve, interval_minutes=5, horizon_hours=8,
            )
            optimizer.update_hardware_reserve(0.20)
            return optimizer

        n = 96  # 08:00-16:00, free import 11:00-14:00
        free = range(36, 72)
        inputs = dict(
            import_prices=[0.0 if idx in free else 0.30 for idx in range(n)],
            export_prices=[0.08 if idx < 36 else 0.05 for idx in range(n)],
            solar_forecast=[0.0] * n,
            load_forecast=[0.5] * n,
            current_soc=0.48,
            allow_battery_export=True,
            allow_grid_charge=True,
        )
        flat = _optimizer(0.50).optimize(**inputs)
        refill_floor = 1.0 - 5.0 * 0.95 * 3 / 20.0 + prf.REFILL_MARGIN
        eased_floors = [
            refill_floor + 0.5 * ((35 - idx) * 5 / 60) / (20 * 0.95) if idx < 36 else 0.50
            for idx in range(n)
        ]
        eased = _optimizer(min(eased_floors)).optimize(
            **inputs, export_reserve_floor=eased_floors,
        )

        def _exports(result):
            return sum(
                1 for action in result.schedule.actions[:36]
                if action.action in ("export", "discharge")
            )

        assert flat.feasible and eased.feasible
        assert _exports(flat) == 0
        assert _exports(eased) > 0
        assert eased.schedule.actions[35].soc >= refill_floor - 0.005
        assert eased.schedule.actions[71].soc == pytest.approx(1.0, abs=0.01)
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


# --- Spread Export keeps each slot's eased floor ---


@pytest.fixture()
def spread_module():
    from test_spread_export_charge_preservation import opt_module as fixture  # noqa: PLC0415

    generator = fixture.__wrapped__()
    module = next(generator)
    try:
        yield module
    finally:
        generator.close()


def test_spread_export_reaches_the_eased_floor_just_before_the_window(spread_module):
    from test_spread_export_charge_preservation import _coordinator  # noqa: PLC0415

    coordinator = _coordinator(spread_module, "octopus")
    coordinator.battery_system = "goodwe"  # target-export-power brand
    coordinator._config.spread_export_enabled = True
    coordinator._config.max_discharge_w = 5000
    coordinator._config.max_grid_export_w = 5000
    coordinator._config.battery_capacity_wh = 20000
    coordinator._optimizer = SimpleNamespace(efficiency=0.95)

    start = datetime(2026, 12, 13, 10, 0, tzinfo=AEST)
    slots = 12
    eased = [0.34 + 0.5 * ((slots - 1 - idx) * 5 / 60) / (20 * 0.95) for idx in range(slots)]
    # LP plan: self-use from 44.5%, then a 4.5 kW burst in the last four slots.
    soc = 0.445
    actions = []
    for idx in range(slots):
        burst = idx >= slots - 4
        discharge_w = 4500.0 if burst else 0.0
        soc -= (discharge_w + 500.0) / 1000 * (5 / 60) / 0.95 / 20
        actions.append(spread_module.ScheduleAction(
            timestamp=start + timedelta(minutes=5 * idx),
            action="export" if burst else "self_consumption",
            power_w=discharge_w,
            soc=round(soc, 4),
            battery_charge_w=0.0,
            battery_discharge_w=discharge_w + 500.0,
        ))
    assert actions[-1].soc == pytest.approx(0.34, abs=0.01)
    schedule = spread_module.OptimizationSchedule(
        actions=actions, predicted_cost=0, predicted_savings=0, last_updated=start,
    )

    spread = coordinator._spread_export_schedule(
        schedule, [True] * slots, export_reserve_floor=eased, export_prices=[0.08] * slots,
    )

    exported_wh = sum(a.power_w for a in spread.actions if a.action == "export") * (5 / 60)
    planned_wh = sum(a.power_w for a in actions) * (5 / 60)
    # A window-wide maximum floor would cut this to about two thirds.
    assert exported_wh >= 0.95 * planned_wh
    assert spread.actions[-1].soc == pytest.approx(eased[-1], abs=0.005)
    for action, floor in zip(spread.actions, eased):
        if action.action == "export" and action.soc is not None:
            assert action.soc >= floor - 0.005


def test_cheaper_free_segment_joins_a_later_planned_charge():
    start = datetime(2026, 12, 13, 6, 0, tzinfo=AEST)

    def _charging(ts):
        return 12 <= ts.astimezone(AEST).hour < 14

    actions, prices = _day(start, start + timedelta(hours=10), free=(11, 12),
                           planned_charge=_charging)
    for idx, action in enumerate(actions):
        if 12 <= action.timestamp.astimezone(AEST).hour < 14:
            prices[idx] = 0.10
    assert prf.find_refill_windows(
        actions=actions, net_import_prices=prices, grid_charge_ok=[True] * len(actions),
    ) == [(_index(actions, 11), _index(actions, 14))]
    plan = _plan(actions, prices)
    assert plan is not None
    assert plan.windows[0].refill_floor == pytest.approx(1.0 - 0.7125 + prf.REFILL_MARGIN)


# --- overnight: the applied floor falls with the home load still to come ---


def _overnight_floors(**overrides):
    # 19:00 to 09:00, 0.78 kW home load, solar surplus from 07:00.
    start = datetime(2026, 12, 13, 19, 0, tzinfo=AEST)
    slots = 14 * 12
    actions = [
        SimpleNamespace(
            timestamp=start + timedelta(minutes=5 * idx),
            action="self_consumption", battery_charge_w=0.0,
        )
        for idx in range(slots)
    ]
    values = dict(
        actions=actions,
        load_kw=[0.78] * slots,
        solar_kw=[3.0 if idx >= 144 else 0.0 for idx in range(slots)],
        applied_floor=0.30,
        minimum_floor=0.15,
        capacity_kwh=54.0,
        efficiency=0.95,
        interval_hours=5 / 60,
    )
    values.update(overrides)
    return prf.build_home_load_floor_slots(**values)


def test_ticket_244_later_windows_only_keep_the_load_still_to_come():
    floors = _overnight_floors()

    def _at(hours_after_seven_pm):
        return floors[int(hours_after_seven_pm * 12) - 1]

    assert _at(1) == pytest.approx(0.30)  # capped at the applied floor
    assert _at(9.25) == pytest.approx(0.20)  # 04:15, 15% + 4.2% up
    assert _at(12) == pytest.approx(0.15)  # the last slot before solar
    assert all(0.15 - 1e-9 <= floor <= 0.30 for floor in floors)
    assert floors[:144] == sorted(floors[:144], reverse=True)
    assert floors[144:] == [0.30] * 24  # charging slots keep the applied floor


def test_overnight_floor_is_unchanged_without_a_later_charge_or_a_raise():
    assert _overnight_floors(solar_kw=[0.0] * 168) is None
    assert _overnight_floors(applied_floor=0.15) is None
    assert _overnight_floors(actions=[]) is None


@pytest.mark.parametrize(("auto_apply", "manual", "hardware", "expected"), [
    (True, 0.15, 0.0, 0.15), (True, 0.05, 0.20, 0.20),
    (True, None, 0.0, None), (False, 0.15, 0.0, None),
])
def test_reservation_base_is_the_users_minimum_only_under_auto_apply(
    opt_module, auto_apply, manual, hardware, expected,
):
    coordinator = opt_module.OptimizationCoordinator.__new__(
        opt_module.OptimizationCoordinator
    )
    coordinator._auto_apply_reserve_enabled = auto_apply
    coordinator._manual_backup_reserve = manual
    coordinator._startup_backup_reserve = hardware * 100
    assert coordinator._auto_apply_reservation_base() == expected
