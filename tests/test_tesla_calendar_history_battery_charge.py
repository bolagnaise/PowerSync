"""Tesla calendar history must report battery charging (ticket #480).

Tesla's calendar_history energy rows split battery charging by source
(``battery_energy_imported_from_grid/solar/generator``) and carry no aggregate
``battery_energy_imported``. Reading only the aggregate made the dashboard's
Battery detail show ``Charged 0.0 kWh`` for every Day/Week/Month/Year view.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any


INIT_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "power_sync"
    / "__init__.py"
)
WANTED = {"_tesla_calendar_battery_charge_wh", "_tesla_calendar_time_series_entry"}


def _namespace() -> dict[str, Any]:
    tree = ast.parse(INIT_PATH.read_text())
    body = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in WANTED
    ]
    assert {node.name for node in body} == WANTED
    namespace: dict[str, Any] = {"Any": Any}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(INIT_PATH), "exec"), namespace)
    return namespace


# A Powerwall 3 day row as Tesla returns it (Wh): charged from grid overnight
# and from solar in the day, with no aggregate battery_energy_imported.
TESLA_DAY_ROW = {
    "timestamp": "2026-12-13T00:00:00+10:00",
    "solar_energy_exported": 41000,
    "grid_energy_imported": 18000,
    "grid_energy_exported_from_solar": 6000,
    "grid_energy_exported_from_battery": 0,
    "battery_energy_exported": 39400,
    "battery_energy_imported_from_grid": 14000,
    "battery_energy_imported_from_solar": 18500,
    "battery_energy_imported_from_generator": 0,
    "consumer_energy_imported_from_grid": 4000,
    "consumer_energy_imported_from_solar": 16500,
    "consumer_energy_imported_from_battery": 39400,
}


def test_tesla_row_without_aggregate_reports_charge_from_sources():
    entry = _namespace()["_tesla_calendar_time_series_entry"](TESLA_DAY_ROW)

    assert entry["battery_charge"] == 32500
    assert entry["battery_discharge"] == 39400
    assert entry["battery_energy_imported_from_grid"] == 14000
    assert entry["battery_energy_imported_from_solar"] == 18500


def test_generator_charge_counts_and_missing_sources_are_zero():
    charge = _namespace()["_tesla_calendar_battery_charge_wh"]

    assert charge({"battery_energy_imported_from_generator": 700}) == 700
    assert charge({"battery_energy_imported_from_grid": None}) == 0
    assert charge({}) == 0


def test_aggregate_battery_energy_imported_is_kept_when_present():
    charge = _namespace()["_tesla_calendar_battery_charge_wh"]

    assert charge({
        "battery_energy_imported": 3400,
        "battery_energy_imported_from_grid": 1000,
    }) == 3400


def test_both_tesla_calendar_paths_use_the_shared_row_shape():
    source = INIT_PATH.read_text()

    assert source.count("_tesla_calendar_time_series_entry(entry_data)") == 2
    assert '"battery_charge": entry_data.get("battery_energy_imported", 0)' not in source
