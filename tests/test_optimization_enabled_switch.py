"""Regression tests for the Smart Optimization configuration switch."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
CONST_PATH = ROOT / "custom_components" / "power_sync" / "const.py"
INIT_PATH = ROOT / "custom_components" / "power_sync" / "__init__.py"
COORDINATOR_PATH = ROOT / "custom_components" / "power_sync" / "optimization" / "coordinator.py"
SETTINGS_METADATA_PATH = ROOT / "custom_components" / "power_sync" / "settings_metadata.py"
SWITCH_PATH = ROOT / "custom_components" / "power_sync" / "switch.py"


def test_optimization_enabled_switch_is_registered_as_config_entity():
    const_source = CONST_PATH.read_text()
    switch_source = SWITCH_PATH.read_text()

    assert 'SWITCH_TYPE_OPTIMIZATION_ENABLED = "optimization_enabled"' in const_source
    assert "OptimizationEnabledSwitch(" in switch_source
    assert "key=SWITCH_TYPE_OPTIMIZATION_ENABLED" in switch_source
    assert 'name="Enable Smart Optimization"' in switch_source
    assert "class OptimizationEnabledSwitch(SwitchEntity):" in switch_source
    assert "_attr_entity_category = EntityCategory.CONFIG" in switch_source


def test_auto_apply_optimizer_reserve_switch_is_registered_as_config_entity():
    const_source = CONST_PATH.read_text()
    switch_source = SWITCH_PATH.read_text()

    assert (
        'SWITCH_TYPE_OPTIMIZATION_AUTO_APPLY_RESERVE = "optimization_auto_apply_reserve"'
        in const_source
    )
    assert (
        'CONF_OPTIMIZATION_AUTO_APPLY_RESERVE = "optimization_auto_apply_reserve"'
        in const_source
    )
    assert 'CONF_OPTIMIZATION_MANUAL_RESERVE = "optimization_manual_reserve"' in const_source
    assert "AutoApplyOptimizerReserveSwitch(" in switch_source
    assert "key=SWITCH_TYPE_OPTIMIZATION_AUTO_APPLY_RESERVE" in switch_source
    assert 'name="Auto-Apply Optimizer Reserve"' in switch_source
    assert "class AutoApplyOptimizerReserveSwitch(SwitchEntity):" in switch_source
    assert "set_auto_apply_reserve_enabled(True)" in switch_source
    assert "set_auto_apply_reserve_enabled(False)" in switch_source
    assert "CONF_OPTIMIZATION_MANUAL_RESERVE" in switch_source


def test_optimization_enabled_switch_persists_provider_and_enabled_flag():
    switch_source = SWITCH_PATH.read_text()

    assert "new_data[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_POWERSYNC" in switch_source
    assert "new_options[CONF_OPTIMIZATION_PROVIDER] = OPT_PROVIDER_POWERSYNC" in switch_source
    assert "new_options[CONF_OPTIMIZATION_ENABLED] = True" in switch_source
    assert "new_options[CONF_OPTIMIZATION_ENABLED] = False" in switch_source


def test_spread_export_switch_is_registered_and_capability_gated():
    const_source = CONST_PATH.read_text()
    switch_source = SWITCH_PATH.read_text()

    assert 'CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED = "optimization_spread_export_enabled"' in const_source
    assert 'CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED = "optimization_spread_import_enabled"' in const_source
    assert 'SWITCH_TYPE_OPTIMIZATION_SPREAD_EXPORT = "optimization_spread_export"' in const_source
    assert 'SWITCH_TYPE_OPTIMIZATION_SPREAD_IMPORT = "optimization_spread_import"' in const_source
    assert "TARGET_EXPORT_POWER_BATTERY_SYSTEMS = {" in const_source
    assert "TARGET_CHARGE_POWER_BATTERY_SYSTEMS = {" in const_source
    # Tesla gains power-target switches once local battery dispatch is paired.
    assert 'local_power_targets = battery_system == "tesla" and local_battery_dispatch_configured(' in switch_source
    assert "if battery_system in TARGET_EXPORT_POWER_BATTERY_SYSTEMS or local_power_targets:" in switch_source
    assert "if battery_system in TARGET_CHARGE_POWER_BATTERY_SYSTEMS or local_power_targets:" in switch_source
    assert "class SpreadExportSwitch(SwitchEntity):" in switch_source
    assert "class SpreadImportSwitch(SwitchEntity):" in switch_source
    assert "_attr_entity_category = EntityCategory.CONFIG" in switch_source
    assert "set_spread_export_enabled(True)" in switch_source
    assert "set_spread_export_enabled(False)" in switch_source
    assert "set_spread_import_enabled(True)" in switch_source
    assert "set_spread_import_enabled(False)" in switch_source
    assert "await _reoptimize_if_enabled(self._coordinator, changed)" in switch_source


def test_disable_idle_switch_is_registered_for_every_provider():
    const_source = CONST_PATH.read_text()
    switch_source = SWITCH_PATH.read_text()
    coordinator_source = COORDINATOR_PATH.read_text()
    init_source = INIT_PATH.read_text()

    assert 'CONF_OPTIMIZATION_DISABLE_IDLE = "optimization_disable_idle"' in const_source
    assert 'SWITCH_TYPE_OPTIMIZATION_DISABLE_IDLE = "optimization_disable_idle"' in const_source
    assert "LEGACY_NO_IDLE_MODE_PROVIDERS_V8 = frozenset({" in const_source
    assert "def supports_no_idle_mode_provider" not in const_source
    assert "supports_no_idle_mode_provider" not in switch_source
    assert 'hass.data[DOMAIN][entry.entry_id]["switch_add_disable_idle"]' in switch_source
    assert "DisableIdleModeSwitch(" in switch_source
    assert "class DisableIdleModeSwitch(SwitchEntity):" in switch_source
    assert 'self._attr_name = "No Idle Mode"' in switch_source
    assert "set_disable_idle_enabled(True)" in switch_source
    assert "set_disable_idle_enabled(False)" in switch_source
    assert "def set_disable_idle_enabled(self, enabled: bool) -> bool:" in coordinator_source
    assert "supports_no_idle_mode_provider" not in coordinator_source
    assert "def _supports_disable_idle_mode" not in coordinator_source
    assert '"disable_idle_enabled": self.disable_idle_enabled' in coordinator_source
    assert '"disable_idle_enabled": opt_coordinator.disable_idle_enabled' in init_source
    assert "CONF_OPTIMIZATION_DISABLE_IDLE" in init_source
    assert "supports_no_idle_mode_provider" not in init_source
    assert "await _reoptimize_if_enabled(self._coordinator, changed)" in switch_source


def test_spread_export_setting_is_exposed_through_api_and_coordinator():
    init_source = INIT_PATH.read_text()
    coordinator_source = COORDINATOR_PATH.read_text()

    assert '"spread_export_enabled": opt_coordinator._config.spread_export_enabled' in init_source
    assert '"spread_import_enabled": opt_coordinator._config.spread_import_enabled' in init_source
    assert 'new_options[CONF_OPTIMIZATION_SPREAD_EXPORT_ENABLED] = bool(settings["spread_export_enabled"])' in init_source
    assert 'new_options[CONF_OPTIMIZATION_SPREAD_IMPORT_ENABLED] = bool(settings["spread_import_enabled"])' in init_source
    # Reported as the effective value: config AND the energy coordinator's capability.
    assert '"spread_export_enabled": self.spread_export_enabled' in coordinator_source
    assert 'getattr(getattr(self, "energy_coordinator", None), "supports_spread_export", True)' in coordinator_source
    assert '"spread_import_enabled": self._config.spread_import_enabled' in coordinator_source
    assert "def set_spread_export_enabled(self, enabled: bool) -> bool:" in coordinator_source
    assert "def set_spread_import_enabled(self, enabled: bool) -> bool:" in coordinator_source


def test_optimizer_mode_switches_reoptimize_after_change():
    switch_source = SWITCH_PATH.read_text()
    coordinator_source = COORDINATOR_PATH.read_text()

    assert "async def _reoptimize_if_enabled(coordinator: Any, changed: bool) -> None:" in switch_source
    assert 'and bool(getattr(coordinator, "enabled", False))' in switch_source
    assert "await coordinator.force_reoptimize()" in switch_source
    assert "self._coordinator.set_profit_max_mode(True)" in switch_source
    assert "self._coordinator.set_profit_max_mode(False)" in switch_source
    assert "changed = self._coordinator.set_charge_by_time_enabled(True)" in switch_source
    assert "changed = self._coordinator.set_charge_by_time_enabled(False)" in switch_source
    assert "changed = self._coordinator.set_disable_idle_enabled(True)" in switch_source
    assert "changed = self._coordinator.set_disable_idle_enabled(False)" in switch_source
    assert "changed = self._coordinator.set_spread_export_enabled(True)" in switch_source
    assert "changed = self._coordinator.set_spread_export_enabled(False)" in switch_source
    assert "changed = self._coordinator.set_spread_import_enabled(True)" in switch_source
    assert "changed = self._coordinator.set_spread_import_enabled(False)" in switch_source
    assert "def set_profit_max_mode(self, enabled: bool) -> bool:" in coordinator_source
    assert "def set_charge_by_time_enabled(" in coordinator_source
    assert "publish: bool = True" in coordinator_source


def test_charge_by_time_switch_is_registered_as_config_entity():
    const_source = CONST_PATH.read_text()
    switch_source = SWITCH_PATH.read_text()
    init_source = INIT_PATH.read_text()

    assert 'CONF_CHARGE_BY_TIME_ENABLED = "charge_by_time_enabled"' in const_source
    assert 'CONF_CHARGE_BY_TIME_TARGET_TIME = "charge_by_time_target_time"' in const_source
    assert 'CONF_CHARGE_BY_TIME_TARGET_SOC = "charge_by_time_target_soc"' in const_source
    assert 'SWITCH_TYPE_CHARGE_BY_TIME = "charge_by_time"' in const_source
    assert "ChargeByTimeSwitch(" in switch_source
    assert "class ChargeByTimeSwitch(SwitchEntity):" in switch_source
    assert 'self._attr_name = "Charge By Time"' in switch_source
    assert 'hass.data[DOMAIN][entry.entry_id]["switch_add_charge_by_time"]' in switch_source
    assert "switch_add_charge_by_time" in init_source


def test_charge_by_time_config_migration_preserves_legacy_profit_max_targets():
    init_source = INIT_PATH.read_text()
    config_flow_source = (ROOT / "custom_components" / "power_sync" / "config_flow.py").read_text()

    assert "VERSION = 11" in config_flow_source
    assert "if config_entry.version == 6:" in init_source
    assert "CONF_CHARGE_BY_TIME_ENABLED" in init_source
    assert "_read_legacy(CONF_PROFIT_MAX_ENABLED, False)" in init_source
    assert "CONF_CHARGE_BY_TIME_TARGET_TIME" in init_source
    assert "CONF_CHARGE_BY_TIME_TARGET_SOC" in init_source
    assert "version=7" in init_source


def _no_idle_v8_migration():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_migrate_no_idle_provider_scope_v8"
    )
    namespace: dict[str, Any] = {
        "Any": Any,
        "CONF_ELECTRICITY_PROVIDER": "electricity_provider",
        "CONF_OPTIMIZATION_DISABLE_IDLE": "optimization_disable_idle",
        "LEGACY_NO_IDLE_MODE_PROVIDERS_V8": frozenset(
            {
                "flow_power",
                "globird",
                "covau",
                "aemo_vpp",
                "other",
                "tou_only",
                "nz",
            }
        ),
    }
    exec(
        compile(ast.Module(body=[function], type_ignores=[]), INIT_PATH, "exec"),
        namespace,
    )
    return namespace["_migrate_no_idle_provider_scope_v8"]


def test_no_idle_v8_migration_preserves_visible_values():
    migrate = _no_idle_v8_migration()

    for enabled in (True, False):
        data, options, cleared = migrate(
            {"electricity_provider": "flow_power"},
            {"optimization_disable_idle": enabled},
        )

        assert data == {"electricity_provider": "flow_power"}
        assert options["optimization_disable_idle"] is enabled
        assert cleared is False


def test_no_idle_v8_migration_clears_hidden_and_unknown_provider_values():
    migrate = _no_idle_v8_migration()

    for provider in ("amber", "octopus", "epex", "localvolts", "future_tariff", None):
        data, options, cleared = migrate(
            {
                "electricity_provider": provider,
                "optimization_disable_idle": True,
            },
            {"optimization_disable_idle": True},
        )

        assert data["optimization_disable_idle"] is False
        assert options["optimization_disable_idle"] is False
        assert cleared is True


def test_no_idle_v8_migration_normalizes_malformed_boolean_without_activating():
    migrate = _no_idle_v8_migration()

    data, options, cleared = migrate(
        {"electricity_provider": "flow_power"},
        {"optimization_disable_idle": "false"},
    )

    assert data == {"electricity_provider": "flow_power"}
    assert options["optimization_disable_idle"] is False
    assert cleared is False


def test_no_idle_v8_to_v9_migration_is_version_scoped():
    init_source = INIT_PATH.read_text()

    assert "if config_entry.version == 8:" in init_source
    assert "_migrate_no_idle_provider_scope_v8(" in init_source
    assert "version=9" in init_source


def _curtailment_threshold_v9_migration():
    source = INIT_PATH.read_text()
    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_migrate_curtailment_export_threshold_v9"
    )
    namespace: dict[str, Any] = {"Any": Any}
    exec(
        compile(ast.Module(body=[function], type_ignores=[]), INIT_PATH, "exec"),
        namespace,
    )
    return namespace["_migrate_curtailment_export_threshold_v9"]


def test_curtailment_threshold_v9_to_v10_migration_replaces_legacy_default():
    migrate = _curtailment_threshold_v9_migration()

    data, options = migrate(
        {"curtailment_export_threshold_cents": "1.0", "keep": "data"},
        {"curtailment_export_threshold_cents": 1.0, "keep": "options"},
    )

    assert data == {"curtailment_export_threshold_cents": 0.0, "keep": "data"}
    assert options == {"curtailment_export_threshold_cents": 0.0, "keep": "options"}


def test_curtailment_threshold_v9_to_v10_migration_preserves_custom_values():
    migrate = _curtailment_threshold_v9_migration()

    data, options = migrate(
        {"curtailment_export_threshold_cents": -0.5},
        {"curtailment_export_threshold_cents": 2.5},
    )

    assert data["curtailment_export_threshold_cents"] == -0.5
    assert options["curtailment_export_threshold_cents"] == 2.5


def test_auto_apply_reserve_setting_is_exposed_through_api_and_coordinator():
    init_source = INIT_PATH.read_text()
    coordinator_source = COORDINATOR_PATH.read_text()

    assert '"auto_apply_reserve_enabled": opt_coordinator.auto_apply_reserve_enabled' in init_source
    assert '"manual_backup_reserve": (' in init_source
    assert 'if "auto_apply_reserve_enabled" in settings:' in init_source
    assert 'CONF_OPTIMIZATION_MANUAL_RESERVE' in init_source
    assert '"auto_apply_reserve_enabled": self.auto_apply_reserve_enabled' in coordinator_source
    assert '"manual_backup_reserve": self.manual_backup_reserve' in coordinator_source
    assert "async def set_auto_apply_reserve_enabled(" in coordinator_source
    assert "rerun: bool = True" in coordinator_source
    assert "self._schedule_settings_reoptimization()" in coordinator_source
    assert "def _apply_auto_reserve_recommendation(" in coordinator_source


def test_auto_apply_reserve_recommendation_uses_manual_reference_floor():
    coordinator_source = COORDINATOR_PATH.read_text()

    assert "reference_reserve_floor = (" in coordinator_source
    assert 'getattr(self, "_manual_backup_reserve", None)' in coordinator_source
    assert "solve_reserve_override = (" in coordinator_source
    assert (
        "result: OptimizerResult = await _run_optimizer_once(\n"
        "                solve_reserve_override"
    ) in coordinator_source
    assert "used_reference_override = solve_reserve_override is not None" in coordinator_source
    assert (
        '(proposed_reserve_floor is not None or used_reference_override)\n'
        '                and not getattr(result, "degraded", False)'
    ) in coordinator_source
    assert "result = await _run_optimizer_once(proposed_reserve_floor)" in coordinator_source
    assert "result = self._optimizer.reconcile_result_with_schedule(" in coordinator_source
    assert "self._set_active_export_reserve_floor_slots(None, None)" in coordinator_source


def test_max_grid_import_setting_is_exposed_through_api_and_coordinator():
    const_source = CONST_PATH.read_text()
    init_source = INIT_PATH.read_text()
    coordinator_source = COORDINATOR_PATH.read_text()
    metadata_source = SETTINGS_METADATA_PATH.read_text()

    assert 'CONF_OPTIMIZATION_MAX_GRID_IMPORT_W = "optimization_max_grid_import_w"' in const_source
    assert 'CONF_OPTIMIZATION_MAX_GRID_EXPORT_W = "optimization_max_grid_export_w"' in const_source
    assert 'CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE = "optimization_max_grid_charge_price"' in const_source
    assert 'CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP = "optimization_grid_charge_soc_cap"' in const_source
    assert '"max_grid_import_w": opt_coordinator._config.max_grid_import_w' in init_source
    assert '"max_grid_export_w": opt_coordinator._config.max_grid_export_w' in init_source
    assert '"max_grid_charge_price": (' in init_source
    assert '"grid_charge_soc_cap": max(' in init_source
    assert '"settings_groups": _optimizer_settings_groups()' in init_source
    assert '"max_grid_import_w": self._config.max_grid_import_w' in coordinator_source
    assert '"max_grid_export_w": self._config.max_grid_export_w' in coordinator_source
    assert '"max_grid_charge_price": (' in coordinator_source
    assert '"grid_charge_soc_cap": int(' in coordinator_source
    assert '"max_grid_import_w": {' in metadata_source
    assert '"max_grid_export_w": {' in metadata_source
    # `owner` is now uniformly "optimizer"; the site-level grouping these two
    # settings need moved to `section` (commit 5e254248).
    assert metadata_source.count('"section": "grid_site_constraints"') >= 2
    assert '"max_grid_charge_price": {' in metadata_source
    assert '"grid_charge_soc_cap": {' in metadata_source
    assert '"settings_schema": optimizer_settings_schema(local_power_control=local_power_control)' in init_source
    assert '"settings_schema": optimizer_settings_schema()' in coordinator_source
    assert "CONF_OPTIMIZATION_MAX_GRID_IMPORT_W" in init_source
    assert "CONF_OPTIMIZATION_MAX_GRID_EXPORT_W" in init_source
    assert "CONF_OPTIMIZATION_MAX_GRID_CHARGE_PRICE" in init_source
    assert "CONF_OPTIMIZATION_GRID_CHARGE_SOC_CAP" in init_source
    assert "CONF_OPTIMIZATION_MAX_GRID_IMPORT_W" in coordinator_source
    assert "CONF_OPTIMIZATION_MAX_GRID_EXPORT_W" in coordinator_source


def test_amber_confidence_switch_saves_and_replans_only_when_optimizer_enabled():
    import ast
    import asyncio
    from types import SimpleNamespace
    from typing import Any
    source = ast.parse(SWITCH_PATH.read_text())
    cls = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == 'AmberForecastConfidenceSwitch')
    replan = next(n for n in source.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_reoptimize_if_enabled')
    class Entity:
        def async_write_ha_state(self):
            pass
    class Coordinator:
        amber_forecast_confidence_enabled = False
        enabled = False
        replans = 0
        def set_amber_forecast_confidence_enabled(self, value):
            changed = self.amber_forecast_confidence_enabled != value
            self.amber_forecast_confidence_enabled = value
            return changed
        async def force_reoptimize(self):
            self.replans += 1
    ns = dict(SwitchEntity=Entity, HomeAssistant=Any, ConfigEntry=Any, Any=Any,
        EntityCategory=SimpleNamespace(CONFIG='config'), DOMAIN='power_sync',
        callback=lambda f: f, SWITCH_TYPE_AMBER_FORECAST_CONFIDENCE='amber_forecast_confidence',
        __name__='power_sync.switch', __package__='power_sync')
    exec(compile(ast.Module(body=[replan, cls], type_ignores=[]), str(SWITCH_PATH), 'exec'), ns)
    # The constructor imports its canonical const; avoid importing HA.
    import sys
    import types
    package = types.ModuleType('power_sync')
    package.__path__ = [str(CONST_PATH.parent)]
    const = types.ModuleType('power_sync.const')
    const.CONF_AMBER_FORECAST_CONFIDENCE_ENABLED = 'amber_forecast_confidence_enabled'
    real_const = CONST_PATH.read_text()
    assert 'DEFAULT_AMBER_FORECAST_CONFIDENCE_ENABLED = True' in real_const
    const.DEFAULT_AMBER_FORECAST_CONFIDENCE_ENABLED = True
    from unittest.mock import patch
    with patch.dict(sys.modules, {'power_sync': package, 'power_sync.const': const}):
        coordinator = Coordinator()
        # Never saved: on by default. A saved off choice stays off.
        unset = ns['AmberForecastConfidenceSwitch'](
            SimpleNamespace(), SimpleNamespace(entry_id='new', options={}, data={}), coordinator)
        assert unset._attr_is_on is True
        saved_off = ns['AmberForecastConfidenceSwitch'](
            SimpleNamespace(),
            SimpleNamespace(entry_id='old', options={'amber_forecast_confidence_enabled': False}, data={}),
            coordinator)
        assert saved_off._attr_is_on is False
        entry = SimpleNamespace(entry_id='one', options={}, data={})
        switch = ns['AmberForecastConfidenceSwitch'](SimpleNamespace(), entry, coordinator)
        asyncio.run(switch.async_turn_on())
        assert switch.is_on is True
        assert coordinator.replans == 0
        coordinator.enabled = True
        asyncio.run(switch.async_turn_off())
        assert switch.is_on is False
        assert coordinator.replans == 1
        asyncio.run(switch.async_turn_off())
        assert coordinator.replans == 1


def _switch_turn_off():
    """Execute the real HA switch turn-off without loading all HA platforms."""
    import logging

    tree = ast.parse(SWITCH_PATH.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "OptimizationEnabledSwitch")
    method = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_turn_off")
    namespace = dict(Any=object, DOMAIN="power_sync", _LOGGER=logging.getLogger(__name__),
                     CONF_OPTIMIZATION_ENABLED="optimization_enabled")
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(SWITCH_PATH), "exec"), namespace)
    return namespace[method.name]


def _turn_off_fixture(coordinator):
    from types import SimpleNamespace
    from unittest.mock import Mock

    events: list[str] = []
    entry = SimpleNamespace(entry_id="one", options={"optimization_enabled": True})
    entry_data = {} if coordinator is None else {"optimization_coordinator": coordinator}

    def update(_entry, *, options):
        # The options write triggers the reload/unload, which refuses hardware
        # writes ("Powerwall setup is stopping"). Cleanup must already be done.
        events.append(("options", options["optimization_enabled"]))

    hass = SimpleNamespace(
        data={"power_sync": {"one": entry_data}},
        config_entries=SimpleNamespace(async_update_entry=update),
    )
    switch = SimpleNamespace(hass=hass, _entry=entry, _attr_is_on=True, async_write_ha_state=Mock())
    return switch, events


def test_switch_off_restores_idle_hold_before_reload():
    """ticket-236: switch-off during an IDLE hold left the 12% reserve on Tesla."""
    import asyncio

    class Coordinator:
        enabled = True

        def __init__(self, events):
            self.events = events
            self.pre_idle_backup_reserve = 0
            self.battery_reserve = 12

        async def disable(self):
            self.events.append("disable")
            self.battery_reserve = self.pre_idle_backup_reserve
            self.enabled = False

    events: list = []
    coordinator = Coordinator(events)
    switch, events_out = _turn_off_fixture(coordinator)
    coordinator.events = events_out
    asyncio.run(_switch_turn_off()(switch))

    assert events_out == ["disable", ("options", False)]
    assert coordinator.battery_reserve == 0
    assert switch._attr_is_on is False


def test_switch_off_still_persists_when_cleanup_fails_or_optimizer_absent():
    import asyncio

    class Failing:
        enabled = True

        async def disable(self):
            raise RuntimeError("optimizer_restore_pending")

    class Disabled:
        enabled = False

        async def disable(self):  # pragma: no cover - must not be called
            raise AssertionError("an already-disabled optimizer must not be stopped again")

    for coordinator in (Failing(), Disabled(), None):
        switch, events = _turn_off_fixture(coordinator)
        asyncio.run(_switch_turn_off()(switch))
        assert events == [("options", False)]
        assert switch._attr_is_on is False


def test_switch_off_retries_unfinished_restore_while_setup_is_live():
    """A disabled optimizer with a pending shutdown restore must finish it before reload."""
    import asyncio

    class Pending:
        enabled = False
        _pending_shutdown_licensing = True

        def __init__(self):
            self.calls = 0

        async def disable(self):
            self.calls += 1
            self._pending_shutdown_licensing = None

    coordinator = Pending()
    switch, events = _turn_off_fixture(coordinator)
    asyncio.run(_switch_turn_off()(switch))
    assert coordinator.calls == 1
    assert events == [("options", False)]
