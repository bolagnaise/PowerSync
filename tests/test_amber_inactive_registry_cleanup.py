"""Switching away from Amber removes Amber-only registry rows (ticket-236)."""

from __future__ import annotations

from pathlib import Path
import re
from types import SimpleNamespace

from conftest import load_power_sync_submodule

COMPONENT_ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
registry_compat = load_power_sync_submodule("registry_compat")

AMBER_SENSOR_KEYS = (
    "amber_forecast_accuracy",
    "amber_usage_today_cost",
    "amber_usage_yesterday_cost",
    "amber_usage_yesterday_savings",
    "amber_usage_month_cost",
    "amber_usage_month_savings",
)


class _FakeEntityRegistry:
    def __init__(self, entries):
        self.entities = {entry.entity_id: entry for entry in entries}
        self.removed: list[str] = []

    def async_remove(self, entity_id: str) -> None:
        self.removed.append(entity_id)
        self.entities.pop(entity_id, None)


def _row(entity_id, unique_id, *, platform="power_sync", entry_id="entry-1"):
    return SimpleNamespace(
        entity_id=entity_id, unique_id=unique_id, platform=platform, config_entry_id=entry_id
    )


def _entry(**data):
    return SimpleNamespace(entry_id="entry-1", data=data, options={})


def test_amber_source_active_by_provider():
    active = registry_compat.amber_source_active
    assert active(_entry())  # legacy entries without a provider are Amber
    assert active(_entry(electricity_provider="amber"))
    assert active(_entry(electricity_provider="flow_power"))
    assert active(_entry(electricity_provider="flow_power", flow_power_price_source="amber"))
    assert not active(_entry(electricity_provider="flow_power", flow_power_price_source="aemo"))
    assert not active(_entry(electricity_provider="agl"))
    switched = SimpleNamespace(
        entry_id="entry-1",
        data={"electricity_provider": "amber"},
        options={"electricity_provider": "agl"},
    )
    assert not active(switched)


def test_switch_to_agl_removes_only_amber_rows_and_is_idempotent():
    rows = [
        _row(f"sensor.power_sync_{key}", f"entry-1_{key}") for key in AMBER_SENSOR_KEYS
    ] + [
        _row("sensor.power_sync_current_import_price", "entry-1_current_import_price"),
        _row("sensor.power_sync_aemo_price", "entry-1_aemo_price"),
        _row("switch.power_sync_amber_forecast_confidence", "entry-1_amber_forecast_confidence"),
        _row("sensor.other_amber_usage_today_cost", "entry-2_amber_usage_today_cost", entry_id="entry-2"),
        _row("sensor.x_amber_usage_today_cost", "entry-1_amber_usage_today_cost", platform="other"),
    ]
    registry = _FakeEntityRegistry(rows)
    remove = registry_compat.remove_inactive_entry_rows
    removed = remove(
        registry, platform="power_sync", entry_id="entry-1", entity_domain="sensor",
        keys=AMBER_SENSOR_KEYS,
    )
    assert set(removed) == {f"sensor.power_sync_{key}" for key in AMBER_SENSOR_KEYS}
    for kept in (
        "sensor.power_sync_current_import_price",
        "sensor.power_sync_aemo_price",
        "switch.power_sync_amber_forecast_confidence",
        "sensor.other_amber_usage_today_cost",
        "sensor.x_amber_usage_today_cost",
    ):
        assert kept in registry.entities

    assert remove(
        registry, platform="power_sync", entry_id="entry-1", entity_domain="switch",
        keys=("amber_forecast_confidence",),
    ) == ["switch.power_sync_amber_forecast_confidence"]
    assert remove(
        registry, platform="power_sync", entry_id="entry-1", entity_domain="sensor",
        keys=AMBER_SENSOR_KEYS,
    ) == []


def test_platform_setup_wires_amber_cleanup():
    sensor = (COMPONENT_ROOT / "sensor.py").read_text()
    for key in AMBER_SENSOR_KEYS:
        assert f"SENSOR_TYPE_{key.upper()}," in sensor.split("_AMBER_EXCLUSIVE_SENSOR_KEYS = frozenset(")[1].split(")")[0]
    assert "if not amber_source_active(entry):" in sensor
    assert "keys=_AMBER_EXCLUSIVE_SENSOR_KEYS" in sensor

    switch = (COMPONENT_ROOT / "switch.py").read_text()
    gate = switch.index('if electricity_provider != "amber":')
    assert switch.index("keys=(SWITCH_TYPE_AMBER_FORECAST_CONFIDENCE,)") > gate
    assert gate < switch.index("def _add_amber_forecast_confidence_switch")


def _smartshift_rows():
    return [
        _row(f"{domain}.power_sync_{key}", f"entry-1_{key}")
        for domain, keys in registry_compat.AMBER_SMARTSHIFT_ENTITY_KEYS.items()
        for key in keys
    ]


def test_switch_from_smartshift_to_tesla_removes_only_smartshift_rows():
    """ticket-244: leftover rows kept the Amber card on the dashboard."""
    shared = [
        _row("sensor.power_sync_battery_mode", "entry-1_battery_mode"),
        _row("switch.power_sync_force_charge", "entry-1_force_charge"),
        _row("switch.power_sync_force_discharge", "entry-1_force_discharge"),
        _row("sensor.power_sync_amber_usage_today_cost", "entry-1_amber_usage_today_cost"),
        _row("sensor.second_amber_override", "entry-2_amber_override", entry_id="entry-2"),
        _row("sensor.other_amber_override", "entry-1_amber_override", platform="other"),
    ]
    rows = _smartshift_rows()
    registry = _FakeEntityRegistry(rows + shared)
    remove = registry_compat.remove_inactive_amber_smartshift_rows

    removed = remove(registry, platform="power_sync", entry_id="entry-1")

    assert set(removed) == {row.entity_id for row in rows}
    assert "sensor.power_sync_amber_override" in removed
    assert set(registry.entities) == {row.entity_id for row in shared}
    assert remove(registry, platform="power_sync", entry_id="entry-1") == []


def test_smartshift_cleanup_covers_every_exclusive_entity():
    source = (COMPONENT_ROOT / "amber_smartshift" / "entities.py").read_text()
    created = set(re.findall(r'"(amber_[a-z_]+)", "Amber ', source))
    listed = {
        key for keys in registry_compat.AMBER_SMARTSHIFT_ENTITY_KEYS.values() for key in keys
    }
    assert created == listed


def test_entry_setup_cleans_smartshift_rows_only_when_inactive():
    source = (COMPONENT_ROOT / "__init__.py").read_text()
    gate = source.index("    if not is_amber_smartshift:\n        removed_smartshift = ")
    assert source.index("    _migrate_entity_ids(hass, entry)\n") < gate
    assert gate < source.index("async_forward_entry_setups(entry, PLATFORMS)")
