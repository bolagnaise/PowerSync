"""Tesla export-limit clamp inference.

Tesla publishes no curtailment flag, so PowerSync infers when the gateway is
throttling solar at its native site export limit. The inferred clamp feeds
``is_curtailed``, which lets the Solar Surplus minimum-amp probe reveal solar
that a zero-export Powerwall site otherwise hides from surplus charging.
"""

from __future__ import annotations

import importlib.util
import sys
import time
import types

import pytest

import test_home_load_telemetry as harness


def _load_live_status():
    """Load live_status.py alone; the automations package pulls in all of HA."""
    path = harness.COMPONENT_ROOT / "automations" / "live_status.py"
    spec = importlib.util.spec_from_file_location("_tesla_export_limit_live_status", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


coordinator_data_to_ev_live_status = _load_live_status().coordinator_data_to_ev_live_status


def harness_coordinator_module():
    """The coordinator module the harness imported under its HA stubs.

    Use the harness's own module object, not whatever ``sys.modules`` names
    now: other files (e.g. test_ev_vehicle_status) replace
    ``power_sync.coordinator`` with a bare stub on a shared worker.
    """
    return harness._PS_MODULES[0]
from power_sync.tesla_export_limit import (
    export_limit_clamped,
    export_limit_confirmation_settings,
    export_limit_fields,
    native_export_limit_kw,
)


def _snapshot(limit_kw, **overrides):
    site_info = {} if limit_kw is None else {"min_site_meter_power_ac": limit_kw}
    values = dict(
        solar_w=4200.0, grid_w=0.0, battery_w=0.0, load_w=4200.0,
        grid_status="SystemGridConnected", soc=100.0,
        total_pack_full_wh=None, total_pack_remaining_wh=None,
        raw={"dcq": {}, "config": {"site_info": site_info}},
        config_observed_monotonic=time.monotonic(),
    )
    values.update(overrides)
    return types.SimpleNamespace(**values)


def _clamped(**overrides):
    kwargs = dict(limit_kw=0.0, grid_kw=0.0, battery_kw=0.0, solar_kw=4.2,
                  soc_pct=100.0, grid_connected=True)
    kwargs.update(overrides)
    return export_limit_clamped(**kwargs)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(-5.0, 5.0), (0, 0.0), (-0.0, 0.0), (1.5, None), (None, None),
     (True, None), (float("nan"), None), (-1e9, None), ("-5", None)],
)
def test_native_export_limit_reads_signed_gateway_value(raw, expected):
    snap = _snapshot(None if raw is None else raw)
    assert native_export_limit_kw(snap) == expected


def test_native_export_limit_is_unknown_without_config():
    assert native_export_limit_kw(types.SimpleNamespace(raw={"config": None})) is None
    assert native_export_limit_kw(types.SimpleNamespace(raw=None)) is None


def test_zero_export_site_with_full_idle_battery_is_clamped():
    assert _clamped() is True
    assert _clamped(grid_kw=0.09) is True  # small import within tolerance


def test_capped_export_site_is_clamped_only_at_the_limit():
    assert _clamped(limit_kw=5.0, grid_kw=-4.9) is True
    assert _clamped(limit_kw=5.0, grid_kw=-3.0) is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"limit_kw": None},            # gateway limit unknown
        {"grid_connected": False},     # islanded: grid is 0 for another reason
        {"grid_connected": None},      # transitional grid state
        {"soc_pct": 90.0},             # battery can still absorb surplus
        {"battery_kw": 2.0},           # discharging (e.g. PowerSync force export)
        {"solar_kw": 0.0},             # night
        {"grid_kw": 1.5},              # importing
        {"soc_pct": None},
        {"grid_kw": float("nan")},
    ],
)
def test_clamp_requires_every_condition(overrides):
    assert _clamped(**overrides) is False


def test_fields_mark_clamp_as_curtailed_for_the_ev_probe():
    fields = export_limit_fields(
        _snapshot(0.0), grid_kw=0.0, battery_kw=0.0, solar_kw=4.2,
        soc_pct=100.0, grid_connected=True,
    )
    assert fields == {
        "native_export_limit_kw": 0.0,
        "export_limit_clamped": True,
        "tesla_export_blocked": False,  # a zero limit is not an export rule
        "is_curtailed": True,
    }
    # Never published under the optimizer's export-limit planning key.
    assert "export_limit_kw" not in fields


def test_tesla_local_data_flags_zero_export_clamp_for_ev_live_status():
    local = harness._FakeLocalPowerwallCoordinator(_snapshot(0.0), ev_power_w=0.0)
    coordinator = harness._new_tesla_coordinator(local)

    data = coordinator._local_powerwall_energy_data()

    assert data["native_export_limit_kw"] == 0.0
    assert data["export_limit_clamped"] is True
    assert "export_limit_kw" not in data
    assert coordinator_data_to_ev_live_status(data)["is_curtailed"] is True


def test_tesla_data_ignores_a_stale_gateway_config_read():
    snap = _snapshot(0.0, config_observed_monotonic=time.monotonic() - 3600)
    local = harness._FakeLocalPowerwallCoordinator(snap, ev_power_w=0.0)
    coordinator = harness._new_tesla_coordinator(local)

    data = coordinator._local_powerwall_energy_data()

    assert data["native_export_limit_kw"] is None
    assert data["export_limit_clamped"] is False
    assert data["is_curtailed"] is False


def test_tesla_data_without_paired_gateway_reports_no_clamp():
    coordinator = harness._new_tesla_coordinator(None)

    fields = harness_coordinator_module()._tesla_export_limit_fields(
        coordinator.hass, coordinator._entry_id, 0.0, 0.0, 4.2, 100.0, "Active",
    )

    assert fields == {
        "native_export_limit_kw": None,
        "export_limit_clamped": False,
        "tesla_export_blocked": False,
        "is_curtailed": False,
    }


# --- Export rule "never" blocks export below the configured limit (Discord #461)


def test_never_export_rule_clamps_below_a_16kw_gateway_limit():
    ticket = dict(limit_kw=16.0, grid_kw=0.0, battery_kw=0.0, solar_kw=2.3, soc_pct=99.5)
    assert _clamped(**ticket) is False
    assert _clamped(**ticket, export_blocked=True) is True
    assert _clamped(**{**ticket, "limit_kw": None}, export_blocked=True) is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"grid_kw": -5.0},             # still exporting: the rule is not in effect
        {"grid_kw": 1.5},
        {"grid_connected": None},
        {"soc_pct": 90.0},
        {"battery_kw": 2.0},
        {"solar_kw": 0.0},
        {"grid_kw": None},
    ],
)
def test_never_export_rule_still_needs_every_other_condition(overrides):
    assert _clamped(**{"limit_kw": 16.0, **overrides}, export_blocked=True) is False


def _ticket_461_coordinator(*, enabled=True, cached=None, gateway=None, local=True, **snap):
    snapshot = _snapshot(-16.0, solar_w=2300.0, load_w=2300.0, soc=99.5,
                         grid_export_rule=gateway, **snap)
    coordinator = harness._new_tesla_coordinator(
        harness._FakeLocalPowerwallCoordinator(snapshot, ev_power_w=0.0) if local else None
    )
    entry = types.SimpleNamespace(
        data={}, options={"battery_curtailment_enabled": enabled, "battery_system": "tesla"},
    )
    coordinator.hass.config_entries = types.SimpleNamespace(
        async_get_entry=lambda _entry_id: entry
    )
    domain_data = next(iter(coordinator.hass.data.values()))
    domain_data[coordinator._entry_id]["cached_export_rule"] = cached
    return coordinator


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (dict(cached="never"), True),                        # PowerSync curtailed
        (dict(cached="battery_ok", gateway="never"), True),  # gateway reports it
        (dict(cached="battery_ok", gateway="pv_only"), False),
        (dict(cached="never", enabled=False), False),        # cache not maintained
    ],
)
def test_tesla_data_uses_the_export_rule_for_ev_live_status(options, expected):
    data = _ticket_461_coordinator(**options)._local_powerwall_energy_data()

    assert data["native_export_limit_kw"] == 16.0  # still the gateway's own limit
    assert data["export_limit_clamped"] is expected
    assert coordinator_data_to_ev_live_status(data)["is_curtailed"] is expected


def test_never_export_rule_works_without_a_paired_gateway():
    coordinator = _ticket_461_coordinator(cached="never", local=False)

    fields = harness_coordinator_module()._tesla_export_limit_fields(
        coordinator.hass, coordinator._entry_id, 0.0, 0.0, 2.3, 99.5, "Active",
    )

    assert fields["native_export_limit_kw"] is None
    assert fields["is_curtailed"] is True


def test_blocked_export_stays_known_while_the_battery_discharges():
    """The clamp clears on a step too far; the rule must still be visible."""
    values = dict(grid_kw=0.0, battery_kw=0.4, solar_kw=8.0, soc_pct=99.5)
    fields = export_limit_fields(None, **values, grid_connected=True, export_rule="never")
    assert fields["is_curtailed"] is False
    assert fields["tesla_export_blocked"] is True
    status = coordinator_data_to_ev_live_status(fields)
    assert status["tesla_export_blocked"] is True

    off_grid = export_limit_fields(None, **values, grid_connected=False, export_rule="never")
    assert off_grid["tesla_export_blocked"] is False
    assert coordinator_data_to_ev_live_status({})["tesla_export_blocked"] is False


@pytest.mark.parametrize(
    ("data", "options", "gateway_kw", "expected"),
    [
        ({"battery_system": "tesla"}, {"optimization_max_grid_export_w": 5000}, None,
         {"export_limit_enforced": False, "powerwall_export_limit_kw": None}),
        ({"battery_system": "tesla"}, {"optimization_max_grid_export_w": 5000}, 5.0,
         {"export_limit_enforced": False, "powerwall_export_limit_kw": 5.0}),
        ({}, {"optimization_max_grid_export_w": 5000,
              "optimization_export_limit_enforced": True}, 10.0,
         {"export_limit_enforced": True, "powerwall_export_limit_kw": None}),
        ({"battery_system": "sigenergy"}, {}, None, {}),
    ],
)
def test_settings_clients_get_the_export_limit_confirmation_ticket_244(
    monkeypatch, data, options, gateway_kw, expected,
):
    const = types.SimpleNamespace(
        BATTERY_SYSTEM_TESLA="tesla",
        CONF_BATTERY_SYSTEM="battery_system",
        CONF_OPTIMIZATION_EXPORT_LIMIT_ENFORCED="optimization_export_limit_enforced",
        CONF_OPTIMIZATION_MAX_GRID_EXPORT_W="optimization_max_grid_export_w",
    )
    monkeypatch.setitem(sys.modules, "power_sync.const", const)
    entry = types.SimpleNamespace(data=data, options=options)
    coordinator = types.SimpleNamespace(
        _powerwall_gateway_export_limit_kw=lambda: gateway_kw)

    assert export_limit_confirmation_settings(entry, coordinator) == expected
    assert export_limit_confirmation_settings(None, coordinator) == {}
