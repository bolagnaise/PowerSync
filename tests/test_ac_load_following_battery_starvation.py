"""AC-coupled load-following curtailment must not starve a battery with room.

Load-following caps the solar inverter at site load plus the battery's
*current* charge. Once the battery is idle under that cap it can never start
charging, and the latched-curtailment check only released the limit for a
battery that was already charging, so the cap held all day with the battery
below full. These tests replay the decision function from ``__init__.py``.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

INIT_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "power_sync"
    / "__init__.py"
)


def _function_source(name: str) -> str:
    source = INIT_PATH.read_text()
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry":
            for child in node.body:
                if (
                    isinstance(child, (ast.AsyncFunctionDef, ast.FunctionDef))
                    and child.name == name
                ):
                    segment = ast.get_source_segment(source, child)
                    assert segment is not None
                    return segment
    raise AssertionError(f"{name} not found")


class _Logger:
    def __getattr__(self, _name):
        def _log(*_args, **_kwargs):
            return None

        return _log


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def _decide(runtime, live, *, import_c=14.0, export_c=-1.0, brand="sungrow",
            clock=None, controller=None):
    async def _live():
        return dict(live)

    if controller is not None:
        runtime["inverter_controller"] = controller
    namespace = {
        "_aemo_dispatch_entry_data": lambda: runtime,
        "get_live_status": _live,
        "_LOGGER": _Logger(),
        "entry": SimpleNamespace(
            options={"inverter_restore_soc": 98, "inverter_brand": brand},
            data={},
        ),
        "CONF_INVERTER_RESTORE_SOC": "inverter_restore_soc",
        "DEFAULT_INVERTER_RESTORE_SOC": 98,
        "INVERTER_CONTROL_MODE_LOAD_FOLLOWING": "load_following",
        "export_earnings_are_uneconomic": lambda value, *_args: value < 0,
        "time": clock or _Clock(),
    }
    exec(_function_source("should_curtail_ac_coupled"), namespace)
    return asyncio.run(namespace["should_curtail_ac_coupled"](import_c, export_c))


def _capped_runtime(limit_w=2000):
    return {
        "inverter_last_state": "curtailed",
        "inverter_control_mode": "load_following",
        "inverter_power_limit_w": limit_w,
    }


# Battery at 30%, idle, solar pinned at the 2 kW load-following cap.
_STARVED = {"battery_soc": 30, "battery_power": 0, "grid_power": 0,
            "solar_power": 1990, "load_power": 2000}


def test_idle_battery_with_room_releases_load_following_cap():
    assert _decide(_capped_runtime(), _STARVED) is False


def test_failed_release_is_not_retried_until_cooldown_expires():
    clock = _Clock()
    runtime = _capped_runtime()
    assert _decide(runtime, _STARVED, clock=clock) is False
    # The release did not get the battery charging and curtailment re-applied.
    clock.now += 120
    assert _decide(runtime, _STARVED, clock=clock) is True
    clock.now += 600
    assert _decide(runtime, _STARVED, clock=clock) is False


@pytest.mark.parametrize("change", [
    {"battery_soc": 92},          # battery effectively full
    {"battery_soc": None},        # SOC unknown
    {"solar_power": 600},         # cap is not what limits solar
    {"battery_power": 900},       # battery covering the house, solar below load
    {"grid_power": -300},         # already exporting
])
def test_cap_is_held_without_starvation_evidence(change):
    live = {**_STARVED, **change}
    assert _decide(_capped_runtime(), live) is True


def test_negative_import_price_keeps_curtailment():
    assert _decide(_capped_runtime(), _STARVED, import_c=-2.0) is True


def test_simple_zero_export_mode_keeps_existing_hold_policy():
    runtime = _capped_runtime()
    runtime["inverter_control_mode"] = "curtailed"
    assert _decide(runtime, _STARVED) is True


def test_fronius_native_site_export_limit_is_not_a_solar_cap():
    controller = SimpleNamespace(last_curtail_mode="native_export")
    assert _decide(_capped_runtime(), _STARVED, brand="fronius",
                   controller=controller) is True


# Ticket 232: after a restore, a Fronius at full output reports "throttled" with
# its limiter at 100%, so the status poll records "curtailed" on its own.
_ABSORBING = {"battery_soc": 91.8, "battery_power": -4500, "grid_power": -10,
              "solar_power": 5020, "load_power": 530}


def _self_throttled_runtime(**changes):
    return {
        "inverter_last_state": "curtailed",
        "inverter_control_mode": "normal",
        "inverter_attributes": {"running_state": "throttled",
                                "power_limit_enabled": True,
                                "power_limit_percent": 100.0},
        **changes,
    }


def test_self_throttled_fronius_is_not_curtailed_while_battery_absorbs():
    assert _decide(_self_throttled_runtime(), _ABSORBING, brand="fronius") is False


@pytest.mark.parametrize("live", [
    {**_ABSORBING, "grid_power": -300},
    {**_ABSORBING, "battery_soc": 100, "battery_power": 0},
])
def test_self_throttled_fronius_still_curtails_export_and_full_battery(live):
    assert _decide(_self_throttled_runtime(), live, brand="fronius") is True


def test_self_throttled_fronius_keeps_negative_import_priority():
    assert _decide(_self_throttled_runtime(), _ABSORBING, brand="fronius",
                   import_c=-2.0) is True


@pytest.mark.parametrize("changes", [
    {"inverter_control_mode": "curtailed"},
    {"inverter_control_mode": "load_following"},
    {"inverter_restore_pending": True},
    {"inverter_attributes": {}},
    {"inverter_attributes": {"power_limit_enabled": False, "power_limit_percent": 100}},
    {"inverter_attributes": {"power_limit_enabled": True, "power_limit_percent": 40}},
    {"inverter_controller": SimpleNamespace(native_export_control=True)},
])
def test_possible_powersync_limit_is_still_held(changes):
    assert _decide(_self_throttled_runtime(**changes), _ABSORBING,
                   brand="fronius") is True


def test_other_brands_keep_the_curtailed_hold():
    assert _decide(_self_throttled_runtime(), _ABSORBING, brand="sungrow") is True
