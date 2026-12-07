"""Tests for EV ownership persistence and restart recovery."""

from __future__ import annotations

import asyncio
import ast
import importlib
import logging
import math
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


ROOT = Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"

_ps = types.ModuleType("power_sync")
_ps.__path__ = [str(ROOT)]
sys.modules["power_sync"] = _ps

_automations = types.ModuleType("power_sync.automations")
_automations.__path__ = [str(ROOT / "automations")]
sys.modules["power_sync.automations"] = _automations

ev_ownership = importlib.import_module("power_sync.automations.ev_ownership")


class _Entry:
    entry_id = "entry-1"
    data = {}
    options = {}


class _MappedEntry(_Entry):
    data = {
        "ev_provider": "both",
        "tesla_ble_entity_prefix": "tesla_ble_car",
        "tesla_ble_vehicle_mapping": "5YJTEST0000000001=tesla_ble_car",
    }


class _Hass:
    def __init__(self) -> None:
        self.data = {"power_sync": {"entry-1": {}}}
        self.created_tasks = []

    def async_create_task(self, coro):
        self.created_tasks.append(coro)


class _Store:
    def __init__(self, data=None) -> None:
        self._data = data or {}
        self.saved = 0

    async def async_save(self):
        self.saved += 1


@pytest.mark.parametrize("journal", [
    {"5YJ3E1EA7KF000001": {"attempts": {"old": {"operation": "start", "outcome": "sent_unknown"}},
                           "quarantine": {"prefix": "second", "phase": "isolated"}}},
    {"invalid": ["retained for diagnosis"]},
])
def test_transport_recovery_survives_runtime_save_and_reload(journal):
    from copy import deepcopy
    hass, entry, store = _Hass(), _Entry(), _Store()
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime.update(automation_store=store, ev_transport_recovery=deepcopy(journal))
    assert asyncio.run(ev_ownership.persist_ev_runtime_state(hass, entry, store))
    restored = _Hass()
    restored.data["power_sync"][entry.entry_id]["automation_store"] = store
    ev_ownership.restore_ev_runtime_state(restored, entry, store)
    assert restored.data["power_sync"][entry.entry_id]["ev_transport_recovery"] == journal
    assert restored.data["power_sync"][entry.entry_id]["ev_transport_recovery"] is not journal
    assert restored.data["power_sync"][entry.entry_id].get("ev_ownership", {}) == {}
    for pending in restored.created_tasks:
        pending.close()


def _set_external_policy(hass, vehicle_id, policy):
    store = _Store(
        {
            "vehicle_charging_configs": [
                {
                    "vehicle_id": vehicle_id,
                    "external_control_policy": policy,
                }
            ]
        }
    )
    hass.data["power_sync"]["entry-1"]["automation_store"] = store
    return store


def test_external_control_policy_defaults_to_override_and_normalizes_yield():
    hass = _Hass()

    assert (
        ev_ownership.get_external_control_policy(hass, _Entry(), "VIN123")
        == "override"
    )
    _set_external_policy(hass, "VIN123", "yield")
    assert (
        ev_ownership.get_external_control_policy(hass, _Entry(), "VIN123")
        == "yield"
    )


def test_invalid_persisted_external_control_policy_fails_safe_to_override():
    hass = _Hass()
    _set_external_policy(hass, "VIN123", "surprise")

    assert (
        ev_ownership.get_external_control_policy(hass, _Entry(), "VIN123")
        == "override"
    )


def test_unique_generic_profile_can_explicitly_yield_default_loadpoint():
    hass = _Hass()
    store = _set_external_policy(hass, "generic_ev", "yield")
    store._data["vehicle_charging_configs"][0]["charger_type"] = "generic"

    assert (
        ev_ownership.get_external_control_policy(hass, _Entry(), None)
        == "yield"
    )


def test_ambiguous_default_tesla_profile_cannot_advertise_yield_support():
    assert not ev_ownership.external_control_policy_supported("_default", "tesla")
    assert ev_ownership.external_control_policy_supported("_default", "ocpp")
    assert ev_ownership.external_control_policy_supported("VIN123", "tesla")


def test_external_policy_resolves_stored_ble_profile_from_runtime_vin():
    hass = _Hass()
    _set_external_policy(hass, "ble_tesla_ble_car", "yield")

    assert ev_ownership.external_control_vehicle_ids_match(
        hass,
        _MappedEntry(),
        "ble_tesla_ble_car",
        "5YJTEST0000000001",
    )
    assert (
        ev_ownership.get_external_control_policy(
            hass,
            _MappedEntry(),
            "5YJTEST0000000001",
        )
        == "yield"
    )


def test_external_observation_requires_explicit_yield_policy():
    hass = _Hass()

    assert not ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        "VIN123",
    )
    assert ev_ownership.get_ev_ownership(hass, _Entry(), "VIN123") == (None, None)

    _set_external_policy(hass, "VIN123", "yield")
    assert ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        "VIN123",
    )
    assert ev_ownership.get_ev_ownership(hass, _Entry(), "VIN123")[1]["owner"] == "external"


def test_override_policy_releases_stale_external_lease_for_automated_owner():
    hass = _Hass()
    ev_ownership.claim_ev_ownership(
        hass,
        _Entry(),
        "VIN123",
        owner="external",
        owner_mode="external",
    )

    can_claim, lease_id, lease, reason = ev_ownership.can_claim_ev_ownership(
        hass,
        _Entry(),
        "VIN123",
        owner_mode="smart_schedule",
    )

    assert can_claim is True
    assert lease_id is None
    assert lease is None
    assert reason is None
    assert ev_ownership.get_ev_ownership(hass, _Entry(), "VIN123") == (None, None)


def test_effective_owner_ignores_stale_external_lease_under_override():
    hass = _Hass()
    ev_ownership.claim_ev_ownership(
        hass,
        _Entry(),
        "VIN123",
        owner="external",
        owner_mode="external",
    )

    assert ev_ownership.get_active_ev_owner_mode(
        hass,
        _Entry(),
        "VIN123",
    ) is None
    assert ev_ownership.get_ev_ownership(hass, _Entry(), "VIN123") == (None, None)


def test_persist_ev_runtime_state_saves_ownership_and_last_commands():
    hass = _Hass()
    store = _Store()
    hass.data["power_sync"]["entry-1"]["automation_store"] = store

    ev_ownership.claim_ev_ownership(
        hass,
        _Entry(),
        "VIN123",
        owner_mode="manual",
        command="start",
        reason="Manual start",
    )

    # Drain the best-effort save scheduled by claim_ev_ownership.
    for task in hass.created_tasks:
        asyncio.run(task)

    assert store.saved == 1
    runtime = store._data["ev_runtime_state"]
    assert runtime["active_ownership"]["VIN123"]["owner_mode"] == "manual"
    assert runtime["last_commands"]["VIN123"]["command"] == "start"


def test_capability_probe_record_survives_restart_for_bounded_recovery():
    hass = _Hass()
    store = _Store()
    entry_data = hass.data["power_sync"]["entry-1"]
    entry_data["automation_store"] = store
    entry_data["ev_capability_refresh_records"] = {
        "VIN123|WC-A|1": {
            "vin": "VIN123",
            "connector_serial": "WC-A",
            "phase": "probing",
            "start_confirmed": True,
            "stop_required": True,
        }
    }

    asyncio.run(ev_ownership.persist_ev_runtime_state(hass, _Entry(), store))
    restored_hass = _Hass()
    restored_hass.data["power_sync"]["entry-1"]["automation_store"] = store
    ev_ownership.restore_ev_runtime_state(restored_hass, _Entry(), store)

    restored = restored_hass.data["power_sync"]["entry-1"][
        "ev_capability_refresh_records"
    ]
    assert restored["VIN123|WC-A|1"]["start_confirmed"] is True
    assert restored["VIN123|WC-A|1"]["stop_required"] is True


def test_restore_ev_runtime_state_clears_stale_active_ownership():
    store = _Store(
        {
            "ev_runtime_state": {
                "active_ownership": {
                    "VIN123": {
                        "owner": "powersync",
                        "owner_mode": "manual",
                        "last_command": {
                            "command": "start",
                            "at": "2026-05-01T00:00:00+00:00",
                            "source": "powersync",
                            "success": True,
                            "reason": "Manual start",
                        },
                    }
                },
                "last_commands": {
                    "VIN123": {
                        "command": "start",
                        "at": "2026-05-01T00:00:00+00:00",
                        "source": "powersync",
                        "success": True,
                        "reason": "Manual start",
                    }
                },
            }
        }
    )
    hass = _Hass()
    hass.data["power_sync"]["entry-1"]["automation_store"] = store

    result = ev_ownership.restore_ev_runtime_state(hass, _Entry(), store)
    for task in hass.created_tasks:
        asyncio.run(task)

    assert result["restored_ownership"] == 1
    assert result["restored_commands"] == 1
    assert result["resumable_manual_sessions"] == {}
    assert result["expired_manual_sessions"] == {}
    assert hass.data["power_sync"]["entry-1"]["ev_ownership"] == {}
    recovered = hass.data["power_sync"]["entry-1"]["ev_recovered_ownership"]
    assert recovered["VIN123"]["owner_mode"] == "manual"
    last_command = hass.data["power_sync"]["entry-1"]["ev_last_command"]["VIN123"]
    assert last_command["command"] == "ha_restart_recovery"
    assert last_command["success"] is True
    assert "manual ownership" in last_command["reason"]


def test_restore_ev_runtime_state_resaves_cleared_snapshot():
    store = _Store(
        {
            "ev_runtime_state": {
                "active_ownership": {
                    "VIN123": {"owner": "powersync", "owner_mode": "solar_surplus"}
                },
                "last_commands": {},
            }
        }
    )
    hass = _Hass()
    hass.data["power_sync"]["entry-1"]["automation_store"] = store

    ev_ownership.restore_ev_runtime_state(hass, _Entry(), store)
    for task in hass.created_tasks:
        asyncio.run(task)

    runtime = store._data["ev_runtime_state"]
    assert runtime["active_ownership"] == {}
    assert runtime["last_commands"]["VIN123"]["command"] == "ha_restart_recovery"


def test_consume_recovered_ev_ownership_is_fresh_exact_and_one_shot():
    vehicle_id = "5YJTEST0000000001"
    saved_at = datetime.now(timezone.utc).isoformat()
    store = _Store(
        {
            "ev_runtime_state": {
                "active_ownership": {
                    vehicle_id: {
                        "owner": "powersync",
                        "owner_mode": "solar_surplus",
                        "charger_type": "tesla",
                        "session_id": "solar-session",
                        "last_commanded_amps": 1,
                    }
                },
                "last_commands": {},
                "saved_at": saved_at,
            }
        }
    )
    hass = _Hass()
    hass.data["power_sync"]["entry-1"]["automation_store"] = store

    ev_ownership.restore_ev_runtime_state(hass, _Entry(), store)
    for task in hass.created_tasks:
        asyncio.run(task)

    assert (
        ev_ownership.consume_recovered_ev_ownership(
            hass,
            _Entry(),
            "5YJOTHER000000001",
            expected_owner_family="solar_surplus",
        )
        is None
    )
    recovered = ev_ownership.consume_recovered_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        expected_owner_family="solar_surplus",
    )
    assert recovered is not None
    assert recovered["session_id"] == "solar-session"
    assert recovered["last_commanded_amps"] == 1
    assert recovered["recovered_saved_at"] == saved_at
    assert (
        ev_ownership.consume_recovered_ev_ownership(
            hass,
            _Entry(),
            vehicle_id,
            expected_owner_family="solar_surplus",
        )
        is None
    )


def test_consume_recovered_ev_ownership_rejects_stale_snapshot():
    vehicle_id = "5YJTEST0000000001"
    store = _Store(
        {
            "ev_runtime_state": {
                "active_ownership": {
                    vehicle_id: {
                        "owner": "powersync",
                        "owner_mode": "solar_surplus",
                        "charger_type": "tesla",
                        "session_id": "stale-session",
                    }
                },
                "last_commands": {},
                "saved_at": (
                    datetime.now(timezone.utc) - timedelta(minutes=16)
                ).isoformat(),
            }
        }
    )
    hass = _Hass()
    hass.data["power_sync"]["entry-1"]["automation_store"] = store

    ev_ownership.restore_ev_runtime_state(hass, _Entry(), store)
    for task in hass.created_tasks:
        asyncio.run(task)

    assert (
        ev_ownership.consume_recovered_ev_ownership(
            hass,
            _Entry(),
            vehicle_id,
            expected_owner_family="solar_surplus",
        )
        is None
    )
    assert hass.data["power_sync"]["entry-1"]["ev_recovered_ownership"] == {}


def test_restore_ev_runtime_state_returns_unexpired_manual_quick_session():
    store = _Store(
        {
            "ev_runtime_state": {
                "active_ownership": {
                    "generic_ev": {
                        "owner": "powersync",
                        "owner_mode": "manual",
                        "quick_control": True,
                        "duration_minutes": 30,
                        "expires_at": "2099-05-01T01:30:00+00:00",
                        "resume_params": {
                            "charger_type": "generic",
                            "charger_switch_entity": "switch.granny_charger",
                            "source_mode": "standard",
                        },
                    }
                },
                "last_commands": {},
            }
        }
    )
    hass = _Hass()
    hass.data["power_sync"]["entry-1"]["automation_store"] = store

    result = ev_ownership.restore_ev_runtime_state(hass, _Entry(), store)
    for task in hass.created_tasks:
        asyncio.run(task)

    assert result["resumable_manual_sessions"] == {
        "generic_ev": {
            "owner": "powersync",
            "owner_mode": "manual",
            "quick_control": True,
            "duration_minutes": 30,
            "expires_at": "2099-05-01T01:30:00+00:00",
            "resume_params": {
                "charger_type": "generic",
                "charger_switch_entity": "switch.granny_charger",
                "source_mode": "standard",
            },
        }
    }


def test_restore_ev_runtime_state_does_not_resume_expired_manual_quick_session():
    store = _Store(
        {
            "ev_runtime_state": {
                "active_ownership": {
                    "generic_ev": {
                        "owner": "powersync",
                        "owner_mode": "manual",
                        "quick_control": True,
                        "expires_at": "2020-05-01T01:30:00+00:00",
                        "resume_params": {
                            "charger_type": "generic",
                            "charger_switch_entity": "switch.granny_charger",
                        },
                    }
                },
                "last_commands": {},
            }
        }
    )
    hass = _Hass()
    hass.data["power_sync"]["entry-1"]["automation_store"] = store

    result = ev_ownership.restore_ev_runtime_state(hass, _Entry(), store)
    for task in hass.created_tasks:
        asyncio.run(task)

    assert result["resumable_manual_sessions"] == {}
    assert result["expired_manual_sessions"]["generic_ev"]["expires_at"] == (
        "2020-05-01T01:30:00+00:00"
    )


def test_takeover_flag_only_replaces_solar_surplus_ownership():
    assert ev_ownership.can_take_over_ev_ownership(
        "solar_surplus",
        "price_level_opportunity",
        allow_takeover=True,
    )
    assert ev_ownership.can_take_over_ev_ownership(
        "smart_schedule_solar_surplus",
        "price_level_opportunity",
        allow_takeover=True,
    )
    assert ev_ownership.can_take_over_ev_ownership(
        "solar_surplus",
        "smart_schedule",
        allow_takeover=True,
    )

    assert not ev_ownership.can_take_over_ev_ownership(
        "manual",
        "price_level_opportunity",
        allow_takeover=True,
    )
    assert not ev_ownership.can_take_over_ev_ownership(
        "smart_schedule",
        "price_level_opportunity",
        allow_takeover=True,
    )


def test_explicit_boost_can_take_over_automated_or_manual_ownership():
    assert ev_ownership.can_take_over_ev_ownership("smart_schedule", "boost")
    assert ev_ownership.can_take_over_ev_ownership("manual", "boost")
    assert ev_ownership.can_take_over_ev_ownership("solar_surplus", "boost")
    assert ev_ownership.can_take_over_ev_ownership("scheduled", "boost")


def test_boost_is_its_own_arbitration_family_and_yields_to_manual():
    assert ev_ownership.owner_family("boost") == "boost"
    # Boost supersedes automated owners, but a later manual command still wins.
    assert ev_ownership.can_take_over_ev_ownership("boost", "manual")
    assert not ev_ownership.can_take_over_ev_ownership("boost", "smart_schedule")


def test_automated_owners_yield_to_external_ownership():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _set_external_policy(hass, vehicle_id, "yield")
    ev_ownership.claim_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        owner="external",
        owner_mode="external",
    )

    for owner_mode in (
        "smart_schedule",
        "price_level_opportunity",
        "scheduled",
        "solar_surplus",
    ):
        can_claim, _lease_id, lease, reason = ev_ownership.can_claim_ev_ownership(
            hass,
            _Entry(),
            vehicle_id,
            owner_mode=owner_mode,
            allow_takeover=True,
        )
        assert can_claim is False
        assert lease["owner"] == "external"
        assert reason == "external already owns this loadpoint"


def test_manual_command_can_take_over_external_ownership():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _set_external_policy(hass, vehicle_id, "yield")
    ev_ownership.claim_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        owner="external",
        owner_mode="external",
    )

    can_claim, lease_id, _lease, reason = ev_ownership.can_claim_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        owner_mode="manual",
    )

    assert can_claim is True
    assert lease_id == vehicle_id
    assert reason is None


def test_recent_powersync_command_blocks_stale_external_observation():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _set_external_policy(hass, vehicle_id, "yield")
    command = ev_ownership.record_ev_command(
        hass,
        _Entry(),
        vehicle_id,
        command="stop_smart_schedule",
        success=True,
    )

    claimed = ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        observed_at=datetime.fromisoformat(command["at"]) - timedelta(seconds=1),
    )

    assert claimed is False
    assert ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id) == (None, None)


def test_new_observation_after_powersync_command_claims_external_ownership():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _set_external_policy(hass, vehicle_id, "yield")
    command = ev_ownership.record_ev_command(
        hass,
        _Entry(),
        vehicle_id,
        command="stop_smart_schedule",
        success=True,
    )

    claimed = ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        session_id="observed-session",
        observed_at=datetime.fromisoformat(command["at"]) + timedelta(seconds=1),
    )

    assert claimed is True
    _lease_id, lease = ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id)
    assert lease["owner"] == "external"
    assert lease["session_id"] == "observed-session"
    assert lease["stop_settling"] is True


def test_override_policy_keeps_only_provisional_stop_settling_lease():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    command = ev_ownership.record_ev_command(
        hass,
        _Entry(),
        vehicle_id,
        command="stop_smart_schedule",
        success=True,
    )
    observed_at = datetime.fromisoformat(command["at"]) + timedelta(seconds=1)

    assert ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        observed_at=observed_at,
    )
    lease = ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id)[1]
    assert lease["stop_settling"] is True

    can_claim, _lease_id, _lease, reason = ev_ownership.can_claim_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        owner_mode="smart_schedule",
    )
    assert can_claim is False
    assert reason == "Awaiting telemetry confirmation of PowerSync stop"

    assert ev_ownership.confirm_powersync_ev_stop(
        hass,
        _Entry(),
        vehicle_id,
        observed_at=observed_at + timedelta(seconds=1),
    )
    assert ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id) == (None, None)


@pytest.mark.parametrize(
    "mode,power,poll_offset,provisional,expected_clear",
    [
        ("connected_finished", 0, 1, True, True),
        ("connected_waiting", "0", 1, True, True),
        ("disconnected", 0, 1, True, True),
        ("connected_finished", 0, -1, True, False),
        ("connected_finished", 0, 0, True, False),
        ("connected_finished", 1000, 1, True, False),
        ("connected_finished", None, 1, True, False),
        ("connected_finished", "invalid", 1, True, False),
        ("connected_finished", float("nan"), 1, True, False),
        ("connected_finished", float("inf"), 1, True, False),
        ("connected_finished", -100, 1, True, False),
        ("unknown", 0, 1, True, False),
        ("charging", 0, 1, True, False),
        ("connected_finished", 0, 1, False, False),
    ],
)
def test_zaptec_poll_reconciles_shared_stop_lease(
    mode, power, poll_offset, provisional, expected_clear,
):
    """A post-stop poll releases the shared guard, never genuine external control."""
    hass = _Hass()
    entry = _Entry()
    vehicle_id = "zaptec_standalone"
    _set_external_policy(hass, vehicle_id, "yield" if not provisional else "override")
    command = ev_ownership.record_ev_command(
        hass, entry, vehicle_id, command="stop_smart_schedule", success=True,
    )
    command_time = datetime.fromisoformat(command["at"])
    assert ev_ownership.ensure_external_ev_ownership(
        hass, entry, vehicle_id, observed_at=command_time + timedelta(seconds=1),
    )
    lease = ev_ownership.get_ev_ownership(hass, entry, vehicle_id)[1]
    if not provisional:
        lease.pop("stop_settling")

    # Execute the real nested poll, including the real ownership helper. A poll
    # may finish after the command even though it began before the command.
    source = (ROOT / "__init__.py").read_text()
    node = next(
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_poll_zaptec_state"
    )
    parsed = {"charger_operation_mode": mode, "total_charge_power_w": power}
    client = SimpleNamespace(
        get_charger_state=AsyncMock(return_value={513: power}),
        parse_charger_state=lambda raw: parsed,
    )
    namespace = {
        "__package__": "power_sync",
        "hass": hass, "entry": entry, "zaptec_client": client,
        "all_opts": {"zaptec_charger_id": "charger-1"},
        "CONF_ZAPTEC_CHARGER_ID": "zaptec_charger_id", "DOMAIN": "power_sync",
        "time": time, "math": math, "timezone": timezone,
        "datetime": SimpleNamespace(
            now=lambda tz: command_time + timedelta(seconds=poll_offset),
        ),
        "_LOGGER": logging.getLogger(__name__),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(ROOT / "__init__.py"), "exec"), namespace)
    asyncio.run(namespace["_poll_zaptec_state"]())

    client.get_charger_state.assert_awaited_once_with("charger-1")
    assert hass.data["power_sync"][entry.entry_id]["zaptec_cached_state"] == parsed
    remaining = ev_ownership.get_ev_ownership(hass, entry, vehicle_id)[1]
    assert (remaining is None) is expected_clear
    if expected_clear:
        assert ev_ownership.can_claim_ev_ownership(
            hass, entry, vehicle_id, owner_mode="price_level",
        )[0] is True
    else:
        assert remaining is lease
    for task in hass.created_tasks:
        task.close()


def test_external_start_after_confirmed_powersync_stop_is_sticky():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _set_external_policy(hass, vehicle_id, "yield")
    command = ev_ownership.record_ev_command(
        hass,
        _Entry(),
        vehicle_id,
        command="stop",
        success=True,
    )
    command_time = datetime.fromisoformat(command["at"])

    assert ev_ownership.confirm_powersync_ev_stop(
        hass,
        _Entry(),
        vehicle_id,
        observed_at=command_time + timedelta(seconds=1),
    ) is True
    assert ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        observed_at=command_time + timedelta(seconds=2),
    ) is True

    _lease_id, lease = ev_ownership.get_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
    )
    assert lease["owner"] == "external"
    assert "stop_settling" not in lease
    assert ev_ownership.confirm_powersync_ev_stop(
        hass,
        _Entry(),
        vehicle_id,
        observed_at=command_time + timedelta(seconds=3),
    ) is False
    assert ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id)[1] is lease


def test_new_external_session_promotes_provisional_stop_lease_to_sticky():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _set_external_policy(hass, vehicle_id, "yield")
    command = ev_ownership.record_ev_command(
        hass,
        _Entry(),
        vehicle_id,
        command="stop",
        success=True,
    )
    command_time = datetime.fromisoformat(command["at"])

    assert ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        session_id="delayed-readback",
        observed_at=command_time + timedelta(seconds=1),
    ) is True
    assert ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        session_id="genuine-external-session",
        observed_at=command_time + timedelta(seconds=2),
    ) is True

    _lease_id, lease = ev_ownership.get_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
    )
    assert lease["session_id"] == "genuine-external-session"
    assert "stop_settling" not in lease
    assert ev_ownership.confirm_powersync_ev_stop(
        hass,
        _Entry(),
        vehicle_id,
        observed_at=command_time + timedelta(seconds=3),
    ) is False


def test_fresh_recovered_powersync_session_blocks_external_claim():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _set_external_policy(hass, vehicle_id, "yield")
    entry = hass.data["power_sync"][_Entry.entry_id]
    entry["ev_recovered_ownership"] = {
        vehicle_id: {"owner": "powersync", "owner_mode": "solar_surplus"}
    }
    entry["ev_recovered_ownership_saved_at"] = datetime.now(timezone.utc).isoformat()

    claimed = ev_ownership.ensure_external_ev_ownership(
        hass,
        _Entry(),
        vehicle_id,
        observed_at=datetime.now(timezone.utc),
    )

    assert claimed is False
    assert ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id) == (None, None)


def test_anonymous_non_tesla_policy_maps_only_the_configured_loadpoint():
    for charger_type, loadpoint, options in (
        ("generic", "generic_ev", {"generic_charger_enabled": True, "generic_charger_switch_entity": "switch.garage"}),
        ("ocpp", "ocpp_garage", {"ocpp_enabled": True, "ocpp_charger_id": "garage"}),
    ):
        hass = _Hass()
        store = _set_external_policy(hass, "_default", "yield")
        profile = store._data["vehicle_charging_configs"][0]
        profile["charger_type"] = charger_type
        entry = _Entry()
        entry.options = options
        assert ev_ownership.get_external_control_policy(hass, entry, loadpoint) == "yield"
        assert ev_ownership.get_external_control_policy(hass, entry, "ocpp_other") == "override"
        assert ev_ownership.get_external_control_policy(hass, entry, "VIN123") == "override"
        store._data["vehicle_charging_configs"].append({"vehicle_id": "other", "charger_type": charger_type})
        assert ev_ownership.get_external_control_policy(hass, entry, loadpoint) == "override"


def test_anonymous_non_tesla_policy_does_not_cross_charger_mapping():
    for charger_type, loadpoint, options, profile_key in (
        ("generic", "generic_ev", {"generic_charger_enabled": True, "generic_charger_switch_entity": "switch.garage"}, "charger_switch_entity"),
        ("ocpp", "ocpp_garage", {"ocpp_enabled": True, "ocpp_charger_id": "garage"}, "ocpp_charger_id"),
    ):
        hass = _Hass()
        store = _set_external_policy(hass, "_default", "yield")
        profile = store._data["vehicle_charging_configs"][0]
        profile.update({"charger_type": charger_type, profile_key: "other"})
        entry = _Entry()
        entry.options = options
        assert ev_ownership.get_external_control_policy(hass, entry, loadpoint) == "override"
        profile.pop(profile_key)
        profile["charger_type"] = "tesla"
        assert ev_ownership.get_external_control_policy(hass, entry, loadpoint) == "override"


def test_command_events_follow_shared_loadpoint_and_confirm_through_profile_alias(monkeypatch):
    from unittest.mock import Mock
    hass, entry = _Hass(), _Entry()
    hass.bus = SimpleNamespace(async_fire=Mock())
    runtime = hass.data["power_sync"][entry.entry_id]
    runtime["automation_store"] = SimpleNamespace(_data={"vehicle_charging_configs": [
        {"vehicle_id": "car-a", "charger_type": "generic", "loadpoint_id": "garage"},
        {"vehicle_id": "car-b", "charger_type": "generic", "loadpoint_id": "garage"},
    ]})
    monkeypatch.setattr(ev_ownership, "_schedule_runtime_save", lambda *a: None)
    ev_ownership.record_ev_command(hass, entry, "car-a", command="stop", success=False)
    assert "garage" in runtime["ev_stop_alerts"]
    # A new stopped sample can clear the warning despite the failed command,
    # without changing ownership or inventing a successful hardware command.
    ev_ownership.observe_recorded_ev_stop(
        hass, entry, "car-b", observed_at=datetime.now(timezone.utc) + timedelta(milliseconds=1),
        charging=False,
    )
    assert runtime["ev_stop_alerts"] == {}
    payloads = [c.args[1] for c in hass.bus.async_fire.call_args_list
                if c.args[0] == "power_sync_ev_command"]
    assert [p["vehicle_id"] for p in payloads] == ["garage", "garage"]
    assert payloads[-1]["physical_confirmation"] is True
    assert payloads[-1]["observed_at"]


def test_fresh_continuing_charge_after_accepted_stop_emits_safety_event(monkeypatch):
    from unittest.mock import Mock
    hass, entry = _Hass(), _Entry()
    hass.bus = SimpleNamespace(async_fire=Mock())
    monkeypatch.setattr(ev_ownership, "_now_iso", lambda: (
        datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat())
    ev_ownership.record_ev_command(hass, entry, "car", command="stop", success=True)
    ev_ownership.observe_recorded_ev_stop(
        hass, entry, "car", observed_at=datetime.now(timezone.utc), charging=True,
    )
    failures = [c.args[1] for c in hass.bus.async_fire.call_args_list
                if c.args[0] == "power_sync_ev_stop_failed"]
    assert len(failures) == 1
    assert failures[0]["physical_confirmation"] is False
    # Failed effect observation must not rewrite transport acknowledgement.
    assert ev_ownership.get_ev_last_commands(hass, entry)["car"]["success"] is True


def test_future_stop_observation_cannot_clear_provisional_lease_or_emit_confirmation():
    from unittest.mock import Mock
    hass, entry = _Hass(), _Entry()
    hass.bus = SimpleNamespace(async_fire=Mock())
    command = ev_ownership.record_ev_command(hass, entry, "car", command="stop", success=True)
    ev_ownership.claim_ev_ownership(
        hass, entry, "car", owner="external", owner_mode="external",
        extra={"stop_settling": True, "stop_command_at": command["at"]},
    )
    assert not ev_ownership.confirm_powersync_ev_stop(
        hass, entry, "car", observed_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    assert ev_ownership.get_ev_ownership(hass, entry, "car")[1]["stop_settling"] is True
    assert not any(c.args[1].get("physical_confirmation") for c in hass.bus.async_fire.call_args_list)

@pytest.mark.parametrize('status,power,offset,external,cleared', [
    ('b1', 0.0, 1, False, True),
    ('b2', 0.02, 1, False, True),
    ('b1', 0.0, -1, False, False),
    ('b1', None, 1, False, False),
    ('b1', float('nan'), 1, False, False),
    ('unknown', 0.0, 1, False, False),
    (None, 0.0, 1, False, False),
    ('c2', 0.0, 1, False, False),
    ('b1', 1.5, 1, False, False),
    ('b1', -1.5, 1, False, False),
    ('b1', 0.0, 1, True, False),
])
def test_sigenergy_stopped_read_releases_only_confirmed_provisional_stop(status, power, offset, external, cleared):
    hass, entry = _Hass(), _Entry()
    command = ev_ownership.record_ev_command(hass, entry, 'sigenergy_charger', command='stop', success=True)
    command_time = datetime.fromisoformat(command['at'])
    ev_ownership.ensure_external_ev_ownership(hass, entry, 'sigenergy_charger', observed_at=command_time + timedelta(seconds=1))
    lease = ev_ownership.get_ev_ownership(hass, entry, 'sigenergy_charger')[1]
    if external:
        lease.pop('stop_settling')
    state = SimpleNamespace(charger_type='evac', status=status, power_kw=power, is_charging=False, is_discharging=False)
    if status is None:
        del state.status
    ev_ownership.observe_sigenergy_ev_stop(hass, entry, state, observed_at=command_time + timedelta(seconds=offset))
    assert (ev_ownership.get_ev_ownership(hass, entry, 'sigenergy_charger')[1] is None) is cleared


def test_sigenergy_load_collection_reconciles_price_to_solar_handoff():
    hass, entry = _Hass(), _Entry()
    command = ev_ownership.record_ev_command(hass, entry, 'sigenergy_charger', command='stop', success=True)
    observed_at = datetime.fromisoformat(command['at']) + timedelta(seconds=1)
    ev_ownership.ensure_external_ev_ownership(hass, entry, 'sigenergy_charger', observed_at=observed_at)
    state = SimpleNamespace(charger_type='evac', status='b1', power_kw=0.0, is_charging=False, is_discharging=False)
    tree = ast.parse((ROOT / '__init__.py').read_text())
    branch = next(n for n in ast.walk(tree) if isinstance(n, ast.If) and ast.unparse(n.test) == 'sigenergy_state is not None')
    namespace = dict(__package__='power_sync', hass=hass, entry=entry, sigenergy_state=state,
                     entry_data=hass.data['power_sync'][entry.entry_id], observed_at=observed_at,
                     observations=[], EvLoadObservation=lambda **kw: kw,
                     EvMeasurementKind=SimpleNamespace(INTEGRATED_CHARGER='integrated'))
    exec(compile(ast.Module(body=[branch], type_ignores=[]), '<sigenergy collection>', 'exec'), namespace)
    assert ev_ownership.get_ev_ownership(hass, entry, 'sigenergy_charger') == (None, None)


def _settling_lease(hass, vehicle_id):
    command = ev_ownership.record_ev_command(
        hass, _Entry(), vehicle_id, command="stop_smart_schedule", success=True,
    )
    observed_at = datetime.fromisoformat(command["at"]) + timedelta(seconds=1)
    assert ev_ownership.ensure_external_ev_ownership(
        hass, _Entry(), vehicle_id, observed_at=observed_at,
    )
    lease = ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id)[1]
    assert lease["stop_settling"] is True
    return lease


@pytest.mark.parametrize("policy", [None, "yield"])
def test_expired_stop_settling_lease_no_longer_blocks_automation(policy):
    """A sleeping car never confirms the Stop; the window must still end."""
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    if policy:
        _set_external_policy(hass, vehicle_id, policy)
    lease = _settling_lease(hass, vehicle_id)
    lease["stop_settling_expires_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    ).isoformat()

    can_claim, lease_id, _lease, reason = ev_ownership.can_claim_ev_ownership(
        hass, _Entry(), vehicle_id, owner_mode="solar_surplus",
    )

    assert (can_claim, lease_id, reason) == (True, None, None)
    assert ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id) == (None, None)


@pytest.mark.parametrize("owner_mode", ["manual", "boost"])
def test_user_commands_override_an_active_stop_settling_lease(owner_mode):
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _settling_lease(hass, vehicle_id)

    can_claim, _lease_id, _lease, _reason = ev_ownership.can_claim_ev_ownership(
        hass, _Entry(), vehicle_id, owner_mode=owner_mode,
    )

    assert can_claim is True
    assert ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id) == (None, None)


def test_active_stop_settling_lease_still_blocks_automation_inside_window():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    _settling_lease(hass, vehicle_id)

    can_claim, _lease_id, _lease, reason = ev_ownership.can_claim_ev_ownership(
        hass, _Entry(), vehicle_id, owner_mode="smart_schedule",
    )

    assert can_claim is False
    assert reason == "Awaiting telemetry confirmation of PowerSync stop"


@pytest.mark.parametrize("bridge_after_stop,released", [(True, True), (False, False), (None, False)])
def test_bridge_stop_reading_ends_the_stop_settling_hold(monkeypatch, bridge_after_stop, released):
    """Live 2026-12-01: after a Boost ended, the car sat idle with 9 kW of spare
    solar for up to 15 minutes waiting to confirm a Stop its BLE bridge had
    already read."""
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    lease = _settling_lease(hass, vehicle_id)
    stop_at = datetime.fromisoformat(lease["stop_command_at"]).timestamp()
    import importlib

    telemetry = importlib.import_module("power_sync.native_rate_telemetry")
    report = None if bridge_after_stop is None else {
        "prefix": "bridge", "charging_state": "stopped",
        "timestamp": stop_at + (5 if bridge_after_stop else -5)}
    monkeypatch.setattr(telemetry, "ble_stop_report", lambda *_args: report)

    can_claim, _lease_id, _lease, reason = ev_ownership.can_claim_ev_ownership(
        hass, _Entry(), vehicle_id, owner_mode="smart_schedule",
    )

    assert can_claim is released
    if not released:
        assert reason == "Awaiting telemetry confirmation of PowerSync stop"


@pytest.mark.parametrize("preconditioning", [True, False])
def test_preconditioning_draw_settles_the_stop(monkeypatch, preconditioning):
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    lease = _settling_lease(hass, vehicle_id)
    stop_at = datetime.fromisoformat(lease["stop_command_at"]).timestamp()
    import importlib

    telemetry = importlib.import_module("power_sync.native_rate_telemetry")
    monkeypatch.setattr(telemetry, "ble_stop_report", lambda *_args: None)
    monkeypatch.setattr(telemetry, "ble_charging_report", lambda *_args: {
        "prefix": "bridge", "charging_state": "charging", "timestamp": stop_at + 120,
        "preconditioning": preconditioning})

    can_claim, *_ = ev_ownership.can_claim_ev_ownership(
        hass, _Entry(), vehicle_id, owner_mode="smart_schedule",
    )

    assert can_claim is True
    last = ev_ownership.get_ev_last_commands(hass, _Entry())[vehicle_id]
    assert last["command"] == ("stop_observed" if preconditioning else "external_policy_override")
    assert bool(last.get("settled_at")) is preconditioning


@pytest.mark.parametrize("offset,released", [(120, True), (30, False), (-5, False)])
def test_bridge_charging_reading_ends_the_stop_settling_hold(monkeypatch, offset, released):
    """A car that keeps charging never reports Stopped, so the hold paused control."""
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    lease = _settling_lease(hass, vehicle_id)
    stop_at = datetime.fromisoformat(lease["stop_command_at"]).timestamp()
    import importlib

    telemetry = importlib.import_module("power_sync.native_rate_telemetry")
    monkeypatch.setattr(telemetry, "ble_stop_report", lambda *_args: None)
    monkeypatch.setattr(telemetry, "ble_charging_report", lambda *_args: {
        "prefix": "bridge", "charging_state": "charging", "timestamp": stop_at + offset})

    can_claim, _lease_id, _lease, reason = ev_ownership.can_claim_ev_ownership(
        hass, _Entry(), vehicle_id, owner_mode="smart_schedule",
    )

    assert can_claim is released
    if not released:
        assert reason == "Awaiting telemetry confirmation of PowerSync stop"


def test_powersync_start_in_progress_is_not_latched_as_external():
    """Live 2026-12-03: Boost tore down the Solar session (a PowerSync stop),
    then the car started from Boost's own start before Boost claimed its lease.
    The latch read that as the car ignoring the stop, claimed it as external
    and revoked the Boost start after the car had already started."""
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    command = ev_ownership.record_ev_command(
        hass, _Entry(), vehicle_id, command="stop_smart_schedule_solar_surplus", success=True,
    )
    hass.data["power_sync"]["entry-1"][ev_ownership.EV_STARTS_IN_PROGRESS_KEY] = {vehicle_id: 1}

    claimed = ev_ownership.ensure_external_ev_ownership(
        hass, _Entry(), vehicle_id, session_id="boost-start",
        observed_at=datetime.fromisoformat(command["at"]) + timedelta(seconds=1),
    )

    assert claimed is False
    assert ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id)[1] is None


def test_finished_start_marker_allows_the_stop_settling_latch_again():
    hass = _Hass()
    vehicle_id = "5YJTEST0000000001"
    command = ev_ownership.record_ev_command(
        hass, _Entry(), vehicle_id, command="stop_smart_schedule", success=True,
    )
    hass.data["power_sync"]["entry-1"][ev_ownership.EV_STARTS_IN_PROGRESS_KEY] = {}
    # A Boost journal restored after a restart may still say start_in_flight
    # with no start running; it must not suppress the latch.
    hass.data["power_sync"]["entry-1"]["ev_boost_sessions"] = {
        vehicle_id: {"start_in_flight": True, "pending_intent": {"start_in_flight": True}}}

    assert ev_ownership.ensure_external_ev_ownership(
        hass, _Entry(), vehicle_id,
        observed_at=datetime.fromisoformat(command["at"]) + timedelta(seconds=1),
    ) is True
    assert ev_ownership.get_ev_ownership(hass, _Entry(), vehicle_id)[1]["stop_settling"] is True
