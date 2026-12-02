"""Behavioral tests for confirmed Tesla grid-charging writes."""

from __future__ import annotations

import asyncio
import importlib.util
import math
import functools
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "power_sync"
    / "tesla_grid_control.py"
)
SPEC = importlib.util.spec_from_file_location("tesla_grid_control_test", MODULE_PATH)
assert SPEC and SPEC.loader
tesla_grid_control = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tesla_grid_control)


RETRY_POLLS = (0.5, 1.5, 3.5, 5.5, 7.5, 12.5, 20, 30, 40, 45, 47, 50, 55, 59)


class _DelayedSession:
    def __init__(self, clock, *, off_at=math.inf, off_after_retry=False, missing=False):
        self.clock = clock
        self.off_at = off_at
        self.off_after_retry = off_after_retry
        self.missing = missing
        self.post_calls = []
        self.get_calls = []
        self.on_read = None

    def post(self, url, **kwargs):
        self.post_calls.append((self.clock.now, kwargs))
        return _Response(200, {"response": {"result": True}})

    def get(self, url, **kwargs):
        self.get_calls.append((self.clock.now, kwargs))
        if self.on_read:
            self.on_read()
        if self.missing:
            return _site_info_without_grid_charging_field()
        off = self.clock.now >= self.off_at or (
            self.off_after_retry and len(self.post_calls) > 1
        )
        return _site_info(not off)


async def _set_with_retry(session, clock, **kwargs):
    return await tesla_grid_control.async_set_tesla_grid_charging_confirmed(
        session, "https://example.invalid", "site", {}, False,
        confirmation_deadline=60, poll_offsets=RETRY_POLLS,
        retry_after=45, operation_deadline=60,
        sleep=clock.sleep, monotonic=clock.monotonic, **kwargs,
    )


def test_delayed_disable_confirms_without_resending_an_accepted_write():
    clock = _Clock()
    session = _DelayedSession(clock, off_at=30)
    result = asyncio.run(_set_with_retry(session, clock))
    assert result.applied
    assert clock.now == 30
    assert len(session.post_calls) == 1


def test_explicit_contrary_readback_allows_exactly_one_bounded_resend():
    clock = _Clock()
    session = _DelayedSession(clock, off_after_retry=True)
    result = asyncio.run(_set_with_retry(session, clock))
    assert result.applied
    assert [at for at, _ in session.post_calls] == [0, 45]
    assert 45 < clock.now <= 60


def test_retry_cannot_turn_a_never_applied_disable_into_success():
    clock = _Clock()
    session = _DelayedSession(clock)
    result = asyncio.run(_set_with_retry(session, clock))
    assert result.status is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    assert len(session.post_calls) == 2
    assert clock.now <= 60


def test_missing_fields_never_authorize_a_resend_or_confirm_disable():
    clock = _Clock()
    session = _DelayedSession(clock, missing=True)
    result = asyncio.run(_set_with_retry(session, clock))
    assert not result.applied
    assert result.status is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_FIELD_ABSENT
    assert len(session.post_calls) == 1


@pytest.mark.parametrize("gateway_disabled", [True, False])
def test_gateway_can_confirm_an_accepted_disable_when_cloud_omits_field(gateway_disabled):
    clock = _Clock()
    session = _DelayedSession(clock, missing=True)
    gateway_reads = []

    async def confirm_gateway_disabled():
        gateway_reads.append(clock.now)
        # The device applies the write before the cloud exposes its state.
        return gateway_disabled and clock.now >= 18

    result = asyncio.run(_set_with_retry(
        session, clock, confirm_gateway_disabled=confirm_gateway_disabled,
    ))

    assert result.applied is gateway_disabled
    assert gateway_reads == [20]
    assert len(session.post_calls) == 1
    if not gateway_disabled:
        assert result.status is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_FIELD_ABSENT


@pytest.mark.parametrize(
    ("paired_site", "gateway_din", "site_info", "confirmed", "read"),
    [
        ("123", "gateway", {"disallow_charge_from_grid_with_solar_installed": True}, True, True),
        ("456", "gateway", {"disallow_charge_from_grid_with_solar_installed": True}, False, False),
        ("123", "wrong", {"disallow_charge_from_grid_with_solar_installed": True}, False, False),
        ("123", "gateway", {}, False, True),
    ],
)
def test_force_discharge_confirms_only_an_explicit_read_from_the_paired_site(
    paired_site, gateway_din, site_info, confirmed, read,
):
    from test_tesla_local_settings import load_function, settings_context

    clock = _Clock()
    session = _DelayedSession(clock, missing=True)
    gateway = SimpleNamespace(
        din=gateway_din, read_config=AsyncMock(return_value={"site_info": site_info}),
        write_config=AsyncMock(),
    )
    namespace, _ = settings_context(gateway, method="tariff")
    namespace["entry"].data.update(tesla_energy_site_id="123", powerwall_local_din="gateway",
                                   powerwall_local_energy_site_id=paired_site)
    namespace.update({
        "time": SimpleNamespace(monotonic=clock.monotonic),
        "CONF_POWERWALL_LOCAL_DIN": "powerwall_local_din",
        "CONF_POWERWALL_LOCAL_ENERGY_SITE_ID": "powerwall_local_energy_site_id",
        "CONF_FLEET_API_BASE_URL": "fleet_api_base_url",
        "GRID_CONFIRMATION_POLL_OFFSETS": tesla_grid_control.GRID_CONFIRMATION_POLL_OFFSETS,
        "TeslaGridWriteStatus": tesla_grid_control.TeslaGridWriteStatus,
        "_command_generation": [0], "_tesla_charge_kick_generation": [0],
        "_record_tesla_settings_submission": AsyncMock(),
        "async_get_clientsession": lambda _: session,
        "get_tesla_api_base_url": lambda *_: "https://example.invalid",
        "async_set_tesla_grid_charging_confirmed": functools.partial(
            tesla_grid_control.async_set_tesla_grid_charging_confirmed,
            sleep=clock.sleep, monotonic=clock.monotonic,
        ),
    })
    component = MODULE_PATH.parent
    load_function(component / "powerwall_local/dispatch.py",
                  "confirm_paired_gateway_grid_charging_disabled", namespace)
    apply_grid = load_function(component / "__init__.py", "_tesla_force_apply_grid_charging",
                               namespace, strip_imports=True)

    result = asyncio.run(apply_grid([("123", "test-token", "fleet")], False, reason="force discharge"))

    assert result["confirmed_sites"] == (["123"] if confirmed else [])
    assert gateway.read_config.await_count == int(read)
    gateway.write_config.assert_not_called()
    assert len(session.post_calls) == 1


def test_contrary_cloud_readback_does_not_use_gateway_omission_fallback():
    clock = _Clock()
    session = _DelayedSession(clock)
    session.on_read = lambda: setattr(session, "missing", clock.now >= 20)

    async def unexpected_read():
        pytest.fail("Cloud supplied explicit contrary evidence")

    result = asyncio.run(_set_with_retry(session, clock, confirm_gateway_disabled=unexpected_read))

    assert not result.applied
    assert len(session.post_calls) == 1


@pytest.mark.parametrize("expires", [True, False])
def test_gateway_readback_cannot_survive_command_expiry_or_supersession(expires):
    clock = _Clock()
    session = _DelayedSession(clock, missing=True)
    current = True

    async def confirm_gateway_disabled():
        nonlocal current
        if expires:
            clock.now = 60
        else:
            current = False
        return True

    result = asyncio.run(_set_with_retry(
        session, clock, is_current=lambda: current,
        confirm_gateway_disabled=confirm_gateway_disabled,
    ))

    assert not result.applied
    assert len(session.post_calls) == 1


def test_generation_changed_inside_read_cannot_confirm_or_resend():
    clock = _Clock()
    session = _DelayedSession(clock, off_at=45)
    current = True

    def supersede():
        nonlocal current
        if clock.now >= 45:
            current = False

    session.on_read = supersede
    result = asyncio.run(_set_with_retry(session, clock, is_current=lambda: current))
    assert not result.applied
    assert result.detail == "superseded"
    assert len(session.post_calls) == 1


def test_contrary_read_followed_by_missing_fields_does_not_authorize_resend():
    clock = _Clock()
    session = _DelayedSession(clock)
    session.on_read = lambda: setattr(session, "missing", clock.now >= 40)
    result = asyncio.run(_set_with_retry(session, clock))
    assert not result.applied
    assert len(session.post_calls) == 1


def test_cancellation_during_wait_stops_before_resend():
    clock = _Clock()
    session = _DelayedSession(clock)
    result = asyncio.run(_set_with_retry(
        session, clock, is_current=lambda: clock.now < 45,
    ))
    assert result.detail == "superseded"
    assert len(session.post_calls) == 1
    assert clock.now == 45


def test_expired_shared_budget_prevents_even_the_initial_post():
    clock = _Clock()
    clock.now = 60
    session = _DelayedSession(clock)
    result = asyncio.run(_set_with_retry(session, clock))
    assert not result.applied
    assert not session.post_calls


def test_confirmation_after_deadline_is_not_accepted():
    clock = _Clock()
    session = _DelayedSession(clock, off_at=0)
    session.on_read = lambda: setattr(clock, "now", 61)
    result = asyncio.run(_set_with_retry(session, clock))
    assert not result.applied


def test_deadline_crossed_during_currency_check_never_starts_an_unbounded_read():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info(True)],
    )
    checks = 0

    def current():
        nonlocal checks
        checks += 1
        if checks == 3:  # The currency check immediately before the first GET.
            clock.now = 4.0
        return True

    result = asyncio.run(_set(session, clock, is_current=current))
    assert not result.applied
    assert not session.get_calls


def test_rejected_resend_does_not_confirm_the_original_accepted_write():
    clock = _Clock()

    class RejectedRetry(_DelayedSession):
        def post(self, url, **kwargs):
            response = super().post(url, **kwargs)
            if len(self.post_calls) > 1:
                return _Response(200, {"response": {"result": False, "reason": "denied"}})
            return response

    session = RejectedRetry(clock)
    result = asyncio.run(_set_with_retry(session, clock))
    assert not result.applied
    assert result.detail == "denied"
    assert len(session.post_calls) == 2


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Response:
    def __init__(
        self,
        status: int,
        payload: dict[str, Any] | None = None,
        *,
        text: str = "",
        headers: dict[str, str] | None = None,
        on_enter=None,
    ) -> None:
        self.status = status
        self._payload = payload
        self._text = text
        self.headers = headers or {}
        self._on_enter = on_enter

    async def __aenter__(self):
        if self._on_enter is not None:
            self._on_enter()
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self) -> dict[str, Any]:
        if self._payload is None:
            raise ValueError("no JSON")
        return self._payload

    async def text(self) -> str:
        return self._text


class _Session:
    def __init__(
        self,
        *,
        posts: list[_Response],
        gets: list[_Response],
    ) -> None:
        self.posts = posts
        self.gets = gets
        self.post_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs):
        self.post_calls.append({"url": url, **kwargs})
        return self.posts.pop(0)

    def get(self, url: str, **kwargs):
        self.get_calls.append({"url": url, **kwargs})
        return self.gets.pop(0)


def _site_info(enabled: bool) -> _Response:
    return _Response(
        200,
        {
            "response": {
                "components": {
                    "disallow_charge_from_grid_with_solar_installed": not enabled
                }
            }
        },
    )


def _site_info_without_grid_charging_field() -> _Response:
    return _Response(
        200,
        {
            "response": {
                "components": {
                    "grid_status": "SystemGridConnected",
                },
                "default_real_mode": "autonomous",
            }
        },
    )


async def _set(
    session: _Session,
    clock: _Clock,
    *,
    enabled: bool = True,
    is_current=None,
):
    return await tesla_grid_control.async_set_tesla_grid_charging_confirmed(
        session,
        "https://fleet-api.prd.na.vn.cloud.tesla.com",
        "site-1",
        {"Authorization": "Bearer token"},
        enabled,
        confirmation_deadline=4.0,
        poll_offsets=(0.0, 1.0, 2.0, 3.0),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        is_current=is_current,
    )


def test_accepted_write_polls_only_until_eventual_readback_confirmation():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_Response(503), _site_info(False), _site_info(True)],
    )

    outcome = asyncio.run(_set(session, clock))

    assert outcome.status is tesla_grid_control.TeslaGridWriteStatus.APPLIED
    assert len(session.post_calls) == 1
    assert len(session.get_calls) == 3
    assert session.post_calls[0]["json"] == {
        "disallow_charge_from_grid_with_solar_installed": False
    }


def test_accepted_write_that_never_applies_is_not_reported_successful():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info(False) for _ in range(4)],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )
    assert len(session.post_calls) == 1


def test_accepted_write_with_repeated_field_absence_is_classified_separately():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info_without_grid_charging_field() for _ in range(4)],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_FIELD_ABSENT
    )
    assert not outcome.applied
    assert len(session.get_calls) == 4


def test_empty_or_non_site_info_does_not_become_field_absent_compatibility():
    for payload in (
        {"response": {}},
        {"response": {"unrelated": True}},
        {"response": {"components": {"unrelated": True}}},
    ):
        clock = _Clock()
        session = _Session(
            posts=[_Response(200, {"response": {"result": True}})],
            gets=[_Response(200, payload) for _ in range(4)],
        )

        outcome = asyncio.run(_set(session, clock))

        assert (
            outcome.status
            is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
        )


def test_field_absence_followed_by_desired_readback_is_applied():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info_without_grid_charging_field(), _site_info(True)],
    )

    outcome = asyncio.run(_set(session, clock))

    assert outcome.status is tesla_grid_control.TeslaGridWriteStatus.APPLIED


def test_field_absence_followed_by_opposite_readback_stays_unconfirmed():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info_without_grid_charging_field(),
            _site_info(False),
            _site_info(False),
            _site_info(False),
        ],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )


def test_present_but_invalid_field_stays_unconfirmed():
    clock = _Clock()
    invalid = _Response(
        200,
        {
            "response": {
                "components": {
                    "disallow_charge_from_grid_with_solar_installed": None
                }
            }
        },
    )
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[invalid, invalid, invalid, invalid],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )


def test_no_parseable_site_info_stays_unconfirmed():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_Response(200) for _ in range(4)],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )


def test_single_field_absent_read_amid_transport_failures_stays_unconfirmed():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info_without_grid_charging_field(),
            _Response(503),
            _Response(503),
            _Response(503),
        ],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )


def test_transient_post_is_retried_but_accepted_post_is_not_duplicated():
    clock = _Clock()
    session = _Session(
        posts=[
            _Response(503, text="upstream unavailable"),
            _Response(200, {"response": {"result": True}}),
        ],
        gets=[_site_info(True)],
    )

    outcome = asyncio.run(_set(session, clock))

    assert outcome.status is tesla_grid_control.TeslaGridWriteStatus.APPLIED
    assert len(session.post_calls) == 2
    assert len(session.get_calls) == 1


def test_slow_read_skips_missed_absolute_poll_slots():
    clock = _Clock()
    slow_stale = _Response(
        200,
        {
            "response": {
                "disallow_charge_from_grid_with_solar_installed": True
            }
        },
        on_enter=lambda: setattr(clock, "now", clock.now + 2.6),
    )
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[slow_stale, _site_info(True)],
    )

    outcome = asyncio.run(_set(session, clock))

    assert outcome.status is tesla_grid_control.TeslaGridWriteStatus.APPLIED
    assert len(session.get_calls) == 2
    assert abs(clock.now - 3.0) < 1e-9


def test_response_body_rejection_is_rejected_without_readback():
    clock = _Clock()
    session = _Session(
        posts=[
            _Response(
                200,
                {"response": {"result": False, "reason": "not_allowed"}},
            )
        ],
        gets=[],
    )

    outcome = asyncio.run(_set(session, clock))

    assert outcome.status is tesla_grid_control.TeslaGridWriteStatus.REJECTED
    assert outcome.detail == "not_allowed"
    assert not session.get_calls


def test_generation_change_aborts_confirmation_without_another_write():
    clock = _Clock()
    current = True

    async def sleep_and_supersede(seconds: float) -> None:
        nonlocal current
        await clock.sleep(seconds)
        current = False

    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info(False)],
    )

    outcome = asyncio.run(
        tesla_grid_control.async_set_tesla_grid_charging_confirmed(
            session,
            "https://fleet-api.prd.na.vn.cloud.tesla.com",
            "site-1",
            {"Authorization": "Bearer token"},
            True,
            confirmation_deadline=4.0,
            poll_offsets=(0.0, 1.0, 2.0),
            sleep=sleep_and_supersede,
            monotonic=clock.monotonic,
            is_current=lambda: current,
        )
    )

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )
    assert outcome.detail == "superseded"
    assert len(session.post_calls) == 1
    assert len(session.get_calls) == 1


def test_generation_change_after_field_absence_is_not_compatibility_success():
    clock = _Clock()
    current = True

    async def sleep_and_supersede(seconds: float) -> None:
        nonlocal current
        await clock.sleep(seconds)
        current = False

    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info_without_grid_charging_field()],
    )

    outcome = asyncio.run(
        tesla_grid_control.async_set_tesla_grid_charging_confirmed(
            session,
            "https://fleet-api.prd.na.vn.cloud.tesla.com",
            "site-1",
            {"Authorization": "Bearer token"},
            True,
            confirmation_deadline=4.0,
            poll_offsets=(0.0, 1.0, 2.0),
            sleep=sleep_and_supersede,
            monotonic=clock.monotonic,
            is_current=lambda: current,
        )
    )

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )
    assert outcome.detail == "superseded"


def test_grid_charging_state_extraction_accepts_nested_and_top_level_shapes():
    extract = tesla_grid_control.tesla_grid_charging_enabled_from_site_info

    assert extract(
        {
            "components": {
                "disallow_charge_from_grid_with_solar_installed": "false"
            }
        }
    ) is True
    assert extract({"disallow_charge_from_grid_with_solar_installed": True}) is False
    assert extract({}) is None


def test_grid_charging_field_presence_distinguishes_absent_from_invalid():
    present = tesla_grid_control.tesla_grid_charging_field_present

    assert present(
        {
            "components": {
                "disallow_charge_from_grid_with_solar_installed": None
            }
        }
    )
    assert present(
        {"disallow_charge_from_grid_with_solar_installed": "unsupported"}
    )
    assert not present({"components": {"grid_status": "SystemGridConnected"}})


def test_stale_present_reads_before_field_absence_still_tolerate_enable():
    """The reported ticket-61 variant: a stale readback precedes the omission.

    Tesla omits ``disallow_charge_from_grid_with_solar_installed`` from
    ``site_info`` while grid charging is allowed, so an enable can never read
    back its own desired value.  When the first reads still carry the previous
    (disallowed) state and the later reads omit the field, the omission is the
    newest evidence and describes the requested state.
    """
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info(False),
            _site_info(False),
            _site_info_without_grid_charging_field(),
            _site_info_without_grid_charging_field(),
        ],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_FIELD_ABSENT
    )
    assert len(session.get_calls) == 4


def test_field_absent_warning_reports_how_many_reads_omitted_the_field(caplog):
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info(False),
            _site_info(False),
            _site_info_without_grid_charging_field(),
            _site_info_without_grid_charging_field(),
        ],
    )

    with caplog.at_level("WARNING"):
        asyncio.run(_set(session, clock))

    message = "\n".join(record.getMessage() for record in caplog.records)
    assert "the newest direct site_info readback omitted" in message
    assert "2 of 4 valid readback(s) omitted it" in message


def test_disable_keeps_the_unanimous_field_absence_rule():
    """The relaxed ordering rule is deliberately enable-only.

    An omission does not describe a requested *disable*, so this direction keeps
    the stricter unanimous rule: a site that never exposes the field at all must
    still be able to complete a restore instead of being left force-active.
    """
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info_without_grid_charging_field() for _ in range(4)],
    )

    outcome = asyncio.run(_set(session, clock, enabled=False))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_FIELD_ABSENT
    )


def test_disable_after_a_present_read_is_not_tolerated_by_ordering():
    """Guard: the enable-only relaxation must not leak into the disable path."""
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info(True),
            _site_info(True),
            _site_info_without_grid_charging_field(),
            _site_info_without_grid_charging_field(),
        ],
    )

    outcome = asyncio.run(_set(session, clock, enabled=False))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )
    assert not outcome.applied


def test_present_field_still_confirms_a_disable():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info(False)],
    )

    outcome = asyncio.run(_set(session, clock, enabled=False))

    assert outcome.status is tesla_grid_control.TeslaGridWriteStatus.APPLIED


def test_stale_present_read_after_field_absence_stays_unconfirmed_for_enable():
    """A contradicting read that arrives last is not overridden by an earlier omission."""
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info_without_grid_charging_field(),
            _site_info_without_grid_charging_field(),
            _site_info(False),
            _site_info(False),
        ],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )


def test_unconfirmed_warning_reports_the_readback_census(caplog):
    """The failure line must distinguish its sub-causes for support captures."""
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[_site_info(False) for _ in range(4)],
    )

    with caplog.at_level("WARNING"):
        outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )
    message = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    )
    assert "4 valid readback(s)" in message
    assert "0 omitted the field" in message
    assert "last observed enabled=False" in message


def _thin_site_info() -> _Response:
    """An HTTP 200 that carries a top-level marker but no components block."""
    return _Response(200, {"response": {"site_name": "Home"}})


def test_thin_payload_cannot_override_an_explicit_contrary_readback():
    """A response that never reported components is not evidence of omission.

    ``{"site_name": ...}`` satisfies tesla_site_info_has_structure through a
    top-level marker alone.  Treating its missing grid-charging field as an
    omission would let one truncated response outweigh the only readback that
    actually carried grid information.
    """
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info(False),
            _site_info(False),
            _site_info(False),
            _thin_site_info(),
        ],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )


def test_thin_payload_after_a_real_omission_does_not_grant_tolerance():
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info(False),
            _site_info(False),
            _site_info_without_grid_charging_field(),
            _thin_site_info(),
        ],
    )

    outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )


def test_components_reported_probe_separates_thin_from_real_payloads():
    assert not tesla_grid_control.tesla_site_info_reports_components(
        {"site_name": "Home"}
    )
    assert not tesla_grid_control.tesla_site_info_reports_components(
        {"components": {"unrelated": True}}
    )
    assert tesla_grid_control.tesla_site_info_reports_components(
        {"components": {"grid_status": "SystemGridConnected"}}
    )


def test_last_observed_is_not_reset_by_a_structurally_invalid_payload(caplog):
    clock = _Clock()
    session = _Session(
        posts=[_Response(200, {"response": {"result": True}})],
        gets=[
            _site_info_without_grid_charging_field(),
            _site_info_without_grid_charging_field(),
            _site_info(False),
            _Response(200, {"response": {}}),
        ],
    )

    with caplog.at_level("WARNING"):
        outcome = asyncio.run(_set(session, clock))

    assert (
        outcome.status
        is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    )
    message = "\n".join(record.getMessage() for record in caplog.records)
    assert "last observed enabled=False" in message
    assert "invalid readback=True" in message


def _recovery_info(disallow, *, din='gateway'):
    components = {'gateways': [{'din': din}]}
    if disallow is not None:
        components['disallow_charge_from_grid_with_solar_installed'] = disallow
    return _Response(200, {'response': {'components': components}})


@pytest.mark.parametrize('initial', [False, True, None])
def test_local_permission_recovery_verifies_gateway_and_original_setting(monkeypatch, initial):
    clock = _Clock()
    original = tesla_grid_control.async_set_tesla_grid_charging_confirmed
    monkeypatch.setattr(tesla_grid_control, 'async_set_tesla_grid_charging_confirmed',
                        functools.partial(original, sleep=clock.sleep, monotonic=clock.monotonic))
    session = _Session(posts=[_Response(200, {'response': {'result': True}})],
                       gets=[_recovery_info(initial), _recovery_info(True)])
    assert asyncio.run(tesla_grid_control.async_restore_tesla_grid_charging_confirmed(
        session, 'https://example.invalid', 'site', {}, gateway_din='gateway', is_current=lambda: True))
    assert len(session.post_calls) == (0 if initial is True else 1)
    if initial is not True:
        assert session.post_calls[0]['json'] == {'disallow_charge_from_grid_with_solar_installed': True}


@pytest.mark.parametrize('case', ['wrong_gateway', 'explicit_null', 'non_boolean', 'superseded', 'http_error'])
def test_local_permission_recovery_never_writes_without_current_explicit_identity(case):
    current = [True]
    response = _recovery_info('false' if case == 'non_boolean' else False,
                              din='another-gateway' if case == 'wrong_gateway' else 'gateway')
    if case == 'explicit_null':
        response._payload['response']['components']['disallow_charge_from_grid_with_solar_installed'] = None
    if case == 'superseded':
        response._on_enter = lambda: current.__setitem__(0, False)
    if case == 'http_error': response.status = 503
    session = _Session(posts=[], gets=[response])
    assert not asyncio.run(tesla_grid_control.async_restore_tesla_grid_charging_confirmed(
        session, 'https://example.invalid', 'site', {}, gateway_din='gateway', is_current=lambda: current[0]))
    assert not session.post_calls


@pytest.mark.parametrize('readback', [None, False, 1, 'true'])
@pytest.mark.parametrize('initial', [False, None])
def test_local_permission_recovery_rejects_accepted_but_unconfirmed_restore(monkeypatch, readback, initial):
    clock = _Clock()
    original = tesla_grid_control.async_set_tesla_grid_charging_confirmed
    monkeypatch.setattr(tesla_grid_control, 'async_set_tesla_grid_charging_confirmed',
                        functools.partial(original, sleep=clock.sleep, monotonic=clock.monotonic))
    session = _Session(posts=[_Response(200, {'response': {'result': True}})],
                       gets=[_recovery_info(initial)] + [_recovery_info(readback) for _ in range(5)])
    assert not asyncio.run(tesla_grid_control.async_restore_tesla_grid_charging_confirmed(
        session, 'https://example.invalid', 'site', {}, gateway_din='gateway', is_current=lambda: True))
    assert len(session.post_calls) == 1


class _ObservedAtFenceSession:
    """PowerSync Cloud proxy fence: a request whose control claim is older than
    the newest recorded write claim gets HTTP 503 (ticket 216)."""

    def __init__(self, clock: _Clock, *, concurrent_write_at: float) -> None:
        self.clock = clock
        self.concurrent_write_at = concurrent_write_at
        self.recorded_claim = 0.0
        self.post_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

    def _stale(self, headers: dict[str, str]) -> bool:
        if self.clock.now >= self.concurrent_write_at:
            # Another PowerSync writer (backup reserve) posted with a newer claim.
            self.recorded_claim = max(self.recorded_claim, self.concurrent_write_at)
        return float(headers["X-PowerSync-Control-Observed-At"]) < self.recorded_claim

    def post(self, url: str, **kwargs):
        self.post_calls.append({"url": url, **kwargs})
        if self._stale(kwargs["headers"]):
            return _Response(503, text='{"error":"authentication_temporarily_unavailable"}')
        self.recorded_claim = max(
            self.recorded_claim, float(kwargs["headers"]["X-PowerSync-Control-Observed-At"])
        )
        return _Response(200, {"response": {"result": True}})

    def get(self, url: str, **kwargs):
        self.get_calls.append({"url": url, **kwargs})
        if self._stale(kwargs["headers"]):
            return _Response(503, text='{"error":"authentication_temporarily_unavailable"}')
        return _site_info(False)


async def _set_disable_with_headers(session, clock, headers):
    return await tesla_grid_control.async_set_tesla_grid_charging_confirmed(
        session,
        "https://api.powersync.cc/api/proxy",
        "site-1",
        headers,
        False,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


def test_fixed_header_snapshot_is_fenced_after_a_concurrent_write(caplog):
    """Reproduce ticket 216: one snapshot reused across readbacks goes stale."""
    clock = _Clock()
    clock.now = 100.0
    session = _ObservedAtFenceSession(clock, concurrent_write_at=100.2)
    headers = {"Authorization": "Bearer t", "X-PowerSync-Control-Observed-At": "100.0"}

    with caplog.at_level("WARNING"):
        outcome = asyncio.run(_set_disable_with_headers(session, clock, headers))

    assert outcome.status is tesla_grid_control.TeslaGridWriteStatus.ACCEPTED_UNCONFIRMED
    assert all(
        call["headers"]["X-PowerSync-Control-Observed-At"] == "100.0"
        for call in session.get_calls
    )
    message = "\n".join(r.getMessage() for r in caplog.records)
    assert "0 valid readback(s)" in message
    assert "last failed read=HTTP 503" in message
    assert "authentication_temporarily_unavailable" in message


def test_header_factory_refreshes_the_claim_for_every_readback():
    """A disable confirms despite a concurrent reserve write mid-confirmation."""
    clock = _Clock()
    clock.now = 100.0
    session = _ObservedAtFenceSession(clock, concurrent_write_at=100.2)

    def headers():
        return {"Authorization": "Bearer t", "X-PowerSync-Control-Observed-At": str(clock.now)}

    outcome = asyncio.run(_set_disable_with_headers(session, clock, headers))

    assert outcome.applied
    assert len(session.post_calls) == 1
    assert float(session.get_calls[-1]["headers"]["X-PowerSync-Control-Observed-At"]) >= 100.2


def test_header_factory_refreshes_the_claim_for_post_retries():
    """A transient POST retry must not reuse the claim fenced by a newer write."""
    clock = _Clock()
    clock.now = 100.0
    posts = [_Response(503, text="busy"), _Response(200, {"response": {"result": True}})]
    seen: list[str] = []

    class _Session2(_Session):
        def post(self, url, **kwargs):
            seen.append(kwargs["headers"]["X-PowerSync-Control-Observed-At"])
            return super().post(url, **kwargs)

    session = _Session2(posts=posts, gets=[_site_info(False)])

    def headers():
        return {"X-PowerSync-Control-Observed-At": str(clock.now)}

    outcome = asyncio.run(_set_disable_with_headers(session, clock, headers))

    assert outcome.applied
    assert len(seen) == 2 and float(seen[1]) > float(seen[0])


def _coordinator_grid_method(grid_write):
    import ast
    import logging
    from pathlib import Path
    from types import SimpleNamespace
    from conftest import load_source_node

    root = Path(__file__).resolve().parents[1] / "custom_components" / "power_sync"
    ns = dict(
        async_set_tesla_grid_charging_confirmed=grid_write,
        TeslaGridWriteOutcome=tesla_grid_control.TeslaGridWriteOutcome,
        TeslaGridWriteStatus=tesla_grid_control.TeslaGridWriteStatus,
        _LOGGER=logging.getLogger("power_sync_test.coordinator"),
    )
    node = load_source_node(
        root / "coordinator.py", "set_grid_charging_enabled_outcome",
        parent="TeslaEnergyCoordinator",
    )
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])),
                 "coordinator_grid", "exec",
                 flags=__import__("__future__").annotations.compiler_flag), ns)
    tokens = iter(["t1", "t2", "t3"])
    obj = SimpleNamespace(
        session=object(), api_base_url="https://api.powersync.cc/api/proxy", site_id="site-1",
        invalidate_site_info_cache=lambda: None,
    )
    obj._get_current_token = lambda: next(tokens)
    obj._tesla_headers = lambda token: {"Authorization": f"Bearer {token}"}
    return ns["set_grid_charging_enabled_outcome"].__get__(obj)


@pytest.mark.parametrize(
    ("enabled", "status", "level"),
    [
        (True, "ACCEPTED_FIELD_ABSENT", "WARNING"),
        (False, "ACCEPTED_FIELD_ABSENT", "ERROR"),
        (False, "ACCEPTED_UNCONFIRMED", "ERROR"),
        (True, "ACCEPTED_UNCONFIRMED", "ERROR"),
    ],
)
def test_coordinator_grid_write_rebuilds_headers_and_grades_field_absent_enable(
    caplog, enabled, status, level,
):
    seen = []

    async def grid_write(session, base, site, headers, wanted):
        seen.append(headers())
        seen.append(headers())
        return tesla_grid_control.TeslaGridWriteOutcome(
            tesla_grid_control.TeslaGridWriteStatus[status], 200, "detail",
        )

    method = _coordinator_grid_method(grid_write)
    with caplog.at_level("WARNING", logger="power_sync_test.coordinator"):
        outcome = asyncio.run(method(enabled))

    assert not outcome.applied
    assert seen == [{"Authorization": "Bearer t1"}, {"Authorization": "Bearer t2"}]
    records = [r for r in caplog.records if "did not verify" in r.getMessage()]
    assert [r.levelname for r in records] == [level]
