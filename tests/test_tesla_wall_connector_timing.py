"""Tesla Wall Connector power must be dated and scaled as Tesla reports it."""

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).parents[1] / "custom_components/power_sync"


def _load(path: Path, *names: str) -> dict:
    tree = ast.parse(path.read_text())
    namespace: dict = {"Any": Any, "datetime": datetime}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            exec(compile(ast.Module([node], []), str(path), "exec"), namespace)
    missing = [name for name in names if name not in namespace]
    assert not missing, missing
    return namespace


RECEIVED = datetime(2026, 11, 29, 4, 51, 7, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def measured_at():
    return _load(_ROOT / "coordinator.py", "_tesla_live_status_measured_at")[
        "_tesla_live_status_measured_at"
    ]


def test_live_status_timestamp_dates_the_sample(measured_at):
    # Observed live: sample measured 14:50:21 AEST arrived 46 s later.
    status = {"timestamp": "2026-11-29T14:50:21+10:00"}
    assert measured_at(status, RECEIVED) == RECEIVED - timedelta(seconds=46)


@pytest.mark.parametrize(
    "status",
    [
        {},
        {"timestamp": None},
        {"timestamp": ""},
        {"timestamp": "not a time"},
        {"timestamp": "2026-11-29T14:50:21"},  # naive: unknown zone
        "not a dict",
    ],
)
def test_missing_or_unusable_timestamp_falls_back_to_receipt(measured_at, status):
    assert measured_at(status, RECEIVED) == RECEIVED


def test_future_timestamp_is_clamped_to_receipt(measured_at):
    status = {"timestamp": "2026-11-29T05:00:00Z"}
    assert measured_at(status, RECEIVED) == RECEIVED


@pytest.mark.parametrize(
    ("raw", "expected_kw"),
    [(2.011, 0.002011), (5219.276, 5.219276), (-0.027, -0.000027), (None, 0.0)],
)
def test_wall_connector_power_is_watts(raw, expected_kw):
    helpers = _load(_ROOT / "__init__.py", "_kw_from_ev_power", "_kw_from_wall_connector_power")
    assert helpers["_kw_from_wall_connector_power"](raw) == pytest.approx(expected_kw)
