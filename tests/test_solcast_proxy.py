"""Regression tests for Solcast caching-proxy support (Solcast Solar v4.7.0+)."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib.util
import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import load_real_power_sync_const, load_source_nodes


ROOT = Path(__file__).resolve().parent.parent
COMPONENT = ROOT / "custom_components" / "power_sync"
COORDINATOR_PATH = COMPONENT / "coordinator.py"
INIT_PATH = COMPONENT / "__init__.py"
NOW_UTC = datetime(2026, 10, 9, 14, 5, tzinfo=timezone.utc)
LOCAL = timezone(timedelta(hours=10))


def _proxy_module():
    spec = importlib.util.spec_from_file_location(
        "_solcast_proxy_under_test", COMPONENT / "solcast_proxy.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # dataclasses resolve string annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sp = _proxy_module()


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        (None, ""),
        ("   ", ""),
        ("https://api.solcast.com.au", ""),
        ("https://api.solcast.com.au/", ""),
        ("api.solcast.com.au:443", ""),
        ("solcast-proxy.example.workers.dev", "https://solcast-proxy.example.workers.dev"),
        ("HTTPS://Proxy.Example.com/", "https://proxy.example.com"),
        ("https://proxy.example.com/solcast/", "https://proxy.example.com/solcast"),
        ("192.168.1.20:9443", "https://192.168.1.20:9443"),
        ("http://tower.local:8080", "http://tower.local:8080"),
        ("https://api.solcast.com.au/v2", "https://api.solcast.com.au/v2"),
    ],
)
def test_normalize_solcast_api_url(raw, expected):
    assert sp.normalize_solcast_api_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://proxy.example.com",
        "https://",
        "https://user:pass@proxy.example.com",
        "https://proxy.example.com/?api_key=abc",
        "https://proxy.example.com/#frag",
        "https://proxy.example.com:99999",
        "https://proxy example.com",
    ],
)
def test_normalize_solcast_api_url_rejects_unusable_values(raw):
    with pytest.raises(sp.SolcastUrlError):
        sp.normalize_solcast_api_url(raw)


def test_schedule_headers_merge_and_mode_specific_fields():
    discovery = sp.parse_schedule_headers({
        "x-solcast-proxy": "true",
        "x-proxy-name": "solcast-proxy",
        "x-proxy-version": "1.4.0",
        "x-proxy-forecast-mode": "daylight",
        "x-proxy-forecast-times-utc": "20:00, 14:30,bad,25:00,23:15",
        "x-proxy-forecast-cron": "0 * * * *",
        "x-proxy-poll-delay-seconds": "20",
        "x-proxy-estimated-actuals-enabled": "false",
    })
    assert discovery.forecast_mode == "daylight"
    assert discovery.forecast_times_utc == [(14, 30), (20, 0), (23, 15)]
    assert discovery.forecast_crons == []  # daylight mode ignores crons
    assert discovery.poll_delay_seconds == 20
    assert discovery.estimated_actuals_enabled is False

    # A schedule refresh omits the mode; earlier discovery values survive.
    refreshed = sp.parse_schedule_headers(
        {"X-Proxy-Forecast-Times-UTC": "21:00", "X-Proxy-Poll-Delay-Seconds": "17"},
        discovery,
    )
    assert refreshed.forecast_mode == "daylight"
    assert refreshed.version == "1.4.0"
    assert refreshed.forecast_times_utc == [(21, 0)]
    assert refreshed.poll_delay_seconds == 17


def test_cron_mode_schedule_drives_next_read():
    schedule = sp.parse_schedule_headers({
        "x-proxy-forecast-mode": "cron",
        "x-proxy-forecast-cron": "30 11,0,1,2,3,4 * * *;15 14 * * *",
        "x-proxy-forecast-times-utc": "09:00",
        "x-proxy-poll-delay-seconds": "30",
    })
    assert schedule.forecast_times_utc == []
    # 14:05 UTC -> next collection is the 14:15 cron, read 30 s later.
    assert sp.next_scheduled_read(schedule, NOW_UTC) == datetime(
        2026, 10, 9, 14, 15, 30, tzinfo=timezone.utc
    )
    # After the last slot of the day the next read is tomorrow 00:30.
    late = datetime(2026, 10, 9, 14, 20, tzinfo=timezone.utc)
    assert sp.next_scheduled_read(schedule, late) == datetime(
        2026, 10, 10, 0, 30, 30, tzinfo=timezone.utc
    )


def test_cron_step_range_and_weekday_rules():
    day = datetime(2026, 10, 9, tzinfo=timezone.utc)  # a Friday (cron weekday 5)
    slots = sp._cron_slots_for_day("*/20 6-7 * * 1-5", day)
    assert [slot.strftime("%H:%M") for slot in slots] == [
        "06:00", "06:20", "06:40", "07:00", "07:20", "07:40",
    ]
    assert sp._cron_slots_for_day("0 6 * * 0,6", day) == []
    # Day-of-month OR weekday when both are restricted.
    assert sp._cron_slots_for_day("0 6 9 * 1", day)
    with pytest.raises(ValueError):
        sp._cron_slots_for_day("61 * * * *", day)


def _state(**kwargs):
    return sp.ProxyResourceState(**kwargs)


def test_next_poll_interval_follows_schedule_retry_and_progress():
    schedule = sp.ProxySchedule(
        forecast_mode="all_day",
        forecast_times_utc=[(14, 30), (20, 0)],
        poll_delay_seconds=20,
    )
    healthy = _state(http_status=200, last_fetch_status="clean_success")
    assert sp.next_poll_interval(schedule, [healthy], NOW_UTC) == timedelta(minutes=25, seconds=20)

    retrying = _state(
        http_status=200,
        last_fetch_status="retrying",
        next_attempt_at=NOW_UTC + timedelta(minutes=2),
    )
    assert sp.next_poll_interval(schedule, [healthy, retrying], NOW_UTC) == timedelta(
        minutes=2, seconds=20
    )

    in_flight = _state(http_status=200, fetch_in_progress=True)
    assert sp.next_poll_interval(schedule, [in_flight], NOW_UTC) == timedelta(seconds=45)

    # A halted resource stops retry following but still reads after the
    # next scheduled collection, so it recovers when the proxy is fixed.
    halted = _state(
        http_status=200,
        halted=True,
        last_fetch_status="permanent_error",
        next_attempt_at=NOW_UTC + timedelta(minutes=1),
    )
    assert sp.next_poll_interval(schedule, [halted], NOW_UTC) == timedelta(minutes=25, seconds=20)

    # Unknown schedule -> 15 min; overdue retry advice clamps to 30 s.
    assert sp.next_poll_interval(None, [healthy], NOW_UTC) == timedelta(minutes=15)
    overdue = _state(last_fetch_status="retrying", next_attempt_at=NOW_UTC - timedelta(hours=1))
    assert sp.next_poll_interval(None, [overdue], NOW_UTC) == timedelta(seconds=30)

    # Far-off schedule still checks in hourly.
    sparse = sp.ProxySchedule(forecast_times_utc=[(22, 0)], poll_delay_seconds=0)
    assert sp.next_poll_interval(sparse, [healthy], NOW_UTC) == timedelta(hours=1)


def test_resource_headers_and_descriptions():
    state = sp.parse_resource_headers(
        {
            "x-proxy-upstream-status": "429",
            "x-proxy-last-fetch-status": "budget_exhausted",
            "x-proxy-last-success-at": "2026-10-09T11:00:00Z",
            "x-proxy-next-attempt-at": "",
            "x-proxy-give-up": "false",
            "x-proxy-halted": "false",
            "x-proxy-cache-hours": "40.5",
        },
        429,
    )
    assert state.budget_exhausted is True
    assert state.next_attempt_at is None
    assert state.last_success_at == datetime(2026, 10, 9, 11, tzinfo=timezone.utc)
    assert state.cache_hours == 40.5
    assert "quota" in sp.describe_state(state)
    assert sp.describe_state(_state(http_status=200, last_fetch_status="clean_success")) is None
    worst = sp.worst_state([
        _state(http_status=200, last_fetch_status="clean_success"),
        _state(http_status=503, last_fetch_status="not_fetched"),
    ])
    assert worst.last_fetch_status == "not_fetched"


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------


class _UpdateFailed(Exception):
    pass


class _ClientError(Exception):
    pass


class _Logger:
    def __init__(self):
        self.messages: list[str] = []

    def _log(self, message, *args, **_kwargs):
        try:
            self.messages.append(str(message) % args if args else str(message))
        except TypeError:
            self.messages.append(str(message))

    debug = info = warning = error = _log


class _FrozenDtUtil:
    @staticmethod
    def now() -> datetime:
        return NOW_UTC.astimezone(LOCAL)

    @staticmethod
    def utcnow() -> datetime:
        return NOW_UTC

    @staticmethod
    def as_local(value: datetime) -> datetime:
        return value.astimezone(LOCAL)


class _Response:
    def __init__(self, status: int, payload: Any = None, headers: dict[str, str] | None = None):
        self.status = status
        self._payload = payload
        self.headers = headers or {}

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class _Session:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict[str, str], dict[str, str]]] = []

    def get(self, url, headers=None, params=None):
        self.calls.append((url, dict(headers or {}), dict(params or {})))
        response = self.handler(url, dict(params or {}))
        if isinstance(response, Exception):
            raise response
        return response


def _coordinator_class(logger: _Logger):
    source = COORDINATOR_PATH.read_text()
    class_node = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef) and node.name == "SolcastForecastCoordinator"
    )
    class_source = ast.get_source_segment(source, class_node)
    namespace = {
        "Any": Any,
        "DataUpdateCoordinator": object,
        "DEFAULT_SOLCAST_ESTIMATE_TYPE": "estimate",
        "DOMAIN": "power_sync",
        "Store": object,
        "UpdateFailed": _UpdateFailed,
        "_LOGGER": logger,
        "_SOLCAST_ESTIMATE_FIELDS": {
            "estimate": ("pv_estimate", "pv_estimate50"),
            "estimate10": ("pv_estimate10", "pv_estimate", "pv_estimate50"),
            "estimate90": ("pv_estimate90", "pv_estimate", "pv_estimate50"),
        },
        "aiohttp": SimpleNamespace(ClientError=_ClientError),
        "asyncio": asyncio,
        "datetime": datetime,
        "hashlib": hashlib,
        "dt_util": _FrozenDtUtil,
        "timedelta": timedelta,
        "timezone": timezone,
        "solcast_proxy": sp,
    }
    exec("from __future__ import annotations\n" + class_source, namespace)
    return namespace["SolcastForecastCoordinator"]


PROXY_HEADERS = {
    "x-solcast-proxy": "true",
    "x-proxy-name": "solcast-proxy",
    "x-proxy-version": "1.4.0",
    "x-proxy-forecast-mode": "all_day",
    "x-proxy-forecast-times-utc": "08:00,14:30,20:00",
    "x-proxy-poll-delay-seconds": "20",
}


def _forecast_rows(value: float) -> list[dict[str, Any]]:
    # 00:30 and 01:00 local (+10) on 10 Oct, i.e. today at NOW.
    return [
        {"period_end": "2026-10-09T14:30:00.0000000Z", "pv_estimate": value},
        {"period_end": "2026-10-09T15:00:00.0000000Z", "pv_estimate": value},
    ]


def _resource_headers(status: str = "clean_success", **extra: str) -> dict[str, str]:
    return {
        **PROXY_HEADERS,
        "x-proxy-upstream-status": "200",
        "x-proxy-last-fetch-status": status,
        "x-proxy-last-success-at": "2026-10-09T08:00:41Z",
        "x-proxy-next-attempt-at": "",
        **extra,
    }


def _make_coordinator(handler, *, resource_ids=("site-a",), custom=True, cached=None):
    logger = _Logger()
    cls = _coordinator_class(logger)
    coordinator = object.__new__(cls)
    coordinator._api_key = "secret-key-123456"
    coordinator._resource_ids = list(resource_ids)
    coordinator._estimate_type = "estimate"
    coordinator._api_calls_date = NOW_UTC.strftime("%Y-%m-%d")
    coordinator._api_calls_today = 0
    coordinator._rate_limited = False
    coordinator._daily_forecast_date = None
    coordinator._daily_forecast_kwh = None
    coordinator._daily_forecast_peak_kw = None
    coordinator.data = cached
    coordinator._custom_url = custom
    coordinator._base_url = "https://proxy.example" if custom else cls.SOLCAST_API_URL
    coordinator._proxy_states = {}
    coordinator._update_interval = timedelta(hours=3)
    coordinator.update_interval = timedelta(hours=3)
    coordinator._session = _Session(handler)
    scheduled: list[asyncio.Task[Any]] = []
    saved: list[dict[str, Any]] = []
    tracked: list[int] = []

    async def none_async(*_args, **_kwargs):
        return None

    async def save(data):
        saved.append(data)

    def track():
        tracked.append(1)
        coordinator._api_calls_today += 1

    coordinator.hass = SimpleNamespace(async_create_task=lambda coro: scheduled.append(asyncio.ensure_future(coro)))
    coordinator._try_read_from_solcast_integration = none_async
    coordinator._restore_forecast_cache = none_async
    coordinator._restore_from_ha_state = none_async
    coordinator._save_forecast_cache = save
    coordinator._track_api_call = track
    coordinator._test = SimpleNamespace(saved=saved, tracked=tracked, scheduled=scheduled, logger=logger)
    return coordinator


def _run(coordinator):
    async def run():
        result = await coordinator._async_update_data()
        if coordinator._test.scheduled:
            await asyncio.gather(*coordinator._test.scheduled)
            coordinator._test.scheduled.clear()
        return result

    return asyncio.run(run())


def _routes(discovery=None, resources=None):
    resources = resources or {}

    def handler(url, _params):
        if url.endswith("/rooftop_sites"):
            return discovery() if callable(discovery) else discovery
        site = url.rsplit("/rooftop_sites/", 1)[1].split("/", 1)[0]
        response = resources[site]
        return response() if callable(response) else response

    return handler


def _discovery_response(sites=("site-a",), headers=PROXY_HEADERS):
    return _Response(200, {"sites": [{"resource_id": rid, "name": rid} for rid in sites]}, dict(headers))


def test_direct_mode_keeps_bearer_header_and_no_query_key():
    coordinator = _make_coordinator(lambda *_: None, custom=False)
    headers, params = coordinator._request_auth()
    assert headers["Authorization"] == "Bearer secret-key-123456"
    assert params == {}


def test_proxy_discovery_then_read_follows_schedule_without_local_budget():
    coordinator = _make_coordinator(_routes(
        discovery=_discovery_response(),
        resources={"site-a": lambda: _Response(200, {"forecasts": _forecast_rows(2.0)}, _resource_headers())},
    ))

    result = _run(coordinator)

    calls = coordinator._session.calls
    assert [url for url, _h, _p in calls] == [
        "https://proxy.example/rooftop_sites",
        "https://proxy.example/rooftop_sites/site-a/forecasts",
    ]
    for _url, headers, params in calls:
        assert "Authorization" not in headers
        assert params["api_key"] == "secret-key-123456"
        assert params["format"] == "json"
    assert calls[1][2]["hours"] == 48
    assert coordinator._proxy_mode is True
    assert result["available"] is True
    assert result["source"] == "proxy"
    assert result["forecast_issued_at"] == "2026-10-09T08:00:41+00:00"
    assert result["today_remaining_kwh"] == 2.0
    assert coordinator._test.tracked == []  # proxy reads never spend local quota
    assert coordinator.update_interval == timedelta(minutes=25, seconds=20)
    assert coordinator._endpoint_error is None
    assert len(coordinator._test.saved) == 1
    assert not any("secret-key" in message for message in coordinator._test.logger.messages)

    status = coordinator.endpoint_status
    assert status["endpoint"] == "proxy"
    assert status["endpoint_host"] == "proxy.example"
    assert status["forecast_mode"] == "all_day"
    assert status["forecast_times_utc"] == ["08:00", "14:30", "20:00"]
    assert status["api_calls_today"] is None
    assert status["last_fetch_status"] == "clean_success"

    # The next refresh reads the cache only; discovery is not repeated.
    _run(coordinator)
    assert [url for url, _h, _p in coordinator._session.calls[2:]] == [
        "https://proxy.example/rooftop_sites/site-a/forecasts",
    ]


def test_proxy_elapsed_periods_are_not_remaining_production():
    rows = [
        # Yesterday 18:00 local and earlier today: already elapsed at 00:05.
        {"period_end": "2026-10-09T08:00:00Z", "pv_estimate": 8.0},
        {"period_end": "2026-10-09T14:00:00Z", "pv_estimate": 7.0},
        *_forecast_rows(2.0),
    ]
    coordinator = _make_coordinator(_routes(
        discovery=_discovery_response(),
        resources={"site-a": _Response(200, {"forecasts": rows}, _resource_headers())},
    ))

    result = _run(coordinator)

    assert result["today_remaining_kwh"] == 2.0
    assert result["current_estimate_kw"] == 2.0
    assert result["today_peak_kw"] == 2.0

def test_proxy_combines_split_arrays():
    coordinator = _make_coordinator(
        _routes(
            discovery=_discovery_response(("site-a", "site-b")),
            resources={
                "site-a": _Response(200, {"forecasts": _forecast_rows(2.0)}, _resource_headers()),
                "site-b": _Response(200, {"forecasts": _forecast_rows(1.5)}, _resource_headers()),
            },
        ),
        resource_ids=("site-a", "site-b"),
    )

    result = _run(coordinator)

    assert result["forecasts"][0]["pv_estimate"] == 3.5
    assert result["resource_ids"] == ["site-a", "site-b"]


def test_proxy_without_first_collection_keeps_cached_forecast():
    cached = {"available": True, "resource_ids": ["site-a"], "today_forecast_kwh": 9.0, "source": "proxy"}
    coordinator = _make_coordinator(
        _routes(
            discovery=_discovery_response(),
            resources={"site-a": _Response(
                503,
                {"error": "No scheduled collection has succeeded yet"},
                _resource_headers("not_fetched", **{"x-proxy-last-success-at": ""}),
            )},
        ),
        cached=cached,
    )

    result = _run(coordinator)

    assert result is cached
    assert "not collected" in coordinator._endpoint_error
    assert coordinator.update_interval == timedelta(minutes=25, seconds=20)


def test_proxy_budget_exhaustion_marks_quota_and_keeps_cache():
    cached = {"available": True, "resource_ids": ["site-a"], "today_forecast_kwh": 9.0}
    coordinator = _make_coordinator(
        _routes(
            discovery=_discovery_response(),
            resources={"site-a": _Response(
                429, None, _resource_headers("budget_exhausted", **{"x-proxy-upstream-status": "429"})
            )},
        ),
        cached=cached,
    )

    result = _run(coordinator)

    assert result is cached
    assert coordinator._rate_limited is True
    assert coordinator._api_calls_date == NOW_UTC.strftime("%Y-%m-%d")
    assert "quota" in coordinator._endpoint_error


def test_proxy_retry_advice_sets_next_read():
    coordinator = _make_coordinator(_routes(
        discovery=_discovery_response(),
        resources={"site-a": _Response(
            200,
            {"forecasts": _forecast_rows(2.0)},
            _resource_headers("retrying", **{"x-proxy-next-attempt-at": "2026-10-09T14:07:00Z"}),
        )},
    ))

    result = _run(coordinator)

    assert result["available"] is True
    assert coordinator.update_interval == timedelta(minutes=2, seconds=20)
    assert "retrying" in coordinator._endpoint_error


def test_proxy_rejected_key_raises():
    coordinator = _make_coordinator(_routes(
        discovery=_discovery_response(),
        resources={"site-a": _Response(403, {"error": "API key has been replaced"}, _resource_headers())},
    ))

    with pytest.raises(_UpdateFailed, match="rejected the API key"):
        _run(coordinator)


def test_unknown_site_on_proxy_triggers_rediscovery():
    coordinator = _make_coordinator(_routes(
        discovery=_discovery_response(("other-site",)),
        resources={"site-a": _Response(404, {"error": "Unknown rooftop site for this account"}, dict(PROXY_HEADERS))},
    ))

    result = _run(coordinator)

    assert result == {"available": False}
    assert coordinator._proxy_checked is False
    assert "proxy does not list" in coordinator._endpoint_error


def test_custom_endpoint_without_proxy_header_keeps_direct_budget():
    coordinator = _make_coordinator(_routes(
        discovery=_discovery_response(headers={}),
        resources={"site-a": _Response(200, {"forecasts": _forecast_rows(2.0)}, {})},
    ))

    result = _run(coordinator)

    assert coordinator._proxy_mode is False
    assert coordinator._test.tracked == [1]  # counted against the daily budget
    assert result["source"] == "api"
    forecast_call = coordinator._session.calls[-1]
    assert forecast_call[2]["api_key"] == "secret-key-123456"
    assert "Authorization" not in forecast_call[1]
    assert coordinator.update_interval == timedelta(hours=3)


def test_unreachable_proxy_keeps_coordinator_alive():
    coordinator = _make_coordinator(_routes(discovery=_ClientError("Cannot connect to host proxy.example:443")))

    result = _run(coordinator)

    assert result == {"available": False}
    assert coordinator._proxy_checked is False
    assert coordinator.update_interval == timedelta(minutes=5)
    assert "Cannot reach Solcast endpoint proxy.example" in coordinator._endpoint_error


def test_discovery_rejected_key_raises():
    coordinator = _make_coordinator(_routes(discovery=_Response(401, None, dict(PROXY_HEADERS))))

    with pytest.raises(_UpdateFailed, match="rejected the API key"):
        _run(coordinator)


class _MemoryStore:
    """Stand-in for HA storage that survives a simulated restart."""

    def __init__(self) -> None:
        self.data: dict[str, Any] | None = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


def _started_coordinator(store, *, value=2.0, resource_ids=("site-a",)):
    """Build a freshly started direct-API coordinator on shared storage."""
    coordinator = _make_coordinator(
        lambda *_args: _Response(
            200, {"forecasts": _forecast_rows(value)}, {}
        ),
        resource_ids=resource_ids,
        custom=False,
    )
    del coordinator._save_forecast_cache
    del coordinator._restore_forecast_cache
    coordinator._forecast_store = store
    coordinator._budget_interval = timedelta(hours=3)
    return coordinator


def _saved_forecast(age: timedelta, **kwargs) -> _MemoryStore:
    """Fetch once, let the coordinator save it, then age the saved copy."""
    store = _MemoryStore()
    first = _started_coordinator(store, **kwargs)
    _run(first)
    assert first._test.tracked
    store.data["fetched_at"] = (NOW_UTC - age).isoformat()
    return store


@pytest.mark.parametrize("resource_ids", [("site-a",), ("site-a", "site-b")])
def test_restart_reuses_recent_forecast_without_spending_quota(resource_ids):
    store = _saved_forecast(timedelta(hours=1), resource_ids=resource_ids)

    restarted = _started_coordinator(store, value=9.0, resource_ids=resource_ids)
    restarted._api_calls_today = 9
    result = _run(restarted)

    assert restarted._test.tracked == []
    assert restarted._session.calls == []
    assert restarted._api_calls_today == 9
    assert result["forecasts"][0]["pv_estimate"] == 2.0 * len(resource_ids)
    assert result["current_estimate_kw"] == 2.0 * len(resource_ids)
    # The next fetch stays at its original time and restarts do not extend it.
    assert restarted.update_interval == timedelta(hours=2)
    assert store.data["fetched_at"] == (NOW_UTC - timedelta(hours=1)).isoformat()


def test_schedule_returns_to_normal_after_the_shortened_interval():
    store = _saved_forecast(timedelta(hours=1))
    restarted = _started_coordinator(store, value=9.0)
    restarted.data = _run(restarted)

    result = _run(restarted)

    assert restarted._test.tracked == [1]
    assert result["forecasts"][0]["pv_estimate"] == 9.0
    assert restarted.update_interval == timedelta(hours=3)


@pytest.mark.parametrize("change", ["due", "key", "source", "legacy", "sites", "day"])
def test_restart_fetches_when_saved_forecast_is_not_reusable(change):
    store = _saved_forecast(timedelta(hours=3 if change == "due" else 1))
    restarted = _started_coordinator(
        store, value=9.0, resource_ids=("site-z",) if change == "sites" else ("site-a",)
    )
    if change == "key":
        restarted._api_key = "another-key-654321"
    elif change == "source":
        store.data["source"] = "proxy"
    elif change == "legacy":
        del store.data["fetched_at"], store.data["account"]
    elif change == "day":
        store.data["date"] = "2026-10-08"

    result = _run(restarted)

    assert restarted._test.tracked == [1]
    assert result["forecasts"][0]["pv_estimate"] == 9.0


def test_saved_forecast_does_not_contain_the_api_key():
    store = _saved_forecast(timedelta(hours=1))

    assert "secret-key-123456" not in repr(store.data)


# ---------------------------------------------------------------------------
# Mobile settings API
# ---------------------------------------------------------------------------


class _JsonResponse(dict):
    def __init__(self, payload, status=200):
        super().__init__(payload)
        self.status = status


def _settings_view(hass):
    const = load_real_power_sync_const()
    package_name = "_power_sync_settings_view_pkg"
    package = types.ModuleType(package_name)
    package.__path__ = [str(COMPONENT)]
    sys.modules[package_name] = package
    names = [
        "_has_external_solcast_integration",
        "_has_external_volcast_integration",
        "_solcast_builtin_configured",
        "_normalize_solar_forecast_provider",
        "_has_open_meteo_solar_forecast",
        "_weather_entity_choices",
        "_solar_forecast_runtime_status",
        "WeatherSolcastSettingsView",
    ]
    nodes = load_source_nodes(INIT_PATH, names)
    tree = ast.parse(INIT_PATH.read_text())
    assigns = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            getattr(target, "id", None)
            in {"_SOLCAST_SETTINGS_KEYS", "_SOLCAST_EXTERNAL_SENSOR_PATTERNS", "_VOLCAST_EXTERNAL_SENSOR_PATTERNS"}
            for target in node.targets
        )
    ]
    module = ast.Module(body=[*assigns, *nodes], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace = {
        **vars(const),
        "__name__": f"{package_name}.view",
        "__package__": package_name,
        "__spec__": None,
        "Any": Any,
        "HomeAssistant": object,
        "HomeAssistantView": object,
        "web": SimpleNamespace(json_response=_JsonResponse, Request=object, Response=object),
        "_LOGGER": _Logger(),
    }
    import __future__

    exec(
        compile(module, str(INIT_PATH), "exec", flags=__future__.annotations.compiler_flag),
        namespace,
    )
    return namespace["WeatherSolcastSettingsView"](hass)


class _Entry:
    def __init__(self, options):
        self.entry_id = "entry-1"
        self.data = {}
        self.options = options


class _ConfigEntries:
    def __init__(self, entry):
        self.entry = entry
        self.reloaded: list[str] = []

    def async_entries(self, _domain):
        return [self.entry]

    def async_update_entry(self, entry, options=None, data=None):
        if options is not None:
            entry.options = options
        if data is not None:
            entry.data = data

    async def async_reload(self, entry_id):
        self.reloaded.append(entry_id)


class _States:
    def __init__(self, states):
        self._states = states

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_all(self, domain=None):
        return [state for entity_id, state in self._states.items() if entity_id.startswith(f"{domain}.")]


class _Request:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


def _hass(options, coordinator=None):
    entry = _Entry(options)
    tasks: list[Any] = []
    weather = SimpleNamespace(entity_id="weather.home", state="sunny", attributes={"friendly_name": "Home"})
    hass = SimpleNamespace(
        config_entries=_ConfigEntries(entry),
        config=SimpleNamespace(components={"open_meteo_solar_forecast"}),
        states=_States({"weather.home": weather}),
        data={"power_sync": {"entry-1": {"solcast_coordinator": coordinator}}},
        async_create_task=lambda coro: tasks.append(coro),
    )
    hass._tasks = tasks
    return hass


def test_settings_get_exposes_proxy_weather_and_status_fields():
    coordinator = SimpleNamespace(endpoint_status={"endpoint": "proxy", "endpoint_host": "proxy.example"})
    hass = _hass(
        {
            "solcast_enabled": True,
            "solcast_api_key": "secret",
            "solcast_resource_id": "site-a",
            "solcast_api_url": "https://proxy.example",
            "solcast_verify_ssl": False,
            "weather_entity": "weather.home",
            "weather_display_location": "Home",
        },
        coordinator,
    )
    view = _settings_view(hass)

    payload = asyncio.run(view.get(_Request({})))

    assert payload["solcast_proxy_supported"] is True
    assert payload["solcast_api_url"] == "https://proxy.example"
    assert payload["solcast_verify_ssl"] is False
    assert payload["solcast_status"]["endpoint"] == "proxy"
    assert payload["solcast_api_key_set"] is True
    assert payload["openweathermap_api_key_set"] is False
    assert payload["solar_forecast_integrations"] == {"solcast": False, "open_meteo": True, "volcast": False}
    assert payload["weather_entity"] == "weather.home"
    assert payload["weather_entities"] == [{"entity_id": "weather.home", "name": "Home"}]
    assert payload["weather_display_location"] == "Home"
    assert {item["value"] for item in payload["solcast_estimate_types"]} == {"estimate", "estimate10", "estimate90"}
    # Older app builds still read and resend the key itself.
    assert payload["solcast_api_key"] == "secret"
    json.dumps(payload)


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"solar_forecast_provider": "open_meteo"}, "open_meteo"),
        ({"solar_forecast_provider": "solcast"}, "open_meteo"),
        (
            {
                "solar_forecast_provider": "solcast",
                "solcast_enabled": True,
                "solcast_api_key": "k",
                "solcast_resource_id": "site-a",
            },
            "builtin",
        ),
    ],
)
def test_settings_get_reports_open_meteo_as_active_source(options, expected):
    view = _settings_view(_hass(options))

    payload = asyncio.run(view.get(_Request({})))

    assert payload["solar_forecast_source"] == expected
    assert payload["solar_forecast_active"] is True

def test_settings_post_normalizes_proxy_url_and_reloads():
    hass = _hass({"solcast_enabled": True, "solcast_api_key": "k", "solcast_resource_id": "site-a"})
    view = _settings_view(hass)

    response = asyncio.run(view.post(_Request({
        "solcast_api_url": "proxy.example.workers.dev/",
        "solcast_verify_ssl": True,
        "weather_entity": "weather.home",
        "weather_display_location": "  Beach house ",
    })))

    assert response.status == 200
    options = hass.config_entries.entry.options
    assert options["solcast_api_url"] == "https://proxy.example.workers.dev"
    assert options["solcast_verify_ssl"] is True
    assert options["weather_entity"] == "weather.home"
    assert options["weather_display_location"] == "Beach house"
    assert len(hass._tasks) == 1  # reload for the new Solcast endpoint
    for task in hass._tasks:
        task.close()


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"solcast_api_url": "ftp://proxy"}, "Solcast API URL"),
        ({"solcast_api_url": 5}, "must be a string"),
        ({"solcast_verify_ssl": "no"}, "must be a boolean"),
        ({"weather_entity": "sensor.temp"}, "weather.* entity"),
    ],
)
def test_settings_post_rejects_invalid_values(payload, message):
    hass = _hass({"solcast_api_url": "https://proxy.example"})
    view = _settings_view(hass)

    response = asyncio.run(view.post(_Request(payload)))

    assert response.status == 400
    assert message in response["error"]
    assert hass.config_entries.entry.options == {"solcast_api_url": "https://proxy.example"}


def test_settings_post_clears_weather_entity_without_reload():
    hass = _hass({"weather_entity": "weather.home"})
    view = _settings_view(hass)

    response = asyncio.run(view.post(_Request({"weather_entity": ""})))

    assert response.status == 200
    assert "weather_entity" not in hass.config_entries.entry.options
    assert hass._tasks == []


def test_setup_passes_endpoint_settings_to_coordinator():
    source = INIT_PATH.read_text()
    assert "api_url=solcast_api_url," in source
    assert "verify_ssl=solcast_verify_ssl," in source
