"""Regression tests for configuration recovery after a failed setup."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest


COMPONENT_ROOT = (
    Path(__file__).resolve().parent.parent / "custom_components" / "power_sync"
)


def _load_monitoring_module():
    names = ("power_sync", "power_sync.const", "power_sync.monitoring")
    saved = {name: sys.modules.get(name) for name in names}

    power_sync = types.ModuleType("power_sync")
    power_sync.__path__ = [str(COMPONENT_ROOT)]
    const = types.ModuleType("power_sync.const")
    const.DOMAIN = "power_sync"
    const.SERVICE_RESTORE_NORMAL = "restore_normal"
    const.CONF_MONITORING_MODE = "monitoring_mode"
    sys.modules["power_sync"] = power_sync
    sys.modules["power_sync.const"] = const
    sys.modules.pop("power_sync.monitoring", None)
    module = importlib.import_module("power_sync.monitoring")

    def restore() -> None:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous

    return module, restore


def test_monitoring_handoff_allows_failed_entry_configuration_recovery():
    """A failed setup has no service or live control state to clean up."""
    monitoring, restore_module = _load_monitoring_module()
    try:
        execute_lock = asyncio.Lock()

        async def async_call(*args, **kwargs):
            raise AssertionError("missing service must not be called")

        hass = SimpleNamespace(
            data={
                "power_sync": {
                    "entry-1": {
                        "optimization_coordinator": SimpleNamespace(
                            _execute_lock=execute_lock,
                            _pre_idle_backup_reserve=None,
                        )
                    }
                }
            },
            services=SimpleNamespace(
                has_service=lambda domain, service: False,
                async_call=async_call,
            ),
        )

        asyncio.run(
            monitoring.async_prepare_monitoring_handoff(
                hass,
                SimpleNamespace(entry_id="entry-1"),
            )
        )
        assert execute_lock.locked() is False
    finally:
        restore_module()


def test_monitoring_handoff_enables_with_pending_cleanup_when_service_missing():
    """Monitoring is never refused; unconfirmed cleanup is recorded for retry."""
    monitoring, restore_module = _load_monitoring_module()
    try:
        data = {"force_charge_state": {"active": True}}
        hass = SimpleNamespace(
            data={"power_sync": {"entry-1": data}},
            services=SimpleNamespace(
                has_service=lambda domain, service: False,
                async_call=lambda *args, **kwargs: None,
            ),
        )
        asyncio.run(
            monitoring.async_prepare_monitoring_handoff(
                hass, SimpleNamespace(entry_id="entry-1")
            )
        )
        assert data["force_charge_state"]["active"] is True
        assert "control state still requires cleanup" in " ".join(
            data["monitoring_restore_pending"]
        )
    finally:
        restore_module()


def test_monitoring_handoff_retains_unconfirmed_solplanet_meter_restore():
    monitoring, restore_module = _load_monitoring_module()
    try:
        calls = []

        async def restore_meter():
            calls.append("restore")
            return False

        data = {"restore_solplanet_curtailment": restore_meter}
        hass = SimpleNamespace(
            data={"power_sync": {"entry-1": data}},
            services=SimpleNamespace(has_service=lambda domain, service: False),
        )
        asyncio.run(monitoring.async_prepare_monitoring_handoff(
            hass, SimpleNamespace(entry_id="entry-1")
        ))
        assert calls == ["restore"]
        assert "Solplanet meter restore is pending" in data["monitoring_restore_pending"]
    finally:
        restore_module()


def _restore_runtime(monitoring, outcomes):
    """A Tesla-like entry whose restore_normal fails until outcomes run out."""
    data = {"force_charge_state": {"active": True}}
    calls = []

    async def async_call(domain, service, payload, **kwargs):
        calls.append((service, dict(payload)))
        outcome = outcomes.pop(0) if outcomes else True
        if outcome is not True:
            raise RuntimeError("Native Max restore was not confirmed")
        data["force_charge_state"]["active"] = False

    entry = SimpleNamespace(entry_id="entry-1", options={}, data={})
    hass = SimpleNamespace(
        data={"power_sync": {"entry-1": data}},
        services=SimpleNamespace(
            has_service=lambda domain, service: True, async_call=async_call
        ),
    )
    return hass, entry, data, calls


def test_unconfirmed_restore_still_enables_monitoring_and_retries_until_restored(
    monkeypatch,
):
    """Ticket #224: an unreachable gateway must not keep PowerSync in control."""
    monitoring, restore_module = _load_monitoring_module()
    try:
        monkeypatch.setattr(monitoring, "_RETRY_DELAYS_S", (0,))
        hass, entry, data, calls = _restore_runtime(monitoring, [False, False])

        async def run():
            await monitoring.async_prepare_monitoring_handoff(hass, entry)
            assert data["monitoring_restore_pending"]
            entry.options = {"monitoring_mode": True}  # caller persists it
            monitoring.finish_monitoring_handoff(hass, entry)
            task = data["_monitoring_restore_retry_task"]
            await asyncio.wait_for(task, 5)

        asyncio.run(run())
        assert len(calls) == 3
        for service, payload in calls:
            assert service == "restore_normal"
            assert payload["source"] == "manual"
            assert payload["_allow_monitoring_restore"] is True
        assert data["force_charge_state"]["active"] is False
        assert "monitoring_restore_pending" not in data
        assert "_monitoring_handoff_active" not in data
    finally:
        restore_module()


def test_restore_retry_stops_when_monitoring_is_turned_off(monkeypatch):
    """Normal control owns remaining cleanup once monitoring is disabled."""
    monitoring, restore_module = _load_monitoring_module()
    try:
        monkeypatch.setattr(monitoring, "_RETRY_DELAYS_S", (0,))
        hass, entry, data, calls = _restore_runtime(monitoring, [False] * 10)

        async def run():
            await monitoring.async_prepare_monitoring_handoff(hass, entry)
            entry.options = {"monitoring_mode": True}
            monitoring.finish_monitoring_handoff(hass, entry)
            entry.options = {"monitoring_mode": False}
            await asyncio.wait_for(data["_monitoring_restore_retry_task"], 5)

        asyncio.run(run())
        assert len(calls) == 1
        assert "monitoring_restore_pending" not in data
    finally:
        restore_module()


def test_no_retry_when_monitoring_was_not_persisted(monkeypatch):
    monitoring, restore_module = _load_monitoring_module()
    try:
        hass, entry, data, calls = _restore_runtime(monitoring, [False])

        async def run():
            await monitoring.async_prepare_monitoring_handoff(hass, entry)
            monitoring.finish_monitoring_handoff(hass, entry)

        asyncio.run(run())
        assert "_monitoring_restore_retry_task" not in data
    finally:
        restore_module()
