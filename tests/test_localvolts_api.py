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
    """Answers each v1 GET with the next (status, body); the last one repeats.

    v2 GETs always get ``v2`` (by default an empty list, so prices fall back
    to v1) and are recorded separately in ``v2_calls``.
    """

    def __init__(self, status, body, *more, v2=(200, [])):
        self.responses = [(status, body), *more]
        self.v2 = v2
        self.params = None
        self.calls = []
        self.v2_calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.params = params
        if "/v2/" in url:
            assert url == "https://api.localvolts.com/v2/customer/interval"
            self.v2_calls.append(dict(params or {}))
            return FakeResponse(*self.v2)
        assert url == "https://api.localvolts.com/v1/customer/interval"
        self.calls.append(dict(params or {}))
        status, body = self.responses[min(len(self.calls), len(self.responses)) - 1]
        return FakeResponse(status, body)


def row(end, nmi="4102000000", quality="Fcst"):
    return {"NMI": nmi, "intervalEnd": end, "quality": quality,
            "costsFlexUp": 20.0, "earningsFlexUp": 5.0}


def test_window_runs_from_now_to_just_under_24_hours(api):
    now = datetime(2026, 12, 11, 21, 7, 42, 500, tzinfo=timezone.utc)
    assert api.interval_window(now) == ("2026-12-11T21:07:42Z", "2026-12-12T21:02:42Z")


def test_get_intervals_requests_forecast_window_by_default(api):
    session = FakeSession(200, [row("2026-12-11T21:10:00Z", quality="Exp"),
                                row("2026-12-11T21:15:00Z")])
    client = api.LocalvoltsClient(session, "key", "partner")

    rows = asyncio.run(client.get_intervals("4102000000"))

    assert len(rows) == 2
    assert set(session.params) == {"NMI", "from", "to"}
    start = datetime.fromisoformat(session.params["from"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(session.params["to"].replace("Z", "+00:00"))
    assert 23 * 3600 < (end - start).total_seconds() < 24 * 3600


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


def test_single_meter_response_is_kept_whatever_its_nmi_label(api):
    """Regression (v2.12.2083/2084): rows labelled differently from the typed NMI were dropped."""
    labelled = [row("2026-12-11T21:10:00Z", nmi="41020000001"), row("2026-12-11T21:15:00Z", nmi="41020000001")]
    assert len(api.interval_rows(labelled, "4102000000")) == 2
    assert len(api.interval_rows([row("2026-12-11T21:10:00Z", nmi="NCCC1234")], " ncccxyz ")) == 1
    two_meters = labelled + [row("2026-12-11T21:10:00Z", nmi="6305000000")]
    assert len(api.interval_rows(two_meters, "4102000000")) == 2


def test_window_refused_or_empty_falls_back_to_unwindowed_request(api):
    """Regression (v2.12.2083/2084): a refused window left the integration with no prices."""
    current = [row("2026-12-11T21:10:00Z", quality="Exp")]
    for first in ((200, [{"error": "Invalid date range"}]), (200, [])):
        session = FakeSession(*first, (200, current))
        rows = asyncio.run(api.LocalvoltsClient(session, "k", "p").get_intervals("4102000000"))
        assert rows == current
        assert set(session.calls[0]) == {"NMI", "from", "to"} and session.calls[1] == {"NMI": "4102000000"}
        assert session.v2_calls == [session.calls[0]]
        validation = FakeSession(*first, (200, current))
        assert asyncio.run(
            api.LocalvoltsClient(validation, "k", "p").validate_credentials("4102000000")
        ) == {"success": True}
    explicit = FakeSession(200, [])
    asyncio.run(api.LocalvoltsClient(explicit, "k", "p").get_intervals("4102000000", "a", "b"))
    assert len(explicit.calls) == 1


def test_validation_reports_wrong_nmi_and_bad_key(api):
    empty = FakeSession(200, [])
    assert asyncio.run(api.LocalvoltsClient(empty, "k", "p").validate_credentials("4102000000")) == {
        "success": False, "error": "localvolts_no_data",
    }
    assert len(empty.calls) == 2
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
    # matchedCost is in cents: 0.02 c over 0.8 kWh x 25% matched = 0.1 c/kWh.
    assert figures["export"]["matched_rate_c_per_kwh"] == 0.1
    assert "matched_rate_c_per_kwh" not in figures["import"]
    assert api.p2p_by_circuit([{"error": "x"}], end) == {}


def test_p2p_request_is_optional_and_never_raises(api):
    end = datetime(2026, 12, 11, 21, 10, tzinfo=timezone.utc)
    failing = FakeSession(500, "boom", v2=(500, "boom"))
    assert asyncio.run(api.LocalvoltsClient(failing, "k", "p").p2p_for_interval("4102000000", end)) == {}
    ok = FakeSession(200, [], v2=(200, [{"NMI": "4102000000", "circuit": "Export",
                                         "intervalEnd": "2026-12-11T21:10:00Z", "proportionP2P": 1}]))
    figures = asyncio.run(api.LocalvoltsClient(ok, "k", "p").p2p_for_interval("4102000000", end))
    assert figures["export"]["share"] == 1
    assert ok.params["from"] == "2026-12-11T21:00:00Z" and ok.params["to"] == "2026-12-11T21:10:00Z"


def circuit(name, end, flex_up, direction, quality="Fcst", **extra):
    return {"NMI": "4102000000", "circuit": name, "intervalEnd": end,
            "flexUp": flex_up, "direction": direction, "quality": quality, **extra}


def test_v2_circuit_rows_become_site_prices(api):
    rows = [
        circuit("Import", "2026-12-11T21:10:00Z", 31.5, "Buy", "Exp", proportionP2P=0),
        circuit("Export", "2026-12-11T21:10:00Z", 7.25, "Sell", "Exp", proportionP2P=0.5),
        circuit("CLoad", "2026-12-11T21:10:00Z", 12.0, "Buy", "Exp"),
        circuit("Import", "2026-12-11T21:15:00Z", -2.0, "Buy"),
        circuit("Export", "2026-12-11T21:15:00Z", 4.0, "Buy", "Exp"),
    ]
    sites = api.site_rows_from_circuits(rows)
    assert sites == [
        {"intervalEnd": "2026-12-11T21:10:00Z", "NMI": "4102000000",
         "costsFlexUp": 31.5, "earningsFlexUp": 7.25, "quality": "Exp"},
        # A Buy-direction export figure is a cost, so the earning is negative;
        # the site row is as uncertain as its least certain circuit.
        {"intervalEnd": "2026-12-11T21:15:00Z", "NMI": "4102000000",
         "costsFlexUp": -2.0, "earningsFlexUp": -4.0, "quality": "Fcst"},
    ]


def test_v2_without_both_prices_for_every_interval_is_refused(api):
    import_only = [circuit("Import", "2026-12-11T21:10:00Z", 30.0, "Buy")]
    assert api.site_rows_from_circuits(import_only) == []
    gap = [circuit("Import", "2026-12-11T21:10:00Z", 30.0, "Buy"),
           circuit("Export", "2026-12-11T21:10:00Z", None, "Sell")]
    assert api.site_rows_from_circuits(gap) == []
    assert api.site_rows_from_circuits([{"error": "x"}]) == []


def test_prices_come_from_v2_and_reuse_its_rows_for_p2p(api):
    v2_rows = [
        circuit("Import", "2026-12-11T21:10:00Z", 30.0, "Buy", "Exp", proportionP2P=0.1),
        circuit("Export", "2026-12-11T21:10:00Z", 6.0, "Sell", "Exp", proportionP2P=0.4),
    ]
    session = FakeSession(500, "v1 must not be called", v2=(200, v2_rows))
    client = api.LocalvoltsClient(session, "k", "p")

    rows = asyncio.run(client.get_intervals("4102000000"))
    figures = asyncio.run(client.p2p_for_interval(
        "4102000000", datetime(2026, 12, 11, 21, 10, tzinfo=timezone.utc)))

    assert [(r["costsFlexUp"], r["earningsFlexUp"]) for r in rows] == [(30.0, 6.0)]
    assert session.calls == [] and len(session.v2_calls) == 1
    assert set(session.v2_calls[0]) == {"NMI", "from", "to"}
    assert figures["export"]["share"] == 0.4


def test_v2_failure_or_incomplete_answer_falls_back_to_v1(api):
    v1_rows = [row("2026-12-11T21:10:00Z", quality="Exp")]
    for v2 in ((500, "Internal Server Error"), (200, [{"error": "bad"}]),
               (200, [circuit("Import", "2026-12-11T21:10:00Z", 30.0, "Buy")])):
        session = FakeSession(200, v1_rows, v2=v2)
        assert asyncio.run(api.LocalvoltsClient(session, "k", "p").get_intervals("4102000000")) == v1_rows
        assert len(session.v2_calls) == 1 and session.calls == session.v2_calls


def test_v2_meters_are_folded_separately(api):
    rows = [
        circuit("Import", "2026-12-11T21:10:00Z", 30.0, "Buy"),
        circuit("Export", "2026-12-11T21:10:00Z", 5.0, "Sell"),
        {**circuit("Import", "2026-12-11T21:10:00Z", 40.0, "Buy"), "NMI": "6305000000"},
    ]
    # The second meter has no export price, so it is incomplete, not merged.
    assert api.site_rows_from_circuits(rows) == []
    rows.append({**circuit("Export", "2026-12-11T21:10:00Z", 9.0, "Sell"), "NMI": "6305000000"})
    sites = api.site_rows_from_circuits(rows)
    assert [(s["NMI"], s["costsFlexUp"], s["earningsFlexUp"]) for s in sites] == [
        ("4102000000", 30.0, 5.0), ("6305000000", 40.0, 9.0)]


def test_p2p_cache_is_dropped_when_prices_fall_back_to_v1(api):
    end = datetime(2026, 12, 11, 21, 10, tzinfo=timezone.utc)
    v2_rows = [
        circuit("Import", "2026-12-11T21:10:00Z", 30.0, "Buy", "Exp", proportionP2P=0.1),
        circuit("Export", "2026-12-11T21:10:00Z", 6.0, "Sell", "Exp", proportionP2P=0.4),
    ]
    session = FakeSession(200, [row("2026-12-11T21:10:00Z", quality="Exp")], v2=(200, v2_rows))
    client = api.LocalvoltsClient(session, "k", "p")
    asyncio.run(client.get_intervals("4102000000"))
    session.v2 = (500, "down")
    asyncio.run(client.get_intervals("4102000000"))
    assert asyncio.run(client.p2p_for_interval("4102000000", end)) == {}
    assert len(session.v2_calls) == 3  # two price calls, then a fresh P2P call
