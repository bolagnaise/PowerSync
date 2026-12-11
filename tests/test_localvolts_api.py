"""Localvolts API client: request window, error bodies and NMI filtering."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import types

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "custom_components/power_sync/localvolts_api.py"


@pytest.fixture(scope="module")
def api():
    text = SOURCE.read_text().replace(
        "from .const import LOCALVOLTS_API_BASE_URL",
        'LOCALVOLTS_API_BASE_URL = "https://api.localvolts.com/v1"',
    )
    module = types.ModuleType("localvolts_api_test")
    exec(compile(text, str(SOURCE), "exec"), module.__dict__)
    return module


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def json(self):
        return self._body

    async def text(self):
        return self._body if isinstance(self._body, str) else repr(self._body)


class FakeSession:
    def __init__(self, status, body):
        self.response = FakeResponse(status, body)
        self.params = None

    def get(self, url, headers=None, params=None, timeout=None):
        self.params = params
        return self.response


def row(end, nmi="4102000000", quality="Fcst"):
    return {"NMI": nmi, "intervalEnd": end, "quality": quality,
            "costsFlexUp": 20.0, "earningsFlexUp": 5.0}


def test_window_covers_current_interval_through_next_24_hours(api):
    now = datetime(2026, 12, 11, 21, 7, 42, tzinfo=timezone.utc)
    assert api.interval_window(now) == ("2026-12-11T21:00:00Z", "2026-12-12T21:07:42Z")


def test_get_intervals_requests_forecast_window_by_default(api):
    session = FakeSession(200, [row("2026-12-11T21:10:00Z", quality="Exp"),
                                row("2026-12-11T21:15:00Z")])
    client = api.LocalvoltsClient(session, "key", "partner")

    rows = asyncio.run(client.get_intervals("4102000000"))

    assert len(rows) == 2
    assert set(session.params) == {"NMI", "from", "to"}
    start = datetime.fromisoformat(session.params["from"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(session.params["to"].replace("Z", "+00:00"))
    assert (end - start).total_seconds() >= 24 * 3600


def test_error_body_with_http_200_is_not_price_data(api):
    session = FakeSession(200, [{"error": "Invalid date range"}])
    client = api.LocalvoltsClient(session, "key", "partner")

    assert asyncio.run(client.get_intervals("4102000000")) == []
    assert asyncio.run(client.validate_credentials("4102000000")) == {
        "success": False, "error": "localvolts_no_data",
    }


def test_rows_for_other_meters_are_dropped(api):
    body = [row("2026-12-11T21:10:00Z", nmi="OTHER"), row("2026-12-11T21:10:00Z"),
            {"intervalEnd": "2026-12-11T21:15:00Z", "quality": "Fcst"}, "junk"]
    rows = api.interval_rows(body, "4102000000")
    assert [r.get("NMI") for r in rows] == ["4102000000", None]
    assert len(api.interval_rows({"intervals": body}, "*")) == 3


def test_validation_reports_wrong_nmi_and_bad_key(api):
    other = FakeSession(200, [row("2026-12-11T21:10:00Z", nmi="OTHER")])
    assert asyncio.run(api.LocalvoltsClient(other, "k", "p").validate_credentials("4102000000")) == {
        "success": False, "error": "localvolts_no_data",
    }
    bad_key = FakeSession(500, "Invalid API Key (partner: 1234)")
    assert asyncio.run(api.LocalvoltsClient(bad_key, "k", "p").validate_credentials("4102000000")) == {
        "success": False, "error": "invalid_auth",
    }
    outage = FakeSession(500, "Internal Server Error")
    assert asyncio.run(api.LocalvoltsClient(outage, "k", "p").validate_credentials("4102000000")) == {
        "success": False, "error": "cannot_connect",
    }
    ok = FakeSession(200, [row("2026-12-11T21:10:00Z", quality="Exp")])
    assert asyncio.run(api.LocalvoltsClient(ok, "k", "p").validate_credentials("4102000000")) == {
        "success": True,
    }


def test_p2p_figures_per_circuit_for_the_interval(api):
    end = datetime(2026, 12, 11, 21, 10, tzinfo=timezone.utc)
    rows = [
        {"circuit": "Export", "intervalEnd": "2026-12-11T21:10:00Z", "quality": "Exp",
         "proportionP2P": 0.25, "matchedCost": 0.02, "volume": 0.8},
        {"circuit": "Import", "intervalEnd": "2026-12-11T21:10:00Z", "quality": "Exp",
         "proportionP2P": 0, "matchedCost": 0, "volume": 0.1},
        {"circuit": "Export", "intervalEnd": "2026-12-11T21:15:00Z", "proportionP2P": 0.9},
        {"circuit": "Solar", "intervalEnd": "2026-12-11T21:10:00Z"},
    ]
    figures = api.p2p_by_circuit(rows, end)
    assert set(figures) == {"export", "import"}
    assert figures["export"]["share"] == 0.25
    assert figures["export"]["matched_rate_c_per_kwh"] == 10.0
    assert "matched_rate_c_per_kwh" not in figures["import"]
    assert api.p2p_by_circuit([{"error": "x"}], end) == {}


def test_p2p_request_is_optional_and_never_raises(api):
    end = datetime(2026, 12, 11, 21, 10, tzinfo=timezone.utc)
    failing = FakeSession(500, "boom")
    assert asyncio.run(api.LocalvoltsClient(failing, "k", "p").p2p_for_interval("4102000000", end)) == {}
    ok = FakeSession(200, [{"NMI": "4102000000", "circuit": "Export",
                            "intervalEnd": "2026-12-11T21:10:00Z", "proportionP2P": 1}])
    figures = asyncio.run(api.LocalvoltsClient(ok, "k", "p").p2p_for_interval("4102000000", end))
    assert figures["export"]["share"] == 1
    assert ok.params["from"] == "2026-12-11T21:00:00Z" and ok.params["to"] == "2026-12-11T21:10:00Z"
