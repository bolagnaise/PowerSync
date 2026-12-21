"""Support logs show which plan each Tesla site_info tariff field holds (ticket 236).

A restore readback can confirm ``tariff_content_v2`` while the Tesla app still
shows the force plan. The periodic site_info log must name both fields so the
next capture shows whether they disagree.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
COORDINATOR = ROOT / "custom_components/power_sync/coordinator.py"


def _load_summarizer():
    source = COORDINATOR.read_text()
    tree = ast.parse(source)
    node = next(n for n in tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "summarize_tesla_tariff_fields")
    module = ast.Module(body=[node], type_ignores=[])
    namespace: dict[str, Any] = {"Any": Any}
    exec(compile(ast.fix_missing_locations(module), str(COORDINATOR), "exec"), namespace)
    return namespace["summarize_tesla_tariff_fields"]


def test_divergent_restore_and_force_fields_are_both_named():
    summarize = _load_summarizer()
    site_info = {
        "tariff_content_v2": {
            "name": "AGL Battery Rewards",
            "code": None,
            "energy_charges": {"Summer": {"rates": {"OFF_PEAK": 0.23, "PEAK": 0.54,
                                                     "PEAK_AGL_REWARD": 0.54}}},
        },
        "tariff_content": {
            "name": "Force Discharge (30min)",
            "code": "DISCHARGE_30",
            "energy_charges": {"Summer": {"rates": {f"P{i}": 0.3 for i in range(48)}}},
        },
    }
    text = summarize(site_info)
    assert "tariff_content_v2=(name='AGL Battery Rewards'" in text
    assert "summer_periods=3" in text
    assert "tariff_content=(name='Force Discharge (30min)', code='DISCHARGE_30', summer_periods=48)" in text


def test_missing_or_malformed_fields_never_raise():
    summarize = _load_summarizer()
    assert summarize(None) == "site_info unavailable"
    assert summarize({}) == "tariff_content_v2=absent, tariff_content=absent"
    text = summarize({"tariff_content": {"name": "x", "energy_charges": ["bad"]}})
    assert "tariff_content=(name='x', code=None, summer_periods=0)" in text


def test_site_info_refresh_logs_both_tariff_fields():
    source = COORDINATOR.read_text()
    assert ('_LOGGER.debug("Site info tariff fields: %s", '
            'summarize_tesla_tariff_fields(site_info))') in source
