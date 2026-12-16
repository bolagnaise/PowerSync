"""Ticket 236: a cleared Tesla force must not leave an optimizer lease armed.

The optimizer's private discharge lease kept its 9 PM hardware expiry after a
manual force/revoke cleared the shared service state, so later cycles only
extended the timer while the Powerwall was no longer exporting.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from test_battery_export_allowed_slots import opt_module as _opt_module_fixture

opt_module = _opt_module_fixture


def _coordinator(opt_module, *, battery_system, shared):
    coordinator = object.__new__(opt_module.OptimizationCoordinator)
    coordinator.battery_system = battery_system
    coordinator._force_state_getter = lambda: dict(shared)
    coordinator._optimizer_force_state = {"active": False}
    future = datetime.now(timezone.utc) + timedelta(minutes=40)
    coordinator._optimizer_force_state = {
        "active": True,
        "type": "discharge",
        "expires_at": future,
        "hardware_expires_at": future,
        "power_w": 20000,
        "grid_export_limit_w": None,
        "started_at": datetime.now(timezone.utc) - timedelta(minutes=30),
        "source": "optimizer",
        "scope": "optimizer",
    }
    return coordinator


@pytest.mark.parametrize("force_type", ["discharge", "charge"])
def test_tesla_lease_is_retired_when_service_force_was_cleared(opt_module, force_type):
    coordinator = _coordinator(opt_module, battery_system="tesla", shared={"active": False})
    coordinator._optimizer_force_state["type"] = force_type

    assert coordinator._get_active_force_state() == {"active": False}
    # The stale lease is gone, so the next cycle re-issues instead of extending.
    assert coordinator._optimizer_force_state["active"] is False
    assert coordinator._get_active_force_state() == {"active": False}


def test_tesla_lease_survives_while_service_force_is_confirmed(opt_module):
    shared = {"active": True, "type": "discharge", "source": "optimizer",
              "commitment_eligible": True}
    coordinator = _coordinator(opt_module, battery_system="tesla", shared=shared)

    state = coordinator._get_active_force_state()
    assert state["active"] is True and state["scope"] == "optimizer"


def test_non_tesla_private_lease_keeps_existing_behaviour(opt_module):
    coordinator = _coordinator(opt_module, battery_system="sigenergy", shared={"active": False})

    state = coordinator._get_active_force_state()
    assert state["active"] is True and state["scope"] == "optimizer"
