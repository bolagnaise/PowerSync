"""Automatic Powerwall control: fast V1R windows and price-flip re-solves.

Short planned force blocks run on local V1R watts (start/stop in seconds);
sustained blocks keep the full-rate native tariff episode. A live price move
against an active force on a fast actuator triggers an immediate re-solve, and
local episodes skip the anti-thrash commitment meant for slow tariff episodes.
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
METHODS = (
    "_powerwall_service_power", "_powerwall_runtime", "_powerwall_control_method",
    "_powerwall_local_telemetry_fresh", "_powerwall_force_on_local_dispatch",
    "_powerwall_remaining_block", "_powerwall_auto_fast_window", "_live_current_prices_c",
    "_powerwall_price_flip", "_on_price_update", "_live_export_below_min_price",
    "_live_current_export_row", "_live_current_export_c", "_as_utc_datetime",
    "_powerwall_solar_fill_export_limit_kw", "_powerwall_gateway_export_limit_kw",
    "_confirmed_external_export_limit_kw", "_powerwall_block_has_solar_fill",
)
NOW = datetime(2026, 12, 4, 13, 2, tzinfo=timezone.utc)


class _StripImports(ast.NodeTransformer):
    def visit_ImportFrom(self, node):
        return ast.copy_location(ast.Pass(), node)


def _constant(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return eval(compile(ast.Expression(node.value), str(SOURCE), "eval"), {"timedelta": timedelta})
    raise AssertionError(name)


def _harness(method="auto", paired=True, low_soc=False):
    tree = ast.parse(SOURCE.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OptimizationCoordinator")
    body = [_StripImports().visit(n) for n in cls.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in METHODS]
    assert {n.name for n in body} == set(METHODS)
    namespace = {
        "math": math, "time": time, "datetime": datetime, "timedelta": timedelta, "Any": object,
        "CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED": "enforced",
        "CONF_OPTIMIZATION_MAX_GRID_EXPORT_W": "export_w",
        "DOMAIN": "power_sync", "_LOGGER": logging.getLogger("hybrid-test"),
        "CHARGE_ACTIONS": {"charge"}, "EXPORT_ACTIONS": {"discharge", "export"},
        "POWERWALL_AUTO_FAST_WINDOW": _constant(tree, "POWERWALL_AUTO_FAST_WINDOW"),
        "POWERWALL_PRICE_FLIP_CENTS": _constant(tree, "POWERWALL_PRICE_FLIP_CENTS"),
        "SOLAR_FILLS_EXPORT_LIMIT_REASON": "solar_fills_export_limit",
        "control_method": lambda config: config.get("tesla_control_method", "tariff"),
        "local_battery_dispatch_configured": lambda config: bool(config.get("powerwall_local_paired")),
        "optimizer_low_soc_export": lambda runtime: low_soc,
        "gateway_fault_active": lambda runtime: runtime.get("powerwall_local_gateway_fault_until", 0) > time.monotonic(),
        "dt_util": SimpleNamespace(now=lambda: NOW, utcnow=lambda: NOW, UTC=timezone.utc),
        "LIVE_SETTLEMENT_EXPORT_PROVIDERS": frozenset({"AmberPriceCoordinator"}),
        "normalize_min_export_price": lambda value: max(0.0, float(value or 0.0)),
        "export_price_allows_battery_export": lambda price, floor: price > 0 and price >= floor,
    }
    module = ast.fix_missing_locations(ast.Module(body=[ast.ClassDef(
        name="Harness", bases=[], keywords=[], body=body, decorator_list=[])], type_ignores=[]))
    exec(compile(module, str(SOURCE), "exec"), namespace)
    obj = namespace["Harness"]()
    runtime = {"powerwall_local": {"coordinator": SimpleNamespace(
        data=object(), last_success_monotonic=time.monotonic())}}
    obj.battery_system = "tesla"
    obj.entry_id = "e"
    obj.hass = SimpleNamespace(data={"power_sync": {"e": runtime}})
    obj._entry = SimpleNamespace(data={"powerwall_local_paired": paired},
                                 options={"tesla_control_method": method})
    obj._config = SimpleNamespace(interval_minutes=5)
    obj._powerwall_plan_uses_tariff = lambda direction: True
    return obj, runtime


def _guard(mode):
    return SimpleNamespace(manager=SimpleNamespace(snapshot=SimpleNamespace(mode=mode)))


def _plan(obj, actions):
    start = NOW.replace(minute=0)
    schedule = [SimpleNamespace(action=a, timestamp=start + timedelta(minutes=5 * i)) for i, a in enumerate(actions)]
    obj._current_schedule = SimpleNamespace(actions=schedule)
    obj._get_current_action = lambda: schedule[0]


def test_short_auto_block_uses_local_watts_and_sustained_block_keeps_tariff():
    obj, _ = _harness()
    _plan(obj, ["charge", "charge", "self_consumption", "charge"])
    assert obj._powerwall_service_power("charge", 20000) == 20000  # 8 min left: V1R
    _plan(obj, ["charge"] * 6 + ["self_consumption"])
    assert obj._powerwall_service_power("charge", 20000) == 0  # 28 min left: tariff
    _plan(obj, ["discharge", "export", "self_consumption"])
    assert obj._powerwall_service_power("discharge", 15000) == 15000
    # The SOC-cap probe keeps its tariff meaning.
    _plan(obj, ["charge", "self_consumption"])
    assert obj._powerwall_service_power("charge", 1, fast_window=False) == 0


@pytest.mark.parametrize("change", ["tariff_method", "local_method", "active_tariff", "stale",
                                    "fallback", "low_soc", "export_guard", "unreadable_export_guard", "no_power",
                                    "gateway_fault"])
def test_fast_window_keeps_existing_route_when_local_is_not_safe(change):
    obj, runtime = _harness(method={"tariff_method": "tariff", "local_method": "local"}.get(change, "auto"),
                            low_soc=change == "low_soc")
    _plan(obj, ["discharge", "self_consumption"])
    power = 0 if change == "no_power" else 15000
    if change == "active_tariff":
        runtime["force_discharge_state"] = {"active": True, "native_tariff_force": True}
    if change == "stale":
        runtime["powerwall_local"]["coordinator"].last_success_monotonic = time.monotonic() - 120
    if change == "fallback":
        runtime["powerwall_dispatch_fallback_pending"] = True
    if change == "gateway_fault":
        # Ticket 21: a gateway that just failed gets no short local block either.
        runtime["powerwall_local_gateway_fault_until"] = time.monotonic() + 3600
    if change == "export_guard":
        runtime["network_export_guard"] = _guard("active")
    if change == "unreadable_export_guard":
        runtime["network_export_guard"] = object()
    assert obj._powerwall_auto_fast_window("discharge", power) is False
    assert obj._powerwall_service_power("discharge", power) == 0


def test_solar_filled_export_never_uses_the_short_local_block():
    """Local V1R would hold the battery at 0 W, wasting solar above the limit."""
    obj, _ = _harness()
    _plan(obj, ["export", "self_consumption"])
    assert obj._powerwall_service_power("discharge", 15000) == 15000
    obj._get_current_action().reason = "solar_fills_export_limit"
    assert obj._powerwall_service_power("discharge", 15000) == 0
    # A battery export that runs into a solar-only slot keeps one route.
    _plan(obj, ["export", "export", "self_consumption"])
    obj._current_schedule.actions[1].reason = "solar_fills_export_limit"
    assert obj._powerwall_service_power("discharge", 15000) == 0


@pytest.mark.parametrize(
    ("change", "local_limit", "cloud_limit", "expected"),
    [
        (None, -5, None, 5.0),
        (None, -1_000_000_000, -5, None),  # the fresh gateway read wins
        ("stale", -5, -5, 5.0),
        ("stale", -5, -1_000_000_000, None),
        ("stale", -5, None, None),
        ("local_route", -5, -5, None),
        ("other_brand", -5, -5, None),
    ],
)
def test_solar_fill_needs_the_gateways_own_export_limit(
    change, local_limit, cloud_limit, expected,
):
    path = SOURCE.parents[1] / "tesla_export_limit.py"
    source = path.read_text().replace(
        "from .solar_surplus_config import BATTERY_FULL_RESERVE_BYPASS_SOC",
        "BATTERY_FULL_RESERVE_BYPASS_SOC = 99",
    )
    helper = {}
    exec(compile(source, str(path), "exec"), helper)
    obj, runtime = _harness()
    coordinator = runtime["powerwall_local"]["coordinator"]
    coordinator.data = SimpleNamespace(
        raw={"config": {"site_info": {"min_site_meter_power_ac": local_limit}}})
    if change == "stale":
        coordinator.last_success_monotonic = time.monotonic() - 600
    if change == "local_route":
        obj._powerwall_plan_uses_tariff = lambda direction: False
    if change == "other_brand":
        obj.battery_system = "sungrow"
    method_globals = type(obj)._powerwall_solar_fill_export_limit_kw.__globals__
    method_globals.update(
        SimpleNamespace=SimpleNamespace,
        native_export_limit_kw=helper["native_export_limit_kw"],
        routing_site_info=lambda energy: (
            None if cloud_limit is None
            else {"min_site_meter_power_ac": cloud_limit}),
    )

    assert obj._powerwall_solar_fill_export_limit_kw() == expected


@pytest.mark.parametrize(
    ("confirmed", "configured_w", "gateway_kw", "change", "expected"),
    [
        (None, 5000, None, None, None),  # off by default
        (False, 5000, None, None, None),
        ("true", 5000, None, None, None),  # only an explicit confirmation counts
        (True, 5000, None, None, 5.0),
        (True, 5000, 10.0, None, 5.0),
        (True, 5000, 3.0, None, 3.0),
        (True, None, None, None, None),  # nothing was confirmed
        (False, 5000, 5.0, None, 5.0),
        (True, 5000, None, "local_route", None),
        (True, 5000, None, "other_brand", None),
    ],
)
def test_solar_fill_accepts_a_confirmed_external_export_limit(
    confirmed, configured_w, gateway_kw, change, expected,
):
    obj, _ = _harness()
    if confirmed is not None:
        obj._entry.options["enforced"] = confirmed
    if configured_w is not None:
        obj._entry.options["export_w"] = configured_w
    # A detected value must not stand in for the number the user confirmed.
    obj._resolve_max_grid_export_w = lambda: configured_w or 7000
    obj._powerwall_gateway_export_limit_kw = lambda: gateway_kw
    if change == "local_route":
        obj._powerwall_plan_uses_tariff = lambda direction: False
    if change == "other_brand":
        obj.battery_system = "sungrow"

    assert obj._powerwall_solar_fill_export_limit_kw() == expected


def test_disabled_export_guard_does_not_keep_short_exports_on_tariff():
    # Setup creates a guard for every entry, so its presence alone means nothing.
    obj, runtime = _harness()
    runtime["network_export_guard"] = _guard("off")
    _plan(obj, ["export", "self_consumption", "export"])
    assert obj._powerwall_service_power("discharge", 10000) == 10000
    _plan(obj, ["export"] * 6 + ["self_consumption"])
    assert obj._powerwall_service_power("discharge", 10000) == 0


def test_missing_schedule_keeps_tariff_route():
    obj, _ = _harness()
    obj._get_current_action = lambda: (_ for _ in ()).throw(AttributeError("_current_schedule"))
    assert obj._powerwall_remaining_block("charge") is None
    assert obj._powerwall_service_power("charge", 20000) == 0


def test_local_dispatch_episode_detection():
    obj, runtime = _harness()
    assert obj._powerwall_force_on_local_dispatch("charge") is False
    runtime["force_charge_state"] = {"active": True, "powerwall_local_dispatch": True}
    assert obj._powerwall_force_on_local_dispatch("charge") is True
    runtime["force_charge_state"]["native_tariff_force"] = True
    assert obj._powerwall_force_on_local_dispatch("charge") is False


def _amber(general, feed_in):
    return {"current": [
        {"type": "CurrentInterval", "channelType": "general", "perKwh": general, "nemTime": "t"},
        {"type": "CurrentInterval", "channelType": "feedIn", "perKwh": feed_in, "nemTime": "t"}]}


def _price_update_harness(method="auto"):
    obj, runtime = _harness(method=method)
    obj._enabled = True
    obj._is_dynamic_pricing = True
    obj._seconds_until_initial_optimization_allowed = lambda: 0
    obj.price_coordinator = SimpleNamespace(data=_amber(14.0, -8.0))
    obj._solve_live_prices_c = obj._live_current_prices_c()
    obj._price_update_generation_key = lambda: ("t",)
    obj._last_price_triggered_optimization = NOW
    obj._last_price_triggered_generation = ("t",)
    started = []
    obj._run_optimization = lambda **kw: ("run", kw)
    obj.hass.async_create_background_task = lambda coro, name: started.append((coro, name)) or SimpleNamespace(done=lambda: False)
    return obj, started


def test_price_flip_against_active_charge_resolves_once():
    obj, started = _price_update_harness()
    obj._get_active_force_state = lambda: {"active": True, "source": "optimizer", "type": "charge"}
    assert obj._live_current_prices_c() == (14.0, 8.0)
    obj.price_coordinator.data = _amber(18.0, -8.0)  # small move: keep the force
    obj._on_price_update()
    assert started == []
    obj.price_coordinator.data = _amber(70.0, -60.0)  # spike: re-solve now
    obj._on_price_update()
    assert [name for _, name in started] == ["powersync_price_flip_reoptimize"]
    assert started[0][0] == ("run", {"execution_trigger": "price_flip"})
    assert obj._solve_live_prices_c == (70.0, 60.0)
    obj._on_price_update()  # same price, solve in flight: no duplicate
    assert len(started) == 1


def test_price_flip_against_active_discharge_and_tariff_method_unchanged():
    obj, started = _price_update_harness()
    obj._get_active_force_state = lambda: {"active": True, "source": "optimizer", "type": "discharge"}
    obj.price_coordinator.data = _amber(14.0, 5.0)  # export value 8c -> -5c
    obj._on_price_update()
    assert len(started) == 1
    tariff, tariff_started = _price_update_harness(method="tariff")
    tariff._get_active_force_state = lambda: {"active": True, "source": "optimizer", "type": "charge"}
    tariff.price_coordinator.data = _amber(90.0, -8.0)
    tariff._on_price_update()
    assert tariff_started == []


def test_local_episode_skips_anti_thrash_commitment_in_source():
    source = SOURCE.read_text()
    tree = ast.parse(source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OptimizationCoordinator")
    for name, direction in (("_optimizer_force_charge_commitment_remaining", "charge"),
                            ("_optimizer_force_discharge_commitment_remaining", "discharge")):
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name)
        text = ast.get_source_segment(source, method)
        assert f'self._powerwall_force_on_local_dispatch("{direction}")' in text
