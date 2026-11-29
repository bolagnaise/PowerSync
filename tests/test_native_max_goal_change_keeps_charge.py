"""A battery-goal change must not end an active Native Max charge.

The session monitor re-checks licence and policy for the life of the charge.
It was created inside the optimizer dispatch, so it inherited that plan's
economic-mode revision fence; changing the goal then read as licence loss and
the monitor restored normal operation mid-charge.
"""
import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import load_power_sync_submodule

native = load_power_sync_submodule("powerwall_local.native_max_charge")
guard = load_power_sync_submodule("licensing.guard")

_spec = importlib.util.spec_from_file_location(
    "native_max_lifetime_fixtures",
    Path(__file__).with_name("test_powerwall_native_max_charge.py"),
)
_fixtures = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fixtures)


class LicensedAdapter(_fixtures.Adapter):
    """Authority mirrors the integration's optimizer-call licence check."""

    hass = SimpleNamespace(data={})

    def authority(self):
        return self.permitted and guard.service_allowed(
            self.hass, {"source": "optimizer"}, "handle_force_charge"
        ) is True

    async def guard(self, **_kwargs):
        return self.policy and self.authority()


class Optimizer:
    def __init__(self, session):
        self.session = session
        self._economic_mode_revision = 0

    @guard.optimizer_plan_dispatch
    async def dispatch_charge(self):
        return await self.session.start(120)

    def change_battery_goal(self):
        self._economic_mode_revision += 1


def _setup():
    store = _fixtures.Store()
    adapter = LicensedAdapter(store)
    clock = SimpleNamespace(now=1000.0)
    session = native.NativeMaxChargeSession(
        adapter, store, clock=lambda: clock.now, monotonic=lambda: clock.now, interval=0.01
    )
    return session, adapter, Optimizer(session)


@pytest.mark.asyncio
async def test_battery_goal_change_keeps_active_native_charge():
    session, adapter, optimizer = _setup()
    await optimizer.dispatch_charge()
    assert session.pending and adapter.events.count("apply_tariff") == 1

    optimizer.change_battery_goal()
    await asyncio.sleep(0.1)  # several monitor intervals

    assert session.pending
    assert "restore" not in adapter.events
    await session.stop()
    assert adapter.events.count("restore") == 1


@pytest.mark.asyncio
async def test_monitor_still_restores_on_real_policy_loss_after_goal_change():
    session, adapter, optimizer = _setup()
    await optimizer.dispatch_charge()
    optimizer.change_battery_goal()
    adapter.policy = adapter.permitted = False
    for _ in range(50):
        if not session.pending:
            break
        await asyncio.sleep(0.01)
    assert not session.pending and adapter.events.count("restore") == 1
    await session.stop()


@pytest.mark.asyncio
async def test_superseded_dispatch_still_cannot_start_a_charge():
    session, adapter, optimizer = _setup()

    async def stale():
        optimizer.change_battery_goal()
        return await session.start(120)

    with pytest.raises(native.NativeMaxChargeError):
        await guard.optimizer_plan_dispatch(lambda self: stale())(optimizer)
    assert not session.pending
    assert "apply_tariff" not in adapter.events
    await session.stop()
