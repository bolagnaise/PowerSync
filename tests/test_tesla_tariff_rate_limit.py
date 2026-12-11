"""TOU callers share site backpressure without queuing stale force tariffs."""

from __future__ import annotations

import ast
import asyncio
import copy
import json
import importlib.util
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def upload_harness(monkeypatch):
    source = (ROOT / "custom_components/power_sync/__init__.py").read_text()
    tree = ast.parse(source)
    names = {"send_tariff_to_tesla", "_send_tariff_to_tesla", "_tou_retry_after_too_long",
             "_summarize_tesla_tariff_structure"}
    nodes = [node for node in tree.body if getattr(node, "name", None) in names]
    clock = SimpleNamespace(now=0.0, sleeping=None, resume=None, confirmed=True)

    async def sleep(delay):
        if clock.sleeping is not None:
            clock.sleeping.set()
            await clock.resume.wait()
        clock.now += delay
        await asyncio.sleep(0)

    class Response:
        def __init__(self, status):
            self.status = status
            self.headers = {"Retry-After": "282"} if status == 429 else {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def text(self):
            return "rate_limited" if self.status == 429 else '{"error":"Invalid tariff provided"}'

        async def json(self):
            return {"response": {}}

    class Session:
        def __init__(self):
            self.responses = [429, 200, 200, 200]
            self.posts = []

        def post(self, url, **kwargs):
            self.posts.append((clock.now, url, kwargs["json"]))
            return Response(self.responses.pop(0))

    session = Session()
    coordinator = SimpleNamespace(
        _parse_retry_after=lambda response: float(response.headers.get("Retry-After", 0)) or None
    )
    monkeypatch.setitem(sys.modules, "power_sync.coordinator", coordinator)

    async def confirm(*_args, **_kwargs):
        return clock.confirmed

    namespace = {
        "__name__": "power_sync.tariff_upload_test",
        "__package__": "power_sync",
        "asyncio": SimpleNamespace(sleep=sleep, TimeoutError=asyncio.TimeoutError),
        "time": SimpleNamespace(monotonic=lambda: clock.now),
        "aiohttp": aiohttp,
        "DOMAIN": "power_sync",
        "TESLA_PROVIDER_TESLEMETRY": "teslemetry",
        "async_get_clientsession": lambda _hass: session,
        "get_tesla_api_base_url": lambda provider, region: region or provider,
        "_confirm_tesla_tariff_uploaded": confirm,
        "_LOGGER": logging.getLogger(__name__),
        "json": __import__("json"),
    }
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *nodes], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<tariff-upload>", "exec"), namespace)
    return namespace["send_tariff_to_tesla"], SimpleNamespace(data={}), session, clock


@pytest.fixture(scope="module")
def restore_helpers():
    """Exercise the actual persisted-baseline selector without importing HA."""
    tree = ast.parse((ROOT / "custom_components/power_sync/__init__.py").read_text())
    names = {"_select_restorable_tesla_tariff", "_is_powersync_force_tariff",
             "_iter_tariff_strings", "_FORCE_TARIFF_TEXT_MARKERS",
             "_FORCE_TARIFF_CODE_PREFIXES", "_MANAGER_OWN_TARIFF_CODES"}
    nodes = [node for node in tree.body if getattr(node, "name", None) in names
             or isinstance(node, ast.Assign) and any(
                 isinstance(target, ast.Name) and target.id in names for target in node.targets)]
    namespace = {"copy": copy}
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *nodes], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<restore-selector>", "exec"), namespace)
    spec = importlib.util.spec_from_file_location(
        "restore_tariff_time", ROOT / "custom_components/power_sync/tariff_time.py")
    tariff_time = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tariff_time)
    converter = ast.parse((ROOT / "custom_components/power_sync/tariff_converter.py").read_text())
    validators = [node for node in converter.body if getattr(node, "name", None)
                  in {"_valid_day_or_month", "_valid_tou_range"}]
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *validators], type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<tou-validator>", "exec"), namespace)
    return namespace["_select_restorable_tesla_tariff"], tariff_time, namespace["_valid_tou_range"]


def _sparse_restore_tariff(period):
    # Same abbreviated structure as the saved tariff in ticket 148. Prices and
    # identity are synthetic; there is no customer/site data in this fixture.
    tariff = {
        "version": 1, "name": "Custom", "utility": "Example",
        "daily_charges": [{"name": "Charge"}],
        "energy_charges": {"ALL": {"rates": {"ALL": 0}},
                           "Summer": {"rates": {"OFF_PEAK": .48}}, "Winter": {}},
        "seasons": {"Summer": {"fromDay": 1, "toDay": 31, "fromMonth": 1,
                               "toMonth": 12, "tou_periods": {
                                   "OFF_PEAK": {"periods": [copy.deepcopy(period)]}}},
                    "Winter": {}},
    }
    tariff["sell_tariff"] = copy.deepcopy(tariff)
    tariff["sell_tariff"]["energy_charges"]["Summer"]["rates"]["OFF_PEAK"] = .12
    return tariff


@pytest.mark.parametrize("period", [
    {"toDayOfWeek": 6},  # Actual newly observed variant: all scalar zeros omitted.
    {"toDayOfWeek": 6, "fromHour": 21},
    {"fromDayOfWeek": 5, "toDayOfWeek": 6, "toHour": 7},
    {"fromDayOfWeek": 0, "toDayOfWeek": 0, "fromHour": 22, "toHour": 7},
    {"fromDayOfWeek": 1, "toDayOfWeek": 5, "fromHour": 21, "toHour": 0},
    # Ticket 236: PowerSync's own PERIOD_00_00 (00:00-00:30) reads back with
    # both hours omitted. Restoring it as 00:00-24:30 made Tesla reject it.
    {"toDayOfWeek": 6, "toMinute": 30},
    {"toDayOfWeek": 6, "fromMinute": 15, "toMinute": 45},
])
def test_sparse_restore_expands_time_defaults_without_changing_schedule(restore_helpers, period):
    select, tariff_time, valid_range = restore_helpers
    original = _sparse_restore_tariff(period)
    before = copy.deepcopy(original)
    prepared = select(original)
    for side in (prepared, prepared["sell_tariff"]):
        expanded = side["seasons"]["Summer"]["tou_periods"]["OFF_PEAK"]["periods"][0]
        assert valid_range(expanded)
        assert set(expanded) == {"fromDayOfWeek", "toDayOfWeek", "fromHour",
                                 "toHour", "fromMinute", "toMinute"}
        assert all(expanded[key] == value for key, value in period.items())
        # Every minute of every weekday, including overnight and midnight edges.
        for minute in range(7 * 24 * 60):
            when = datetime(2026, 11, 1) + timedelta(minutes=minute)
            assert tariff_time.tou_period_matches(period, when) == tariff_time.tou_period_matches(expanded, when)
    assert prepared["energy_charges"] == before["energy_charges"]
    assert prepared["sell_tariff"]["energy_charges"] == before["sell_tariff"]["energy_charges"]
    assert original == before
    assert select(prepared) == prepared


@pytest.mark.parametrize("bad", [None, "bad", -1, True])
def test_restore_defaults_preserve_explicit_invalid_values(restore_helpers, bad):
    select, _tariff_time, valid_range = restore_helpers
    prepared = select(_sparse_restore_tariff({"toDayOfWeek": 6, "fromHour": bad}))
    period = prepared["seasons"]["Summer"]["tou_periods"]["OFF_PEAK"]["periods"][0]
    assert period["fromHour"] is bad
    assert not valid_range(period)


def test_persisted_sparse_tariff_is_prepared_at_real_upload_boundary(restore_helpers, upload_harness):
    select, _tariff_time, _valid_range = restore_helpers
    upload, hass, session, clock = upload_harness
    session.responses = [200, 200]
    tariff = _sparse_restore_tariff({"toDayOfWeek": 6})
    prepared = select(tariff)
    assert asyncio.run(upload(hass, "site-a", prepared, "token")) is True
    posted = session.posts[0][2]["tou_settings"]["tariff_content_v2"]
    for side in (posted, posted["sell_tariff"]):
        assert side["seasons"]["Summer"]["tou_periods"]["OFF_PEAK"]["periods"] == [{
            "fromDayOfWeek": 0, "toDayOfWeek": 6, "fromHour": 0,
            "toHour": 24, "fromMinute": 0, "toMinute": 0,
        }]
    # A successful POST still cannot clear the restore obligation without readback.
    clock.confirmed = False
    assert asyncio.run(upload(hass, "site-a", prepared, "token")) is False


def test_rejected_restore_tariff_logs_price_free_structure(restore_helpers, upload_harness, caplog):
    """Ticket 171: Tesla 400 'Invalid tariff provided' names no field."""
    select, _tariff_time, _valid_range = restore_helpers
    upload, hass, session, _clock = upload_harness
    session.responses = [400]
    tariff = select(_sparse_restore_tariff({"toDayOfWeek": 6, "fromHour": 21}))
    tariff["seasons"]["Summer"]["tou_periods"]["PEAK"] = {"periods": [{"toDayOfWeek": 4}]}
    with caplog.at_level(logging.ERROR):
        assert asyncio.run(upload(hass, "site-a", tariff, "token")) is False
    assert len(session.posts) == 1  # a 4xx is still never retried
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("Rejected Tesla tariff structure for site site-a: ")]
    assert len(lines) == 1
    summary = json.loads(lines[0].split(": ", 1)[1])
    assert summary["name"] == "Custom"
    buy = summary["buy"]
    assert buy["seasons"]["Summer"]["months"] == [1, 12]
    assert buy["seasons"]["Summer"]["periods"]["OFF_PEAK"] == [[0, 6, 21, 0, 24, 0]]
    # Absent bounds are visible as "-" rather than silently defaulted.
    assert buy["seasons"]["Summer"]["periods"]["PEAK"] == [["-", 4, "-", "-", "-", "-"]]
    assert buy["seasons"]["Winter"] == {"months": ["-", "-"], "days": ["-", "-"], "periods": {}}
    assert "Summer.PEAK has no rate" in buy["issues"]
    assert "empty season Winter" in buy["issues"]
    assert summary["sell"]["energy_charges"]["Summer"] == ["OFF_PEAK"]
    # Structural only: no buy (.48) or sell (.12) price reaches the log.
    assert "0.48" not in lines[0] and "0.12" not in lines[0]


def test_tariff_structure_summary_never_raises_and_is_bounded(upload_harness):
    upload, *_ = upload_harness
    summarize = upload.__globals__["_summarize_tesla_tariff_structure"]
    assert summarize(None) == "tariff type NoneType"
    assert summarize({"seasons": [], "energy_charges": 3, "sell_tariff": "x"}).startswith("{")
    huge = {"seasons": {f"S{i}": {"tou_periods": {"P": {"periods": [{}]}}} for i in range(500)}}
    text = summarize(huge, limit=200)
    assert len(text) <= 200 + len("...(truncated)") and text.endswith("...(truncated)")


def test_final_429_defers_fresh_call_until_retry_after_even_with_rotated_token(upload_harness):
    upload, hass, session, clock = upload_harness

    async def run():
        assert await upload(hass, "site-a", {"name": "normal"}, "token", max_retries=1) is False
        accepted = {}
        assert await upload(hass, "site-a", {"name": "force"}, "new-token", accepted_status=accepted) is False
        assert accepted == {}
        assert len(session.posts) == 1
        clock.now = 281.9
        assert await upload(hass, "site-a", {"name": "restore"}, "token") is False
        assert len(session.posts) == 1
        clock.now = 282.0
        assert await upload(hass, "site-a", {"name": "fresh"}, "token") is True
        assert [post[0] for post in session.posts] == [0.0, 282.0]

    asyncio.run(run())


def test_single_attempt_429_exposes_definite_rejection_without_acceptance(upload_harness):
    upload, hass, session, _clock = upload_harness
    accepted = {}
    assert asyncio.run(upload(hass, 'site-a', {}, 'token', max_retries=1,
                              accepted_status=accepted)) is False
    assert accepted == {'rejected': True}
    assert len(session.posts) == 1


@pytest.mark.parametrize('stage', ['async_fence', 'sync_fence'])
def test_failed_initial_fence_reports_no_tariff_submission(upload_harness, stage):
    upload, hass, session, _clock = upload_harness
    status = {}

    def denied():
        raise RuntimeError('policy changed before POST')

    async def before_write():
        if stage == 'async_fence':
            denied()
        return denied

    assert asyncio.run(upload(hass, 'site-a', {}, 'token', max_retries=1,
                              before_write=before_write, accepted_status=status)) is False
    assert session.posts == []
    assert status.get('not_submitted') is True


def test_later_fence_failure_does_not_hide_an_earlier_unknown_post(upload_harness):
    upload, hass, session, _clock = upload_harness
    status, checks = {}, []
    post = session.post

    def uncertain_post(url, **kwargs):
        post(url, **kwargs)
        raise aiohttp.ClientConnectionError('request outcome unknown')

    session.post = uncertain_post

    async def before_write():
        checks.append(True)
        if len(checks) == 2:
            raise RuntimeError('policy changed before retry')
        return lambda: None

    assert asyncio.run(upload(hass, 'site-a', {}, 'token', max_retries=2,
                              before_write=before_write, accepted_status=status)) is False
    assert len(session.posts) == 1
    assert status.get('not_submitted') is not True


def test_reused_not_submitted_status_is_cleared_before_an_unknown_post(upload_harness):
    upload, hass, session, _clock = upload_harness
    status = {'not_submitted': True}
    session.responses = [500]
    assert asyncio.run(upload(hass, 'site-a', {}, 'token', max_retries=1,
                              accepted_status=status)) is False
    assert len(session.posts) == 1 and status.get('not_submitted') is not True


@pytest.mark.parametrize('status', [200, 408, 500])
def test_unconfirmed_and_unknown_outcomes_never_claim_definite_rejection(upload_harness, status):
    upload, hass, session, clock = upload_harness
    session.responses = [status]
    clock.confirmed = False
    accepted = {}
    assert asyncio.run(upload(hass, 'site-a', {}, 'token', max_retries=1,
                              accepted_status=accepted)) is False
    assert accepted.get('rejected') is not True
    if status == 200:
        assert accepted.get('accepted') is True


def test_429_after_uncertain_earlier_attempt_does_not_claim_definite_rejection(upload_harness):
    upload, hass, session, _clock = upload_harness
    session.responses = [200, 429]
    post = session.post

    def uncertain_post(url, **kwargs):
        response = post(url, **kwargs)
        if len(session.posts) == 1:
            raise aiohttp.ClientConnectionError('first command may have been accepted')
        return response

    session.post = uncertain_post
    accepted = {}
    assert asyncio.run(upload(hass, 'site-a', {}, 'token', max_retries=2,
                              max_retry_after_seconds=5, accepted_status=accepted)) is False
    assert len(session.posts) == 2 and accepted.get('rejected') is not True


def test_deferred_call_clears_reused_rejection_status(upload_harness):
    upload, hass, session, _clock = upload_harness
    accepted = {}

    async def run():
        assert await upload(hass, 'site-a', {}, 'token', max_retries=1,
                            accepted_status=accepted) is False
        assert accepted == {'rejected': True}
        assert await upload(hass, 'site-a', {}, 'token', max_retries=1,
                            accepted_status=accepted) is False
        assert accepted == {} and len(session.posts) == 1

    asyncio.run(run())


def test_overlapping_force_upload_is_deferred_during_normal_upload_retry(upload_harness):
    upload, hass, session, clock = upload_harness

    async def run():
        clock.sleeping, clock.resume = asyncio.Event(), asyncio.Event()
        normal = asyncio.create_task(upload(hass, "site-a", {"name": "normal"}, "token", max_retries=2))
        await clock.sleeping.wait()
        try:
            assert await upload(hass, "site-a", {"name": "force"}, "token") is False
            assert len(session.posts) == 1
        finally:
            clock.resume.set()
            assert await normal is True
        assert [post[0] for post in session.posts] == [0.0, 282.0]
        # Deferred payloads are never queued and replayed after the caller ends.
        assert all(post[2]["tou_settings"]["tariff_content_v2"]["name"] == "normal" for post in session.posts)

    asyncio.run(run())


def test_reserved_native_handoff_defers_price_upload_but_admits_owner(upload_harness):
    upload, hass, session, _clock = upload_harness
    session.responses = [200, 200]
    owner = object()
    slot = {'busy': False, 'retry_at': 0.0, 'reservation': owner}
    hass.data['power_sync'] = {'_tesla_tou_uploads': {('teslemetry', 'teslemetry', 'site-a'): slot}}
    async def run():
        assert not await upload(hass, 'site-a', {'name': 'normal'}, 'token')
        assert not session.posts
        assert not await upload(hass, 'site-a', {}, 'token', upload_owner=object())
        assert await upload(hass, 'site-a', {'name': 'force'}, 'token', upload_owner=owner)
        assert slot['reservation'] is owner and not slot['busy']
        assert await upload(hass, 'site-b', {}, 'token')
    asyncio.run(run())


def test_other_sites_and_api_providers_are_not_blocked(upload_harness):
    upload, hass, session, _clock = upload_harness

    async def run():
        assert await upload(hass, "site-a", {}, "token", max_retries=1) is False
        assert await upload(hass, "site-b", {}, "token") is True
        assert await upload(hass, "site-a", {}, "token", api_provider="fleet_api") is True
        assert len(session.posts) == 3

    asyncio.run(run())


def test_cancelled_retry_releases_busy_slot_but_preserves_cooldown(upload_harness):
    upload, hass, session, clock = upload_harness

    async def run():
        clock.sleeping, clock.resume = asyncio.Event(), asyncio.Event()
        pending = asyncio.create_task(upload(hass, "site-a", {}, "token"))
        await clock.sleeping.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert await upload(hass, "site-a", {}, "token", max_retries=1) is False
        assert len(session.posts) == 1
        clock.now = 282.0
        assert await upload(hass, "site-a", {}, "token") is True

    asyncio.run(run())


def test_accepted_unconfirmed_upload_preserves_status_and_releases_slot(upload_harness):
    upload, hass, session, clock = upload_harness
    session.responses = [200, 200]

    async def run():
        clock.confirmed = False
        accepted, readback = {}, {}
        assert await upload(hass, "site-a", {}, "token", accepted_status=accepted, readback_status=readback) is False
        assert accepted == {"accepted": True}
        assert readback == {"status": "unconfirmed"}
        clock.confirmed = True
        assert await upload(hass, "site-a", {}, "token") is True
        assert len(session.posts) == 2

    asyncio.run(run())


@pytest.mark.parametrize("limited_site,expected_delay", [("site-a", 283), ("other-site", 60)])
def test_restore_retry_waits_out_its_site_cooldown(limited_site, expected_delay):
    """A known five-minute cooldown must not burn three one-minute retries."""
    tree = ast.parse((ROOT / "custom_components/power_sync/__init__.py").read_text())
    function = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_schedule_tesla_restore_retry")
    scheduled = []
    now = datetime(2026, 10, 20, tzinfo=timezone.utc)
    namespace = {
        "restore_retry_count": 0,
        "restore_was_force_charging": True,
        "force_charge_state": {"active": True},
        "force_discharge_state": {"active": False},
        "_command_generation": [7], "_restore_generation": 7,
        "site_configs": [("site-a", "token", "teslemetry")],
        "entry": SimpleNamespace(entry_id="entry", data={}),
        "CONF_FLEET_API_BASE_URL": "fleet_base_url",
        "get_tesla_api_base_url": lambda provider, region: region or provider,
        "hass": SimpleNamespace(data={"power_sync": {"_tesla_tou_uploads": {
            ("teslemetry", "teslemetry", limited_site): {"busy": False, "retry_at": 382.0},
        }}}),
        "DOMAIN": "power_sync",
        "time": SimpleNamespace(monotonic=lambda: 100.0),
        "dt_util": SimpleNamespace(utcnow=lambda: now),
        "timedelta": timedelta,
        "async_track_point_in_utc_time": lambda hass, callback, when: scheduled.append(when),
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[function], type_ignores=[])), "<restore-retry>", "exec"), namespace)
    assert namespace["_schedule_tesla_restore_retry"]("tariff deferred") is True
    assert scheduled == [now + timedelta(seconds=expected_delay)]


@pytest.mark.parametrize("payload_name", ["normal", "force-charge", "force-discharge", "restore"])
def test_superseded_tariff_is_not_retried_after_cooldown(upload_harness, payload_name):
    """A newer command during Retry-After revokes the old payload's authority."""
    upload, hass, session, clock = upload_harness

    async def run():
        generation = [7]
        clock.sleeping, clock.resume = asyncio.Event(), asyncio.Event()
        accepted = {}
        old = asyncio.create_task(upload(
            hass, "site-a", {"name": payload_name}, "token",
            accepted_status=accepted, is_current=lambda: generation[0] == 7,
        ))
        await clock.sleeping.wait()
        generation[0] = 8
        clock.resume.set()
        assert await old is False
        assert len(session.posts) == 1
        assert accepted == {}
        # The latest caller can submit a freshly evaluated payload once the
        # provider cooldown expires. The obsolete payload is never replayed.
        assert await upload(hass, "site-a", {"name": "latest"}, "token") is True
        assert [post[2]["tou_settings"]["tariff_content_v2"]["name"]
                for post in session.posts] == [payload_name, "latest"]

    asyncio.run(run())


def test_superseded_tariff_is_blocked_before_first_post(upload_harness):
    upload, hass, session, _clock = upload_harness
    assert asyncio.run(upload(
        hass, "site-a", {}, "token", is_current=lambda: False,
    )) is False
    assert session.posts == []


def test_current_tariff_still_retries_and_confirms(upload_harness):
    upload, hass, session, _clock = upload_harness
    assert asyncio.run(upload(
        hass, "site-a", {}, "token", is_current=lambda: True,
    )) is True
    assert [post[0] for post in session.posts] == [0.0, 282.0]


@pytest.mark.parametrize("mode", ["charge", "discharge"])
@pytest.mark.parametrize("transition", ["current", "superseded", "expired"])
def test_force_upload_completion_preserves_newer_command_and_expiry(mode, transition):
    """Run each real force upload loop across a delayed provider response."""
    import copy

    tree = ast.parse((ROOT / "custom_components/power_sync/__init__.py").read_text())
    handler = next(node for node in ast.walk(tree)
                   if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == f"handle_force_{mode}")
    upload_loop = next(node for node in ast.walk(handler)
                      if isinstance(node, ast.For)
                      and any(isinstance(child, ast.Name)
                              and child.id == "upload_status"
                              for child in ast.walk(node)))
    now = datetime(2026, 10, 20, 7, 25, tzinfo=timezone.utc)
    clock = SimpleNamespace(now=now)
    generation = [7]
    cleanup = []
    predicates = []

    async def upload(*args, accepted_status, is_current, **kwargs):
        assert kwargs["entry_id"] == "entry"
        assert is_current()
        predicates.append(is_current)
        if transition == "superseded":
            generation[0] += 1
        elif transition == "expired":
            clock.now += timedelta(minutes=5)
        accepted_status["accepted"] = True
        return True

    async def cleanup_failed(reason):
        cleanup.append(reason)

    ns = {
        "hass": None,
        "site_configs": [("site-a", "token", "teslemetry")],
        "entry": SimpleNamespace(entry_id="entry", data={}),
        "CONF_FLEET_API_BASE_URL": "fleet_base_url",
        "send_tariff_to_tesla": upload,
        "_command_generation": generation,
        "_restore_gen": 7,
        "actual_expiry": now + timedelta(minutes=1),
        "dt_util": SimpleNamespace(utcnow=lambda: clock.now),
        "accepted_sites": [], "unconfirmed_sites": [], "all_success": True,
        f"{mode}_tariff": {"name": mode},
        f"_cleanup_failed_tesla_force_{mode}": cleanup_failed,
        "_LOGGER": logging.getLogger(__name__),
    }
    wrapper = ast.AsyncFunctionDef(
        name="run", args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[],
                                      kw_defaults=[], defaults=[]),
        body=[copy.deepcopy(upload_loop), ast.Return(value=ast.Constant("activate"))],
        decorator_list=[],
    )
    exec(compile(ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[])),
                 "<force-upload-loop>", "exec"), ns)
    result = asyncio.run(ns["run"]())
    if transition == "current":
        assert result == "activate"
        assert ns["accepted_sites"] == ["site-a"]
        # The real caller's predicate must expire as well as detect ownership.
        clock.now = ns["actual_expiry"]
        assert predicates[0]() is False
        clock.now = now
        generation[0] += 1
        assert predicates[0]() is False
    else:
        assert result["success"] is False
        assert ns["accepted_sites"] == []
    assert bool(cleanup) == (transition == "expired")


@pytest.mark.parametrize("handler_name,generation_name", [
    ("_handle_sync_tou_internal", "sync_command_generation"),
    ("handle_restore_normal", "_restore_generation"),
])
def test_sync_and_restore_uploads_pass_their_own_generation(handler_name, generation_name):
    tree = ast.parse((ROOT / "custom_components/power_sync/__init__.py").read_text())
    handler = next(node for node in ast.walk(tree)
                   if isinstance(node, ast.AsyncFunctionDef) and node.name == handler_name)
    upload = next(node for node in ast.walk(handler)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == "send_tariff_to_tesla")
    predicate = next(keyword.value for keyword in upload.keywords if keyword.arg == "is_current")
    generation = [7]
    runtime = {}
    entry = SimpleNamespace(data={"tesla_energy_site_id": "site"})
    namespace = {"_command_generation": generation, generation_name: 7,
                 "sync_runtime": runtime, "sync_site_id": "site", "entry": entry,
                 "CONF_TESLA_ENERGY_SITE_ID": "tesla_energy_site_id",
                 "_aemo_dispatch_entry_data": lambda: runtime,
                 "_is_monitoring_mode": lambda: False, "_monitoring_sync_override": False}
    if isinstance(predicate, ast.Name):
        helper = next(n for n in handler.body if isinstance(n, ast.FunctionDef)
                      and n.name == predicate.id)
        exec(compile(ast.Module(body=[helper], type_ignores=[]), "<upload guard>", "exec"), namespace)
    is_current = eval(compile(ast.Expression(body=predicate), "<upload-authority>", "eval"), namespace)
    assert is_current() is True
    generation[0] += 1
    assert is_current() is False


def test_non_periodic_upload_waits_out_long_retry_after(upload_harness):
    """Manual syncs and restore_normal keep the uncapped Retry-After wait."""
    upload, hass, session, _clock = upload_harness

    assert asyncio.run(upload(hass, "site-a", {"name": "restore"}, "token")) is True
    assert [post[0] for post in session.posts] == [0.0, 282.0]


def test_periodic_upload_drops_retry_after_longer_than_cap(upload_harness):
    """A periodic sync must not resend its tariff at the next sync boundary."""
    upload, hass, session, clock = upload_harness

    async def run():
        assert await upload(
            hass, "site-a", {"name": "stale"}, "token", max_retry_after_seconds=60.0,
        ) is False
        assert [post[0] for post in session.posts] == [0.0]
        # The dropped retry keeps the shared cooldown, so Retry-After holds.
        clock.now = 281.9
        assert await upload(hass, "site-a", {"name": "early"}, "token") is False
        clock.now = 300.0
        assert await upload(
            hass, "site-a", {"name": "fresh"}, "token", max_retry_after_seconds=60.0,
        ) is True
        assert [post[2]["tou_settings"]["tariff_content_v2"]["name"]
                for post in session.posts] == ["stale", "fresh"]

    asyncio.run(run())


def test_native_max_revalidates_permission_at_every_tariff_retry(upload_harness):
    upload,hass,session,clock=upload_harness
    checks=[]
    async def before_write():
        checks.append(clock.now)
        def fence():
            if clock.now>0: raise RuntimeError('native Max request expired')
        return fence
    async def run():
        assert not await upload(hass,'site-a',{'name':'Max'},'token',max_retries=2,before_write=before_write)
        assert len(session.posts)==1
        assert checks==[0,282]
    asyncio.run(run())


def test_periodic_upload_still_retries_short_retry_after(upload_harness):
    upload, hass, session, _clock = upload_harness
    session.responses = [429, 200]
    original_post = session.post

    def post(url, **kwargs):
        response = original_post(url, **kwargs)
        if response.status == 429:
            response.headers = {"Retry-After": "30"}
        return response

    session.post = post
    assert asyncio.run(upload(
        hass, "site-a", {}, "token", max_retry_after_seconds=60.0,
    )) is True
    assert [post[0] for post in session.posts] == [0.0, 30.0]


def _sync_check_calls(tree):
    return [node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "handle_sync_rest_api_check"]


def test_only_periodic_price_syncs_cap_retry_after():
    tree = ast.parse((ROOT / "custom_components/power_sync/__init__.py").read_text())
    periodic = {}
    for call in _sync_check_calls(tree):
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        name = keywords["check_name"].value
        periodic[name] = "periodic" in keywords and keywords["periodic"].value is True
    assert periodic == {
        "service call": False,
        "restore normal": False,
        "restore normal fallback": False,
        "aemo dispatch": True,
        "cron fallback": True,
        "octopus :00/:30": True,
        "Octopus source revision": True,
        "agl static startup": False,
        "flow power startup": False,
    }

    sync = next(node for node in ast.walk(tree)
                if isinstance(node, ast.AsyncFunctionDef)
                and node.name == "_handle_sync_tou_internal")
    upload = next(node for node in ast.walk(sync)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == "send_tariff_to_tesla")
    cap = next(keyword.value for keyword in upload.keywords
               if keyword.arg == "max_retry_after_seconds")
    for is_periodic, expected in ((True, 60.0), (False, None)):
        assert eval(compile(ast.Expression(body=cap), "<cap>", "eval"), {
            "periodic": is_periodic,
            "TOU_PERIODIC_SYNC_MAX_RETRY_AFTER_SECONDS": 60.0,
        }) == expected


def test_restore_normal_marks_failed_sync_restores():
    """A failed restore sync must keep restore_normal's pending cleanup state."""
    source = (ROOT / "custom_components/power_sync/__init__.py").read_text()
    restore = next(node for node in ast.walk(ast.parse(source))
                   if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == "handle_restore_normal")
    restore_source = ast.get_source_segment(source, restore)
    assert "SERVICE_SYNC_TOU" not in restore_source
    assert 'if tariff_restored is not True:\n                    _mark_tesla_restore_failed(' in restore_source
    assert 'if fallback_restored is False:\n                        _mark_tesla_restore_failed(' in restore_source


def test_periodic_upload_keeps_cooldown_after_dropping_long_5xx_retry(upload_harness):
    """A dropped 503 retry must still hold every caller until Retry-After ends."""
    upload, hass, session, clock = upload_harness
    session.responses = [503, 200]
    original_post = session.post

    def post(url, **kwargs):
        response = original_post(url, **kwargs)
        if response.status == 503:
            response.headers = {"Retry-After": "600"}
        return response

    session.post = post

    async def run():
        assert await upload(
            hass, "site-a", {"name": "stale"}, "token", max_retry_after_seconds=60.0,
        ) is False
        clock.now = 300.0
        assert await upload(
            hass, "site-a", {"name": "early"}, "token", max_retry_after_seconds=60.0,
        ) is False
        assert len(session.posts) == 1
        clock.now = 600.0
        assert await upload(
            hass, "site-a", {"name": "fresh"}, "token", max_retry_after_seconds=60.0,
        ) is True
        assert [(post[0], post[2]["tou_settings"]["tariff_content_v2"]["name"])
                for post in session.posts] == [(0.0, "stale"), (600.0, "fresh")]

    asyncio.run(run())


def _expanded_minutes(period):
    """Return the week-minutes covered by a fully explicit Tesla period."""
    days = range(period["fromDayOfWeek"], period["toDayOfWeek"] + 1)
    start = period["fromHour"] * 60 + period["fromMinute"]
    end = period["toHour"] * 60 + period["toMinute"]
    assert start < end  # this fixture uses no overnight ranges
    return {day * 1440 + minute for day in days for minute in range(start, end)}


def test_sunday_only_readback_restores_without_overlapping_week(restore_helpers, upload_harness):
    """Ticket 171: a Sunday period reads back with both day fields omitted.

    The reporter's rejected restore showed OFF_PEAK [0,6,6:00-24:00] beside
    Saturday [6,6,6:00-24:00] and weekday PEAK. PowerSync had uploaded Sunday
    as 0->0; Tesla's readback dropped those zeros and the restore default
    widened it to every day, overlapping PEAK, so Tesla returned 400.
    """
    select, _tariff_time, valid_range = restore_helpers
    upload, hass, session, _clock = upload_harness
    tariff = _sparse_restore_tariff({"toDayOfWeek": 6})
    tou = tariff["seasons"]["Summer"]["tou_periods"]
    tou["OFF_PEAK"] = {"periods": [
        {"fromDayOfWeek": 1, "toDayOfWeek": 5, "fromHour": 6, "toHour": 17},
        {"fromDayOfWeek": 1, "toDayOfWeek": 5, "fromHour": 20, "toHour": 24},
        {"fromHour": 6, "toHour": 24},  # Sunday 0->0 with both zeros omitted
        {"fromDayOfWeek": 6, "toDayOfWeek": 6, "fromHour": 6, "toHour": 24},
    ]}
    tou["PEAK"] = {"periods": [{"fromDayOfWeek": 1, "toDayOfWeek": 5, "fromHour": 17, "toHour": 20}]}
    tou["SUPER_OFF_PEAK"] = {"periods": [{"toDayOfWeek": 6, "toHour": 6}]}
    tariff["energy_charges"]["Summer"]["rates"].update(PEAK=.6, SUPER_OFF_PEAK=.1)
    tariff["sell_tariff"] = copy.deepcopy(tariff)

    prepared = select(tariff)
    session.responses = [200]
    assert asyncio.run(upload(hass, "site-a", prepared, "token")) is True
    posted = session.posts[0][2]["tou_settings"]["tariff_content_v2"]
    for side in (posted, posted["sell_tariff"]):
        periods = side["seasons"]["Summer"]["tou_periods"]
        assert periods["OFF_PEAK"]["periods"][2] == {
            "fromDayOfWeek": 0, "toDayOfWeek": 0, "fromHour": 6,
            "toHour": 24, "fromMinute": 0, "toMinute": 0,
        }
        covered = set()
        for container in periods.values():
            for period in container["periods"]:
                assert valid_range(period)
                minutes = _expanded_minutes(period)
                assert not covered & minutes  # no two periods overlap
                covered |= minutes
        assert covered == set(range(7 * 1440))  # and the whole week is covered


def test_legacy_widened_sunday_baseline_is_narrowed_on_restore(restore_helpers, upload_harness):
    """Ticket 171 follow-up: a baseline saved before v2.12.1844 already holds
    the widened Sunday period as explicit 0->6 beside Saturday 6->6.

    The reporter's retest still logged OFF_PEAK [0,6,6:00-24:00] next to
    [6,6,6:00-24:00] and weekday PEAK/SHOULDER. Restore must narrow that
    persisted copy back to Sunday only, on buy and sell sides.
    """
    select, _tariff_time, valid_range = restore_helpers
    upload, hass, session, _clock = upload_harness
    tariff = _sparse_restore_tariff({"toDayOfWeek": 6})
    full = lambda f, t, fh, th: {"fromDayOfWeek": f, "toDayOfWeek": t, "fromHour": fh,
                                  "fromMinute": 0, "toHour": th, "toMinute": 0}
    tou = tariff["seasons"]["Summer"]["tou_periods"]
    tou["OFF_PEAK"] = {"periods": [full(1, 5, 6, 12), full(0, 6, 6, 24), full(6, 6, 6, 24)]}
    tou["PEAK"] = {"periods": [full(1, 5, 17, 20)]}
    tou["SHOULDER"] = {"periods": [full(1, 5, 12, 17), full(1, 5, 20, 24)]}
    tou["SUPER_OFF_PEAK"] = {"periods": [full(0, 6, 0, 6)]}
    tariff["energy_charges"]["Summer"]["rates"].update(PEAK=.6, SHOULDER=.3, SUPER_OFF_PEAK=.1)
    tariff["sell_tariff"] = copy.deepcopy(tariff)
    persisted = copy.deepcopy(tariff)

    prepared = select(tariff)
    assert tariff == persisted  # persisted baseline is not mutated in place
    session.responses = [200]
    assert asyncio.run(upload(hass, "site-a", prepared, "token")) is True
    posted = session.posts[0][2]["tou_settings"]["tariff_content_v2"]
    for side in (posted, posted["sell_tariff"]):
        periods = side["seasons"]["Summer"]["tou_periods"]
        assert periods["OFF_PEAK"]["periods"][1] == full(0, 0, 6, 24)
        assert periods["SUPER_OFF_PEAK"]["periods"][0] == full(0, 6, 0, 6)  # genuine all-week kept
        covered = set()
        for container in periods.values():
            for period in container["periods"]:
                assert valid_range(period)
                minutes = _expanded_minutes(period)
                assert not covered & minutes
                covered |= minutes
        assert covered == set(range(7 * 1440))


def test_all_week_period_without_weekend_signature_is_left_unchanged(restore_helpers):
    select, _tariff_time, _valid_range = restore_helpers
    full = lambda f, t, fh, th: {"fromDayOfWeek": f, "toDayOfWeek": t, "fromHour": fh,
                                  "fromMinute": 0, "toHour": th, "toMinute": 0}
    tariff = _sparse_restore_tariff(full(0, 6, 6, 24))
    tariff["seasons"]["Summer"]["tou_periods"]["PEAK"] = {"periods": [full(1, 5, 17, 20)]}
    prepared = select(tariff)
    assert prepared["seasons"]["Summer"]["tou_periods"]["OFF_PEAK"]["periods"][0] == full(0, 6, 6, 24)
