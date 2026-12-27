"""Regression tests for EnergyAccumulator period-aware persistence."""

from __future__ import annotations

import ast
import asyncio
import json
from datetime import datetime, timedelta
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


COORDINATOR_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "coordinator.py"
)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.current = now

    def now(self) -> datetime:
        return self.current


class _Store:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = data
        self.delayed_callback = None

    async def async_load(self) -> dict[str, Any] | None:
        return self.data

    async def async_save(self, data: dict[str, Any]) -> None:
        self.data = data

    def async_delay_save(self, callback, _delay: int) -> None:
        self.delayed_callback = callback


class _Logger:
    def __getattr__(self, _name: str):
        return lambda *args, **kwargs: None


class _DebouncedStore(_Store):
    """Model HA Store's public delayed-save contract with a virtual clock.

    Every async_delay_save call moves the deadline. A hard restart retains
    only data that actually reached disk, unlike the simple callback fake.
    """

    def __init__(self, clock, data=None):
        super().__init__(data)
        self.clock = clock
        self.deadline = None
        self.writes = []

    def async_delay_save(self, callback, delay):
        super().async_delay_save(callback, delay)
        self.deadline = self.clock.current + timedelta(seconds=delay)

    def run_due(self):
        if self.deadline is not None and self.clock.current >= self.deadline:
            callback = self.delayed_callback
            self.deadline = None
            self.delayed_callback = None
            self.data = callback()
            self.writes.append(self.data)

    async def async_save(self, data):
        self.deadline = None
        self.delayed_callback = None
        await super().async_save(data)
        self.writes.append(data)


def _price_coverage_schema() -> int:
    """Read the shipped coverage-schema marker instead of pinning a copy."""
    tree = ast.parse(COORDINATOR_PATH.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name)
            and target.id == "ENERGY_ACC_PRICE_COVERAGE_SCHEMA"
            for target in node.targets
        ):
            return int(ast.literal_eval(node.value))
    raise AssertionError("ENERGY_ACC_PRICE_COVERAGE_SCHEMA not found")


def _load_accumulator(clock: _Clock):
    """Extract EnergyAccumulator without importing Home Assistant."""
    tree = ast.parse(COORDINATOR_PATH.read_text())
    class_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "EnergyAccumulator"
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            class_node,
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    namespace: dict[str, Any] = {
        "Any": Any,
        "Store": _Store,
        "HomeAssistant": object,
        "ENERGY_ACC_SAVE_DELAY": 300,
        "ENERGY_ACC_PRICE_COVERAGE_SCHEMA": _price_coverage_schema(),
        "dt_util": SimpleNamespace(now=clock.now),
        "math": math,
        "_LOGGER": _Logger(),
    }
    exec(compile(module, str(COORDINATOR_PATH), "exec"), namespace)
    return namespace["EnergyAccumulator"]


def _new_accumulator(clock: _Clock, store: _Store | None = None):
    accumulator = _load_accumulator(clock)(None)
    accumulator._store = store
    return accumulator


def test_delayed_save_keeps_yesterday_date_after_midnight():
    clock = _Clock(datetime(2026, 6, 30, 23, 59, 0))
    store = _Store()
    accumulator = _new_accumulator(clock, store)

    accumulator.update(0.0, 0.0, 0.0, 0.0)
    clock.current = datetime(2026, 6, 30, 23, 59, 30)
    accumulator.update(2.0, 0.0, 0.0, 2.0)
    assert store.delayed_callback is not None

    # The coalesced callback runs after local midnight, but the totals still
    # belong to the June 30 update period.
    clock.current = datetime(2026, 7, 1, 0, 1, 0)
    persisted = store.delayed_callback()
    assert persisted["date"] == "2026-06-30"
    assert persisted["month"] == "2026-06"
    assert persisted["solar_kwh"] > 0


@pytest.mark.parametrize("grid_kw,buy,sell", [(-12.0, 0.30, 0.25), (12.0, -0.25, 0.05)])
def test_continuous_amber_cost_updates_checkpoint_before_hard_restart(grid_kw, buy, sell):
    """Regular telemetry must not defer every write until graceful shutdown."""
    clock = _Clock(datetime(2026, 11, 6, 18, 0))
    store = _DebouncedStore(clock)
    accumulator = _new_accumulator(clock, store)
    accumulator.update(0.0, grid_kw, 0.0, 1.0, buy, sell)

    # Poll for 20 minutes without pausing. Run due timers between polls, as
    # HA's event loop does; neither unload nor final-write is invoked.
    for _ in range(40):
        clock.current += timedelta(seconds=30)
        store.run_due()
        accumulator.update(0.0, grid_kw, 0.0, 1.0, buy, sell)

    assert len(store.writes) >= 3
    saved = store.data
    live = accumulator.as_dict()
    restored = _new_accumulator(clock, _Store(saved))
    asyncio.run(restored.async_restore())
    recovered = restored.as_dict()
    # At most one five-minute checkpoint window may be missing. Both export
    # income and negative import prices can make the day's net cost negative.
    for key in ("import_cost_today", "export_earnings_today", "mtd_import_cost", "mtd_export_earnings"):
        assert recovered[key] == saved[key]
        assert abs(live[key] - recovered[key]) <= 0.25 + 1e-4
    assert saved["date"] == "2026-11-06"
    assert saved["month"] == "2026-11"
    # The first new sample must preserve recovered daily and monthly costs.
    restored.update(0.0, grid_kw, 0.0, 1.0, buy, sell)
    assert restored.as_dict() == recovered


def test_explicit_flush_allows_next_periodic_checkpoint():
    clock = _Clock(datetime(2026, 11, 6, 18, 0))
    store = _DebouncedStore(clock)
    accumulator = _new_accumulator(clock, store)
    accumulator.update(0.0, -12.0, 0.0, 1.0, 0.30, 0.25)
    clock.current += timedelta(seconds=30)
    accumulator.update(0.0, -12.0, 0.0, 1.0, 0.30, 0.25)
    asyncio.run(accumulator.async_flush())
    flushed_earnings = store.data["export_earnings_today"]
    for _ in range(12):
        clock.current += timedelta(seconds=30)
        store.run_due()
        accumulator.update(0.0, -12.0, 0.0, 1.0, 0.30, 0.25)
    assert len(store.writes) == 2
    assert store.data["export_earnings_today"] > flushed_earnings


def test_energy_checkpoints_with_upstream_ha_storage_methods(tmp_path):
    """Use the existing verbatim HA Store fixture and a real JSON disk file."""
    from test_optimizer_persistence_cadence import _environment

    async def run():
        storage, hass, _ = _environment(tmp_path, upstream=True)
        store = storage._cost_store
        start = datetime(2026, 11, 6, 18, 0)
        clock = _Clock(start)
        accumulator = _new_accumulator(clock, store)
        for second in range(0, 1201, 30):
            clock.current = start + timedelta(seconds=second)
            await hass.loop.advance(second)
            accumulator.update(0.0, -12.0, 0.0, 1.0, 0.30, 0.25)
        assert [second for second, _ in store.writes] == [330, 630, 930]
        saved = json.loads(store.path.read_text())["data"]
        assert saved["export_earnings_today"] == pytest.approx(0.75)
        assert saved["mtd_export_earnings"] == pytest.approx(0.75)
        restored = _new_accumulator(clock, _Store(saved))
        await restored.async_restore()
        assert restored.as_dict()["export_earnings_today"] == 0.75

    asyncio.run(run())


def test_flush_then_restore_drops_stale_day_before_first_update():
    clock = _Clock(datetime(2026, 6, 30, 23, 59, 0))
    store = _Store()
    accumulator = _new_accumulator(clock, store)
    accumulator.update(0.0, 0.0, 0.0, 0.0)
    accumulator.solar_kwh = 5.0

    # Unload just after midnight before a new telemetry update arrives.
    clock.current = datetime(2026, 7, 1, 0, 1, 0)
    asyncio.run(accumulator.async_flush())
    assert store.data["date"] == "2026-06-30"

    restored = _new_accumulator(clock, store)
    asyncio.run(restored.async_restore())
    assert restored.solar_kwh == 0.0
    assert restored._last_date is None

    # The first new-day update starts a fresh accumulator; stale June totals
    # cannot reappear through restore bookkeeping.
    restored.update(0.0, 0.0, 0.0, 0.0)
    assert restored.solar_kwh == 0.0
    assert restored._last_date == clock.current.date()


def test_restore_marks_current_period_and_month_rollover_uses_year():
    clock = _Clock(datetime(2026, 12, 31, 23, 59, 0))
    stored = {
        "date": "2026-12-31",
        "month": "2026-12",
        "solar_kwh": 3.0,
        "mtd_solar_kwh": 8.0,
    }
    restored = _new_accumulator(clock, _Store(stored))
    asyncio.run(restored.async_restore())
    assert restored._last_date == clock.current.date()
    assert restored._last_month == "2026-12"
    restored.update(0.0, 0.0, 0.0, 0.0)
    assert restored.solar_kwh == 3.0

    # A December-to-January update clears the old MTD bucket, including when
    # the month number would otherwise be ambiguous across years.
    restored.mtd_solar_kwh = 8.0
    clock.current = datetime(2027, 1, 1, 0, 1, 0)
    restored.update(0.0, 0.0, 0.0, 0.0)
    assert restored.mtd_solar_kwh == 0.0
    assert restored._last_month == "2027-01"


def test_missing_home_load_still_tracks_export_energy_and_earnings():
    """Ticket #336: uncertain EV attribution must only withhold Home Load."""
    clock = _Clock(datetime(2026, 8, 17, 17, 0, 0))
    accumulator = _new_accumulator(clock)

    accumulator.update(0.0, 0.0, 0.0, None, 0.53, 0.26)
    clock.current = datetime(2026, 8, 17, 17, 5, 0)
    accumulator.update(0.0, -12.0, 12.0, None, 0.53, 0.26)
    summary = accumulator.as_dict()

    assert summary["grid_export_today_kwh"] == 1.0
    assert summary["export_earnings_today"] == 0.26
    assert summary["export_earnings_coverage"] == "complete"
    assert summary["load_today_kwh"] == 0.0
    assert summary["avg_cost_per_kwh_today"] is None


def test_missing_export_price_marks_earnings_as_partial():
    clock = _Clock(datetime(2026, 8, 17, 17, 0, 0))
    accumulator = _new_accumulator(clock)

    accumulator.update(0.0, 0.0, 0.0, 1.0, 0.53, None)
    clock.current = datetime(2026, 8, 17, 17, 5, 0)
    accumulator.update(0.0, -12.0, 12.0, 1.0, 0.53, None)
    summary = accumulator.as_dict()

    assert summary["grid_export_today_kwh"] == 1.0
    assert summary["export_earnings_today"] is None
    assert summary["export_earnings_coverage"] == "partial"


def test_nonfinite_export_price_marks_earnings_as_partial():
    clock = _Clock(datetime(2026, 8, 17, 17, 0, 0))
    accumulator = _new_accumulator(clock)

    accumulator.update(0.0, 0.0, 0.0, 1.0, 0.53, float("nan"))
    clock.current = datetime(2026, 8, 17, 17, 5, 0)
    accumulator.update(0.0, -12.0, 12.0, 1.0, 0.53, float("nan"))
    summary = accumulator.as_dict()

    assert summary["grid_export_today_kwh"] == 1.0
    assert summary["export_earnings_today"] is None
    assert summary["export_earnings_coverage"] == "partial"


def test_price_coverage_survives_same_day_restore():
    clock = _Clock(datetime(2026, 8, 17, 17, 0, 0))
    store = _Store()
    accumulator = _new_accumulator(clock, store)
    accumulator.update(0.0, 0.0, 0.0, 1.0, 0.53, 0.26)
    clock.current = datetime(2026, 8, 17, 17, 5, 0)
    accumulator.update(0.0, -12.0, 12.0, 1.0, 0.53, 0.26)
    asyncio.run(accumulator.async_flush())

    restored = _new_accumulator(clock, store)
    asyncio.run(restored.async_restore())
    summary = restored.as_dict()

    assert summary["export_earnings_today"] == 0.26
    assert summary["export_earnings_covered_kwh"] == 1.0
    assert summary["export_earnings_coverage"] == "complete"


def test_legacy_daily_import_cost_recovers_from_matching_optimizer_totals():
    """Ticket #314: a v2.12.1131 store must not become unknown on upgrade."""
    clock = _Clock(datetime(2026, 8, 18, 8, 45, 0))
    store = _Store(
        {
            "date": "2026-08-18",
            "month": "2026-08",
            "grid_import_kwh": 3.91,
            "grid_export_kwh": 0.01,
            "load_kwh": 3.90,
            "import_cost_today": 0.94,
            "export_earnings_today": 0.0,
            "mtd_grid_import_kwh": 3.91,
            "mtd_grid_export_kwh": 0.01,
            "mtd_load_kwh": 3.90,
            "mtd_import_cost": 0.94,
            "mtd_export_earnings": 0.0,
        }
    )
    restored = _new_accumulator(clock, store)
    asyncio.run(restored.async_restore())

    # Ticket #384: restore itself now adopts coverage for a payload written
    # before the counters existed, so the value is never unknown in the first
    # place and the optimizer reconciliation has nothing left to recover.
    assert restored.as_dict()["import_cost_today"] == 0.94
    assert not restored.reconcile_price_coverage(
        {
            "date": "2026-08-18",
            "import_kwh": 3.91,
            "export_kwh": 0.01,
            "import_cost": 0.94,
            "export_earnings": 0.0,
        }
    )
    asyncio.run(restored.async_flush())

    summary = restored.as_dict()
    assert summary["import_cost_today"] == 0.94
    assert summary["import_cost_covered_kwh"] == 3.91
    assert summary["import_cost_coverage"] == "complete"
    assert summary["mtd_import_cost"] == 0.94
    assert store.data["price_coverage_schema"] == _price_coverage_schema()

    reloaded = _new_accumulator(clock, store)
    asyncio.run(reloaded.async_restore())
    assert reloaded.as_dict()["import_cost_today"] == 0.94


def test_legacy_daily_import_cost_recovers_without_a_matching_reference():
    """Ticket #384: legacy recovery must not depend on the optimizer ledger.

    The optimizer keeps an independent ledger that routinely disagrees with
    the accumulator by more than its 0.001 kWh / $0.0001 match tolerance, so
    gating legacy recovery on that match left real installs blanked.  The
    strict reconciliation contract itself is unchanged — it still declines.
    """
    clock = _Clock(datetime(2026, 8, 18, 8, 45, 0))
    restored = _new_accumulator(
        clock,
        _Store(
            {
                "date": "2026-08-18",
                "month": "2026-08",
                "grid_import_kwh": 3.91,
                "import_cost_today": 0.94,
                "mtd_grid_import_kwh": 7.0,
                "mtd_import_cost": 1.50,
            }
        ),
    )
    asyncio.run(restored.async_restore())

    assert not restored.reconcile_price_coverage(
        {
            "date": "2026-08-18",
            "import_kwh": 3.91,
            "export_kwh": 0.0,
            "import_cost": 0.50,
            "export_earnings": 0.0,
        }
    )
    summary = restored.as_dict()
    assert summary["import_cost_today"] == 0.94
    assert summary["import_cost_coverage"] == "complete"
    assert summary["mtd_import_cost"] == 1.50


def test_post_counter_payload_with_a_real_gap_is_not_migrated():
    """A payload that carries real counters must be trusted, not overwritten.

    v2.12.1132 shipped the counters one release before the
    ``price_coverage_schema`` marker, so the marker cannot be the migration
    signal — the counters' own absence is.  A genuinely short counter must
    survive restore and keep failing closed.
    """
    clock = _Clock(datetime(2026, 8, 18, 8, 45, 0))
    restored = _new_accumulator(
        clock,
        _Store(
            {
                "date": "2026-08-18",
                "month": "2026-08",
                "grid_import_kwh": 3.91,
                "import_cost_today": 0.94,
                # No price_coverage_schema: written by v2.12.1132/1133.
                "import_cost_covered_kwh": 0.12,
                "mtd_grid_import_kwh": 3.91,
                "mtd_import_cost": 0.94,
                "mtd_import_cost_covered_kwh": 0.12,
            }
        ),
    )
    asyncio.run(restored.async_restore())

    assert restored.import_cost_covered_kwh == 0.12
    summary = restored.as_dict()
    assert summary["import_cost_today"] is None
    assert summary["import_cost_coverage"] == "partial"
    assert summary["import_cost_covered_kwh"] == 0.12

    # Month-to-date coverage is equally raw evidence.  A schema marker cannot
    # distinguish this genuine hole from an old migration gap, so it too must
    # remain fail-closed.
    assert restored.mtd_import_cost_covered_kwh == pytest.approx(0.12)
    assert restored.as_dict()["avg_cost_per_kwh_mtd"] is None


def test_non_integrating_sample_without_home_load_does_not_latch_the_month():
    """Ticket #336: only an integrated interval can leave a Home Load hole.

    The first sample after a restart, and any sample beyond the 6-minute
    staleness guard, add nothing to the accumulators.  Latching on those set
    _load_accounting_partial_mtd for the rest of the calendar month and left
    Avg Cost per kWh (Month) reading Unknown until the next month rollover,
    with no energy actually missing.
    """
    clock = _Clock(datetime(2026, 8, 19, 8, 0, 0))
    accumulator = _new_accumulator(clock, _Store())

    # First sample after a restart: no previous timestamp, nothing integrated.
    accumulator.update(1.0, -1.0, 0.0, None, 0.30, 0.05)
    assert accumulator._load_accounting_partial_today is False
    assert accumulator._load_accounting_partial_mtd is False

    # A gap wider than the 6-minute sanity guard also integrates nothing.
    clock.current = datetime(2026, 8, 19, 8, 30, 0)
    accumulator.update(1.0, -1.0, 0.0, None, 0.30, 0.05)
    assert accumulator._load_accounting_partial_mtd is False

    # A normal interval that genuinely lacks Home Load still fails closed.
    clock.current = datetime(2026, 8, 19, 8, 31, 0)
    accumulator.update(1.0, -1.0, 0.0, None, 0.30, 0.05)
    assert accumulator._load_accounting_partial_today is True
    assert accumulator._load_accounting_partial_mtd is True


def test_complete_home_load_samples_publish_both_average_costs():
    clock = _Clock(datetime(2026, 8, 19, 8, 0, 0))
    accumulator = _new_accumulator(clock, _Store())

    accumulator.update(0.0, 1.0, 0.0, 1.0, 0.30, 0.05)
    for minute in range(1, 31):
        clock.current = datetime(2026, 8, 19, 8, minute, 0)
        accumulator.update(0.0, 1.0, 0.0, 1.0, 0.30, 0.05)

    summary = accumulator.as_dict()
    assert summary["avg_cost_per_kwh_today"] is not None
    assert summary["avg_cost_per_kwh_mtd"] is not None


def test_small_unpriced_interval_keeps_daily_cost_visible():
    """Ticket #384: a startup-race gap of ~0.2 % must not blank the day.

    The custom-tariff schedule registers a few seconds after the energy
    coordinator's first refresh, so one integrated interval can carry no
    price.  Priced and measured energy advance in the same branch, so the old
    1 Wh absolute band was exact equality and that single interval blanked
    Export Earnings Today and both average sensors for the rest of the day.
    """
    clock = _Clock(datetime(2026, 8, 19, 16, 0, 0))
    accumulator = _new_accumulator(clock)

    accumulator.update(6.0, -5.0, 0.0, 0.5, 0.37, 0.04)
    # One interval integrated before the tariff schedule was registered.
    clock.current = datetime(2026, 8, 19, 16, 0, 17)
    accumulator.update(6.0, -5.0, 0.0, 0.5, None, None)
    for step in range(1, 501):
        clock.current = datetime(2026, 8, 19, 16, 0, 17) + timedelta(
            seconds=17 * step
        )
        accumulator.update(6.0, -5.0, 0.0, 0.5, 0.37, 0.04)

    summary = accumulator.as_dict()
    exported = summary["grid_export_today_kwh"]
    covered = summary["export_earnings_covered_kwh"]
    # ~23.6 Wh unpriced out of ~11.8 kWh exported: 0.2 %, well inside the
    # project's own max(0.05 kWh, 2 %) band.
    assert 0.02 < exported - covered < 0.03
    assert summary["export_earnings_today"] is not None
    assert summary["export_earnings_coverage"] == "complete"
    assert summary["avg_cost_per_kwh_today"] is not None
    assert summary["avg_cost_per_kwh_mtd"] is not None
    # The raw counter must stay raw: coverage is reported, not back-filled.
    assert covered == pytest.approx(11.806, abs=1e-3)


def test_materially_partial_coverage_still_blanks():
    """Ticket #336 must not regress: no $0.00 beside a full day of export."""
    clock = _Clock(datetime(2026, 8, 19, 16, 0, 0))
    accumulator = _new_accumulator(clock)

    accumulator.update(6.0, -5.0, 0.0, 0.5, 0.37, 0.04)
    clock.current = datetime(2026, 8, 19, 16, 0, 17)
    accumulator.update(6.0, -5.0, 0.0, 0.5, 0.37, 0.04)
    # The rest of the day integrates with no price at all.
    for step in range(1, 501):
        clock.current = datetime(2026, 8, 19, 16, 0, 17) + timedelta(
            seconds=17 * step
        )
        accumulator.update(6.0, -5.0, 0.0, 0.5, None, None)

    summary = accumulator.as_dict()
    assert summary["export_earnings_covered_kwh"] < 0.05
    assert summary["grid_export_today_kwh"] > 11.0
    assert summary["export_earnings_today"] is None
    assert summary["export_earnings_coverage"] == "partial"
    assert summary["avg_cost_per_kwh_today"] is None


def test_legacy_payload_without_coverage_counters_adopts_coverage():
    """Ticket #384: the reporter's own restored payload must report numbers."""
    clock = _Clock(datetime(2026, 8, 19, 22, 18, 26))
    store = _Store(
        {
            "date": "2026-08-19",
            "month": "2026-08",
            "solar_kwh": 64.74,
            "grid_import_kwh": 0.20,
            "grid_export_kwh": 35.57,
            "battery_charge_kwh": 22.66,
            "battery_discharge_kwh": 11.26,
            "load_kwh": 13.61,
            "import_cost_today": 0.05,
            "export_earnings_today": 1.74,
            "mtd_grid_import_kwh": 1.10,
            "mtd_grid_export_kwh": 60.0,
            "mtd_load_kwh": 30.0,
            "mtd_import_cost": 0.30,
            "mtd_export_earnings": 2.80,
        }
    )
    restored = _new_accumulator(clock, store)
    asyncio.run(restored.async_restore())

    summary = restored.as_dict()
    assert summary["import_cost_today"] == pytest.approx(0.05)
    assert summary["export_earnings_today"] == pytest.approx(1.74)
    assert summary["avg_cost_per_kwh_today"] is not None
    assert summary["avg_cost_per_kwh_mtd"] is not None
    assert summary["import_cost_coverage"] == "complete"
    assert summary["export_earnings_coverage"] == "complete"
    # Attributes stay self-consistent with the adopted counters.
    assert summary["export_earnings_covered_kwh"] == pytest.approx(35.57)

    # The migration persists, so it runs at most once per install.
    asyncio.run(restored.async_flush())
    assert store.data["price_coverage_schema"] == _price_coverage_schema()
    assert store.data["export_earnings_covered_kwh"] == pytest.approx(35.57)
    reloaded = _new_accumulator(clock, store)
    asyncio.run(reloaded.async_restore())
    assert reloaded.as_dict()["export_earnings_today"] == pytest.approx(1.74)


def test_mtd_average_survives_upgrade_day():
    """Ticket #384: an upgrade must not blank the month until the 1st.

    reconcile_price_coverage can only corroborate MTD when the month contains
    exactly the current day, i.e. only on the 1st.  Every other upgrade day
    left Avg Cost per kWh (Month) unknown until the next rollover.
    """
    clock = _Clock(datetime(2026, 8, 19, 22, 18, 26))
    restored = _new_accumulator(
        clock,
        _Store(
            {
                "date": "2026-08-19",
                "month": "2026-08",
                "grid_import_kwh": 0.20,
                "grid_export_kwh": 35.57,
                "load_kwh": 13.61,
                "import_cost_today": 0.05,
                "export_earnings_today": 1.74,
                # Month-to-date is much larger than today, so the optimizer's
                # daily ledger can never corroborate it.
                "mtd_grid_import_kwh": 18.4,
                "mtd_grid_export_kwh": 420.0,
                "mtd_load_kwh": 260.0,
                "mtd_import_cost": 6.30,
                "mtd_export_earnings": 21.40,
            }
        ),
    )
    asyncio.run(restored.async_restore())

    assert restored.as_dict()["avg_cost_per_kwh_mtd"] is not None


def _covau_free_window(accumulator, clock, minutes: int = 60) -> None:
    """Integrate a CovaU free-import window priced at exactly 0.0 $/kWh."""
    for _ in range(minutes * 2):  # 30 s SAJ H2 telemetry cadence
        clock.current += timedelta(seconds=30)
        accumulator.update(0.0, 4.8, 0.0, 1.2, 0.0, 0.03)


def test_mtd_counter_present_coverage_is_preserved_without_schema_marker():
    """A counter-present MTD hole stays partial even without a schema marker."""
    clock = _Clock(datetime(2026, 8, 20, 11, 0, 0))
    restored = _new_accumulator(
        clock,
        _Store(
            {
                # Yesterday's payload: the daily bucket starts fresh, so only
                # the month-to-date state can be responsible.
                "date": "2026-08-19",
                "month": "2026-08",
                "mtd_grid_import_kwh": 210.0,
                "mtd_grid_export_kwh": 40.0,
                "mtd_load_kwh": 300.0,
                "mtd_import_cost": 44.0,
                "mtd_export_earnings": 1.20,
                # Counters present but short, and no price_coverage_schema.
                # The raw counter is the only trustworthy coverage evidence.
                "mtd_import_cost_covered_kwh": 24.0,
                "mtd_export_earnings_covered_kwh": 6.0,
            }
        ),
    )
    asyncio.run(restored.async_restore())

    assert restored.mtd_import_cost_covered_kwh == pytest.approx(24.0)
    assert restored.mtd_export_earnings_covered_kwh == pytest.approx(6.0)
    assert restored.as_dict()["avg_cost_per_kwh_mtd"] is None


def test_stored_month_load_latch_is_cleared_once_on_restore():
    """Ticket #385: v2.12.1153 stopped setting the latch but never cleared it.

    The month latch clears only at month rollover, so an install that latched
    under an earlier build kept reading Unknown after updating.  A genuine
    Home Load hole must still re-latch on the next integrated sample.
    """
    clock = _Clock(datetime(2026, 8, 20, 11, 0, 0))
    restored = _new_accumulator(
        clock,
        _Store(
            {
                "date": "2026-08-19",
                "month": "2026-08",
                "mtd_grid_import_kwh": 210.0,
                "mtd_grid_export_kwh": 40.0,
                "mtd_load_kwh": 300.0,
                "mtd_import_cost": 44.0,
                "mtd_export_earnings": 1.20,
                "mtd_import_cost_covered_kwh": 210.0,
                "mtd_export_earnings_covered_kwh": 40.0,
                "price_coverage_schema": 1,
                "load_accounting_partial_mtd": True,
            }
        ),
    )
    asyncio.run(restored.async_restore())

    assert restored._load_accounting_partial_mtd is False
    assert restored.as_dict()["avg_cost_per_kwh_mtd"] is not None

    # A real hole in an integrated interval still latches the month again.
    restored.update(0.0, 1.0, 0.0, 1.0, 0.30, 0.05)
    clock.current += timedelta(seconds=30)
    restored.update(0.0, 1.0, 0.0, None, 0.30, 0.05)
    assert restored._load_accounting_partial_mtd is True


def test_counter_present_partial_month_payload_round_trips_raw_coverage():
    """Saving a partial MTD payload must not manufacture priced coverage."""
    clock = _Clock(datetime(2026, 8, 20, 11, 0, 0))
    store = _Store(
        {
            "date": "2026-08-19",
            "month": "2026-08",
            "mtd_grid_import_kwh": 210.0,
            "mtd_grid_export_kwh": 40.0,
            "mtd_load_kwh": 300.0,
            "mtd_import_cost": 44.0,
            "mtd_export_earnings": 1.20,
            "mtd_import_cost_covered_kwh": 24.0,
            "mtd_export_earnings_covered_kwh": 6.0,
        }
    )
    restored = _new_accumulator(clock, store)
    asyncio.run(restored.async_restore())
    asyncio.run(restored.async_flush())
    assert store.data["price_coverage_schema"] == _price_coverage_schema()

    # Re-restoring the payload keeps the counters it just wrote, so a known
    # hole keeps failing closed rather than becoming a false complete month.
    reloaded = _new_accumulator(clock, store)
    asyncio.run(reloaded.async_restore())
    assert reloaded.mtd_import_cost_covered_kwh == pytest.approx(24.0)
    assert reloaded.as_dict()["avg_cost_per_kwh_mtd"] is None


def test_covau_free_import_window_prices_at_zero_and_stays_covered():
    """Ticket #385: A$0.00 during a CovaU free window is the right answer.

    The contract's effective import price inside a free-import window is
    exactly 0.0 c/kWh.  Cost must stay flat while coverage keeps advancing, so
    a legitimately free day never trips the fail-closed blanking that would
    make it indistinguishable from a broken sensor.
    """
    clock = _Clock(datetime(2026, 8, 20, 11, 0, 0))
    accumulator = _new_accumulator(clock, _Store())
    _covau_free_window(accumulator, clock)

    summary = accumulator.as_dict()
    assert summary["grid_import_today_kwh"] > 4.0
    assert summary["import_cost_today"] == pytest.approx(0.0)
    assert summary["import_cost_coverage"] == "complete"
    assert summary["avg_cost_per_kwh_today"] == pytest.approx(0.0)
    assert summary["avg_cost_per_kwh_mtd"] == pytest.approx(0.0)


def test_mtd_coverage_short_under_stamped_marker_stays_partial():
    """Ticket #384: schemas 1 and 2 do not prove a full-priced month.

    Normal saves stamp the current schema on every update.  A genuine
    missing-price interval can therefore be counter-present and stamped with
    schema 1 or 2.  Restoring it must retain the deficit, not present a
    complete Month average beside partial daily coverage.
    """
    for stored_schema in (1, 2):
        clock = _Clock(datetime(2026, 8, 20, 14, 30, 0))
        restored = _new_accumulator(
            clock,
            _Store(
                {
                    "date": "2026-08-19",
                    "month": "2026-08",
                    "mtd_grid_import_kwh": 190.06,
                    "mtd_grid_export_kwh": 60.0,
                    "mtd_load_kwh": 303.0,
                    "mtd_import_cost": 43.0,
                    "mtd_export_earnings": 3.20,
                    "mtd_import_cost_covered_kwh": 10.06,
                    "mtd_export_earnings_covered_kwh": 0.0,
                    "price_coverage_schema": stored_schema,
                }
            ),
        )
        asyncio.run(restored.async_restore())

        assert restored.mtd_import_cost_covered_kwh == pytest.approx(10.06)
        assert restored.mtd_export_earnings_covered_kwh == pytest.approx(0.0)
        assert restored.as_dict()["avg_cost_per_kwh_mtd"] is None


def test_hardware_daily_coverage_gap_survives_restart_and_day_rollover():
    """Ticket #388: a trusted Sungrow gap remains MTD evidence after reload."""
    clock = _Clock(datetime(2026, 8, 21, 23, 59, 0))
    store = _Store()
    accumulator = _new_accumulator(clock, store)
    accumulator.update(0.0, 0.0, 0.0, 1.0)
    accumulator.grid_import_kwh = 0.12
    accumulator.grid_export_kwh = 0.12
    accumulator.import_cost_covered_kwh = 0.12
    accumulator.export_earnings_covered_kwh = 0.12
    accumulator.import_cost_today = 0.02
    accumulator.export_earnings_today = 0.01
    accumulator.load_kwh = 1.0
    accumulator.mtd_grid_import_kwh = 0.12
    accumulator.mtd_grid_export_kwh = 0.12
    accumulator.mtd_import_cost_covered_kwh = 0.12
    accumulator.mtd_export_earnings_covered_kwh = 0.12
    accumulator.mtd_import_cost = 1.0
    accumulator.mtd_export_earnings = 1.71
    accumulator.mtd_load_kwh = 10.0

    accumulator.reconcile_hardware_daily_coverage(export_kwh=5.0)
    assert accumulator.as_dict()["avg_cost_per_kwh_mtd"] is None
    asyncio.run(accumulator.async_flush())

    same_day = _new_accumulator(clock, store)
    asyncio.run(same_day.async_restore())
    assert same_day._hardware_daily_export_coverage_gap_kwh == pytest.approx(4.88)
    assert same_day.as_dict()["avg_cost_per_kwh_mtd"] is None

    # The first next-day sample moves the day's known unpriced gap into the
    # persistent MTD bucket instead of forgetting it with the daily reset.
    clock.current = datetime(2026, 8, 22, 0, 1, 0)
    same_day.update(0.0, 0.0, 0.0, 1.0)
    assert same_day._hardware_daily_export_coverage_gap_kwh == 0.0
    assert same_day._mtd_hardware_export_coverage_gap_kwh == pytest.approx(4.88)
    assert same_day.as_dict()["avg_cost_per_kwh_mtd"] is None

    asyncio.run(same_day.async_flush())
    reloaded = _new_accumulator(clock, store)
    asyncio.run(reloaded.async_restore())
    assert reloaded._mtd_hardware_export_coverage_gap_kwh == pytest.approx(4.88)
    assert reloaded.as_dict()["avg_cost_per_kwh_mtd"] is None


def test_daily_material_hardware_gap_cannot_be_diluted_in_mtd():
    """Ticket #388: a daily failure stays partial even in a large month."""
    clock = _Clock(datetime(2026, 8, 21, 23, 59, 0))
    store = _Store()
    accumulator = _new_accumulator(clock, store)
    accumulator.update(0.0, 0.0, 0.0, 1.0)
    accumulator.grid_export_kwh = 0.03
    accumulator.export_earnings_covered_kwh = 0.03
    accumulator.export_earnings_today = 0.0
    accumulator.mtd_grid_export_kwh = 100.0
    accumulator.mtd_export_earnings_covered_kwh = 100.0
    accumulator.mtd_export_earnings = 12.10
    accumulator.mtd_import_cost = 5.0
    accumulator.mtd_load_kwh = 100.0

    accumulator.reconcile_hardware_daily_coverage(export_kwh=0.10)
    assert accumulator._hardware_daily_export_coverage_partial is True
    assert accumulator.as_dict()["avg_cost_per_kwh_mtd"] is None
    asyncio.run(accumulator.async_flush())

    same_day = _new_accumulator(clock, store)
    asyncio.run(same_day.async_restore())
    assert same_day._hardware_daily_export_coverage_partial is True
    assert same_day.as_dict()["avg_cost_per_kwh_mtd"] is None

    clock.current = datetime(2026, 8, 22, 0, 1, 0)
    same_day.update(0.0, 0.0, 0.0, 1.0)
    assert same_day._mtd_hardware_export_coverage_partial is True
    asyncio.run(same_day.async_flush())

    reloaded = _new_accumulator(clock, store)
    asyncio.run(reloaded.async_restore())
    assert reloaded._mtd_hardware_export_coverage_partial is True
    assert reloaded.as_dict()["avg_cost_per_kwh_mtd"] is None


@pytest.mark.parametrize(
    ("direction", "hardware_kwh"),
    (("import", 0.10), ("export", 0.10), ("export", 0.07)),
)
def test_hardware_coverage_latch_respects_daily_materiality(
    direction: str, hardware_kwh: float
):
    """Ticket #388: import/export symmetry retains the existing daily tolerance."""
    clock = _Clock(datetime(2026, 8, 21, 12, 0, 0))
    accumulator = _new_accumulator(clock)
    accumulator.update(0.0, 0.0, 0.0, 1.0)
    accumulator.grid_import_kwh = 0.03
    accumulator.grid_export_kwh = 0.03
    accumulator.import_cost_covered_kwh = 0.03
    accumulator.export_earnings_covered_kwh = 0.03
    accumulator.import_cost_today = 0.02
    accumulator.export_earnings_today = 0.0
    accumulator.mtd_grid_import_kwh = 100.0
    accumulator.mtd_grid_export_kwh = 100.0
    accumulator.mtd_import_cost_covered_kwh = 100.0
    accumulator.mtd_export_earnings_covered_kwh = 100.0
    accumulator.mtd_import_cost = 5.0
    accumulator.mtd_export_earnings = 12.10
    accumulator.mtd_load_kwh = 100.0

    accumulator.reconcile_hardware_daily_coverage(
        **{f"{direction}_kwh": hardware_kwh}
    )
    summary = accumulator.as_dict()
    expected_partial = hardware_kwh == 0.10
    if expected_partial:
        assert summary["avg_cost_per_kwh_mtd"] is None
    else:
        assert summary["avg_cost_per_kwh_mtd"] == pytest.approx(-0.071)


def _run_minutes(accumulator, clock, minutes, *, load=1.0, grid=1.0):
    for _ in range(minutes):
        clock.current += timedelta(minutes=1)
        accumulator.update(0.0, grid, 0.0, load, 0.30, 0.05)


def test_short_home_load_gap_keeps_average_cost_visible_across_restart():
    """Ticket #480: a two-minute gap blanked the day and month averages."""
    clock = _Clock(datetime(2026, 12, 27, 0, 0, 30))
    store = _Store()
    accumulator = _new_accumulator(clock, store)
    accumulator.update(0.0, 1.0, 0.0, 1.0, 0.30, 0.05)
    _run_minutes(accumulator, clock, 320)
    _run_minutes(accumulator, clock, 2, load=None)
    _run_minutes(accumulator, clock, 5)

    asyncio.run(accumulator.async_flush())
    restored = _new_accumulator(clock, store)
    asyncio.run(restored.async_restore())
    for acc in (accumulator, restored):
        summary = acc.as_dict()
        assert summary["avg_cost_per_kwh_today"] == pytest.approx(0.30, rel=0.02)
        assert summary["avg_cost_per_kwh_mtd"] == pytest.approx(0.30, rel=0.02)
        assert summary["home_load_coverage"] == "complete"
        assert summary["home_load_coverage_mtd"] == "complete"
    assert restored._load_gap_hours == pytest.approx(2 / 60, abs=1e-5)
    assert restored._load_gap_kwh == pytest.approx(2 / 60, abs=1e-4)


@pytest.mark.parametrize(
    ("minutes", "grid"),
    [
        (20, 0.0),  # Long gap whose power readings are empty too.
        (3, 12.0),  # Short gap during a heavy load.
    ],
)
def test_material_home_load_gap_still_withholds_average_cost(minutes, grid):
    clock = _Clock(datetime(2026, 12, 27, 0, 0, 30))
    accumulator = _new_accumulator(clock, _Store())
    accumulator.update(0.0, 1.0, 0.0, 1.0, 0.30, 0.05)
    _run_minutes(accumulator, clock, 320)
    _run_minutes(accumulator, clock, minutes, load=None, grid=grid)

    summary = accumulator.as_dict()
    assert summary["avg_cost_per_kwh_today"] is None
    assert summary["avg_cost_per_kwh_mtd"] is None
    assert summary["home_load_coverage"] == "partial"
    assert summary["home_load_coverage_mtd"] == "partial"

    # The gap becomes immaterial to the month, and midnight clears the day.
    _run_minutes(accumulator, clock, 36 * 60)
    summary = accumulator.as_dict()
    assert summary["avg_cost_per_kwh_today"] is not None
    assert summary["avg_cost_per_kwh_mtd"] is not None


def test_stored_home_load_latch_of_unknown_size_clears_only_at_rollover():
    clock = _Clock(datetime(2026, 12, 31, 12, 0, 0))
    store = _Store({
        "date": "2026-12-31", "month": "2026-12", "price_coverage_schema": 5,
        "load_kwh": 10.0, "mtd_load_kwh": 300.0,
        "load_accounting_partial_today": True, "load_accounting_partial_mtd": True,
    })
    for _ in range(2):  # The marker also survives being saved in the new format.
        accumulator = _new_accumulator(clock, store)
        asyncio.run(accumulator.async_restore())
        accumulator.update(0.0, 1.0, 0.0, 1.0, 0.30, 0.05)
        _run_minutes(accumulator, clock, 30)
        assert accumulator.as_dict()["avg_cost_per_kwh_today"] is None
        assert accumulator.as_dict()["avg_cost_per_kwh_mtd"] is None
        asyncio.run(accumulator.async_flush())

    clock.current = datetime(2027, 1, 1, 0, 0, 30)
    accumulator.update(0.0, 1.0, 0.0, 1.0, 0.30, 0.05)
    _run_minutes(accumulator, clock, 30)
    assert accumulator.as_dict()["avg_cost_per_kwh_today"] is not None
    assert accumulator.as_dict()["avg_cost_per_kwh_mtd"] is not None
