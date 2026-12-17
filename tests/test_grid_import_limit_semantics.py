"""Grid import limit: blank uses the battery's own limit, 0 W means no grid import.

Before config entry version 11 a saved 0 meant "no limit". The migration
clears those so existing setups keep their behaviour, and the legacy
``max_grid_import_w`` settings key keeps "0 clears" for older mobile apps.
"""

from __future__ import annotations

import ast
import math
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "power_sync"
KEY = "optimization_max_grid_import_w"


def _functions(path: Path, *names: str, namespace: dict[str, Any]) -> dict[str, Any]:
    tree = ast.parse(path.read_text())
    nodes = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in names]
    assert {n.name for n in nodes} == set(names)
    for node in nodes:
        node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


def _migration():
    namespace = _functions(
        COMPONENT / "__init__.py",
        "_migrate_grid_import_limit_zero_v10",
        namespace={"Any": Any, "Mapping": Mapping, "CONF_OPTIMIZATION_MAX_GRID_IMPORT_W": KEY},
    )
    return namespace["_migrate_grid_import_limit_zero_v10"]


def test_v10_to_v11_migration_clears_a_saved_zero():
    data, options = _migration()({KEY: 0, "keep": 1}, {KEY: "0.0", "keep": 2})
    assert data == {"keep": 1}
    assert options == {"keep": 2}


def test_v10_to_v11_migration_keeps_real_limits_and_other_settings():
    data, options = _migration()({KEY: 14500}, {"other": 0})
    assert data == {KEY: 14500}
    assert options == {"other": 0}


def test_migration_is_wired_to_version_11():
    init_source = (COMPONENT / "__init__.py").read_text()
    assert "if config_entry.version == 10:" in init_source
    assert "version=11" in init_source
    assert "VERSION = 11" in (COMPONENT / "config_flow.py").read_text()


def _coordinator(saved: Any, native: float | None = None) -> SimpleNamespace:
    namespace = _functions(
        COMPONENT / "optimization" / "coordinator.py",
        "_effective_charge_and_import_limits",
        namespace={"math": math},
    )
    coordinator = SimpleNamespace(
        _config=SimpleNamespace(max_charge_w=5000, max_grid_import_w=saved),
        _local_powerwall_plan_limits=lambda: {} if native is None else {"max_grid_import_w": native},
    )
    coordinator.limits = lambda: namespace["_effective_charge_and_import_limits"](coordinator)
    return coordinator


def test_saved_zero_is_a_real_limit_for_the_plan():
    assert _coordinator(0).limits() == (5000, 0)
    assert _coordinator(0, native=8000).limits() == (5000, 0)


def test_blank_uses_the_battery_limit():
    assert _coordinator(None).limits() == (5000, None)
    assert _coordinator(None, native=8000).limits() == (5000, 8000)
    assert _coordinator("").limits() == (5000, None)


def test_lower_of_saved_and_battery_limit_applies():
    assert _coordinator(10000, native=8000).limits() == (5000, 8000)
    assert _coordinator(6000, native=8000).limits() == (5000, 6000)


def _update_config(config: SimpleNamespace):
    namespace = _functions(
        COMPONENT / "optimization" / "coordinator.py",
        "update_config",
        "_normalize_optional_power_w",
        "_normalize_optional_export_power_w",
        namespace={"Any": Any, "FIXED_OPTIMIZATION_INTERVAL_MINUTES": 5},
    )
    # BatteryOptimizer has helpers with the same names; take the coordinator's update_config.
    coordinator = SimpleNamespace(
        _config=config,
        _optimizer=None,
        energy_coordinator=None,
        _normalize_optional_power_w=namespace["_normalize_optional_power_w"],
        _normalize_optional_export_power_w=namespace["_normalize_optional_export_power_w"],
    )
    return lambda **kwargs: namespace["update_config"](coordinator, **kwargs)


def test_legacy_settings_key_still_clears_on_zero():
    config = SimpleNamespace(max_grid_import_w=7000, interval_minutes=5)
    _update_config(config)(max_grid_import_w=0)
    assert config.max_grid_import_w is None


def test_new_settings_key_keeps_zero_and_clears_on_blank():
    config = SimpleNamespace(max_grid_import_w=7000, interval_minutes=5)
    update = _update_config(config)
    update(max_grid_import_limit_w=0)
    assert config.max_grid_import_w == 0
    update(max_grid_import_limit_w=None)
    assert config.max_grid_import_w is None
    update(max_grid_import_limit_w=9000)
    assert config.max_grid_import_w == 9000


def test_setup_forms_leave_the_import_limit_optional():
    source = (COMPONENT / "config_flow.py").read_text()
    assert "vol.Required(\n                        CONF_OPTIMIZATION_MAX_GRID_IMPORT_W" not in source
    assert "default=current_max_grid_import_kw" not in source
    assert source.count('{"suggested_value": current_max_grid_import_kw}') == 2
    for name in ("strings.json", "translations/en.json"):
        text = (COMPONENT / name).read_text()
        assert "Set 0 for no site import cap" not in text
        assert "enter 0 if no grid import is allowed" in text.lower()


def test_zero_limit_reaches_the_optimizer_as_strict():
    source = (COMPONENT / "optimization" / "coordinator.py").read_text()
    assert "strict_grid_import_limit=self._config.max_grid_import_w == 0" in source
    assert "strict_grid_import_limit=import_limit_w == 0" in source
