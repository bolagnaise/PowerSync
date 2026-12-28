"""Away Mode pauses Cost Neutral so the plan can export down to the reserve."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from test_battery_export_allowed_slots import (
    _cost_neutral_accounting_coordinator,
    opt_module as _opt_module_fixture,
)

opt_module = _opt_module_fixture

START = datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc)


def test_away_mode_pauses_cost_neutral_and_return_restores_it(opt_module):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "globird")

    def _inputs():
        return coordinator._cost_neutral_solve_inputs(
            now=START,
            timestamps=[START, START + timedelta(hours=1)],
            import_prices=[0.31] * 2,
            export_prices=[0.08] * 2,
            export_bonus_prices=None,
            export_bonus_cap_kwh=None,
            import_bonus_prices=None,
            import_bonus_cap_kwh=None,
            solar=[0.0] * 2,
            load=[1.0] * 2,
            current_soc=0.9,
        )

    coordinator._load_estimator = SimpleNamespace(away_mode=True)
    plan, status = _inputs()
    assert plan is None
    assert status["effective_mode"] == "standard"
    assert status["reason"] == "paused_for_away_mode"
    assert coordinator.cost_neutral_enabled is True

    coordinator._load_estimator = SimpleNamespace(away_mode=False)
    plan, _ = _inputs()
    assert plan is not None


def test_planning_status_names_the_mode_being_solved(opt_module):
    coordinator = _cost_neutral_accounting_coordinator(opt_module, "globird")
    coordinator._enabled = True
    coordinator._economic_replan_pending = True

    coordinator._load_estimator = SimpleNamespace(away_mode=True)
    assert coordinator._get_planning_status()["mode"] == "standard"
    coordinator._load_estimator = SimpleNamespace(away_mode=False)
    assert coordinator._get_planning_status()["mode"] == "cost_neutral"
