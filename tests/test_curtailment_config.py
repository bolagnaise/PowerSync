"""Tests for configurable export-curtailment price thresholds."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps
# Collection imports other test modules first, and some install deliberately
# partial const stubs. This test exercises the real standalone helper, so make
# its import resolve the real const module regardless of collection order.
sys.modules.pop("power_sync.const", None)
sys.modules.pop("power_sync.curtailment_config", None)

from power_sync.curtailment_config import (  # noqa: E402
    CURTAILMENT_HYSTERESIS_CENTS,
    DEFAULT_CURTAILMENT_EXPORT_THRESHOLD_CENTS,
    export_earnings_are_uneconomic,
    get_curtailment_price_thresholds,
    get_effective_solar_curtailment_configuration,
)


def _entry(*, options=None, data=None):
    return SimpleNamespace(options=options or {}, data=data or {})


def test_curtailment_threshold_defaults_require_genuinely_negative_earnings():
    enter, exit_ = get_curtailment_price_thresholds(_entry())

    assert enter == DEFAULT_CURTAILMENT_EXPORT_THRESHOLD_CENTS == 0.0
    assert exit_ == enter + CURTAILMENT_HYSTERESIS_CENTS == 0.2


def test_standard_zero_threshold_is_strict_at_the_zero_boundary():
    entry = _entry()

    assert export_earnings_are_uneconomic(-0.1, False, entry) is True
    assert export_earnings_are_uneconomic(0.0, False, entry) is False
    assert export_earnings_are_uneconomic(0.0, True, entry) is False
    assert export_earnings_are_uneconomic(0.1, True, entry) is False


def test_explicit_non_default_threshold_retains_hysteresis():
    entry = _entry(options={"curtailment_export_threshold_cents": 1.0})

    assert export_earnings_are_uneconomic(0.9, False, entry) is True
    assert export_earnings_are_uneconomic(1.1, True, entry) is True
    assert export_earnings_are_uneconomic(1.2, True, entry) is False


def test_options_override_legacy_data_and_invalid_values_fall_back():
    enter, exit_ = get_curtailment_price_thresholds(
        _entry(
            options={"curtailment_export_threshold_cents": "2.5"},
            data={"curtailment_export_threshold_cents": 0.5},
        )
    )
    assert (enter, exit_) == (2.5, 2.7)

    assert get_curtailment_price_thresholds(
        _entry(options={"curtailment_export_threshold_cents": "not-a-number"})
    ) == (0.0, 0.2)


def test_amber_smartshift_drops_battery_export_curtailment_kept_from_tesla():
    """Discord #244: a Tesla-era option must not report a SmartShift route."""
    stale = {"battery_curtailment_enabled": True}

    assert get_effective_solar_curtailment_configuration(
        _entry(options={**stale, "battery_system": "amber_smartshift"})
    ) == (False, False)
    assert get_effective_solar_curtailment_configuration(
        _entry(options={"battery_system": "amber_smartshift"}, data=stale)
    ) == (False, False)
    assert get_effective_solar_curtailment_configuration(
        _entry(options={**stale, "battery_system": "tesla"})
    ) == (True, False)
