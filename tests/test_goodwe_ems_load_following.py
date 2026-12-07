"""GoodWe EMS BuyPower 0 W load-following curtailment (direct controller)."""
from __future__ import annotations

import asyncio
import ast
import sys
import types
from pathlib import Path

import pytest

from test_goodwe_battery_controller import _load_goodwe_controller_module


class _Frame:
    def __init__(self, offset: int, values: bytes) -> None:
        self.offset = offset
        self.values = values


class _EmsInverter:
    """Models 47505/47509-47512 with GoodWe's 0x10 multi-register write."""

    serial_number = "GOODWE-TEST"

    def __init__(
        self,
        *,
        ems_mode: int = 1,
        ems_power: int = 16384,
        fallback: int | None = 10,
        accept_writes: bool = True,
    ) -> None:
        self.registers: dict[int, int] = {
            47509: 1,
            47510: 0,
            47511: ems_mode,
            47512: ems_power,
        }
        if fallback is not None:
            self.registers[47505] = fallback
        self.work_mode = 0
        self.accept_writes = accept_writes
        self.frames: list[tuple[int, list[int]]] = []
        self.setting_writes: list[tuple[str, int]] = []

    _NAMES = {
        "grid_export": 47509,
        "grid_export_limit": 47510,
        "ems_mode": 47511,
        "ems_power_limit": 47512,
    }

    async def read_setting(self, setting_id: str) -> int:
        if setting_id == "work_mode":
            return self.work_mode
        if setting_id.startswith("modbus_"):
            register = int(setting_id[7:])
        else:
            register = self._NAMES[setting_id]
        if register not in self.registers:
            raise ValueError(f"illegal address {register}")
        value = self.registers[register]
        # goodwe decodes Integer settings as signed 16-bit.
        return value - 0x10000 if value >= 0x8000 else value

    async def write_setting(self, setting_id: str, value: int) -> None:
        self.setting_writes.append((setting_id, value))
        if self.accept_writes:
            self.registers[self._NAMES[setting_id]] = value

    async def set_grid_export_limit(self, value: int) -> None:
        self.setting_writes.append(("grid_export_limit", value))
        self.registers[47510] = value

    def _write_multi_command(self, offset: int, values: bytes) -> _Frame:
        return _Frame(offset, values)

    async def _read_from_socket(self, frame: _Frame) -> None:
        words = [
            int.from_bytes(frame.values[i : i + 2], "big")
            for i in range(0, len(frame.values), 2)
        ]
        self.frames.append((frame.offset, words))
        if self.accept_writes:
            for index, word in enumerate(words):
                self.registers[frame.offset + index] = word


class _SingleWriteEmsInverter(_EmsInverter):
    """A library build without the private multi-register helpers."""

    _write_multi_command = None  # type: ignore[assignment]


@pytest.fixture
def goodwe_module():
    module, restore_module = _load_goodwe_controller_module()
    try:
        yield module
    finally:
        restore_module()


def _controller(module, inverter, method="ems_load_following"):
    controller = module.GoodWeBatteryController(
        "192.0.2.10", port=502, curtailment_method=method
    )
    controller._inverter = inverter

    async def connect() -> bool:
        return True

    controller.connect = connect
    return controller


def test_curtail_writes_buy_power_zero_in_one_documented_frame(goodwe_module):
    inverter = _EmsInverter()
    controller = _controller(goodwe_module, inverter)

    assert asyncio.run(controller.curtail()) is True

    assert inverter.frames == [(47511, [9, 0])]
    assert inverter.registers[47511] == 9
    assert inverter.registers[47512] == 0
    # The export limiter is not part of this method.
    assert inverter.setting_writes == []
    assert controller.get_grid_export_restore_state() == {
        "method": "ems_load_following",
        "ems_mode": 1,
        "ems_power_limit": 16384,
    }


def test_restore_returns_saved_ems_baseline(goodwe_module):
    inverter = _EmsInverter()
    controller = _controller(goodwe_module, inverter)

    assert asyncio.run(controller.curtail())
    assert asyncio.run(controller.curtail())  # re-apply keeps first baseline
    assert asyncio.run(controller.restore())

    assert inverter.frames[-1] == (47511, [1, 16384])
    assert inverter.registers[47511] == 1
    assert inverter.registers[47512] == 16384
    assert controller.get_grid_export_restore_state() is None
    assert inverter.registers[47509] == 1 and inverter.registers[47510] == 0


@pytest.mark.parametrize("fallback", [2, 3, None])
def test_curtail_refuses_unsafe_or_unreadable_fallback(goodwe_module, fallback):
    inverter = _EmsInverter(fallback=fallback)
    controller = _controller(goodwe_module, inverter)

    assert asyncio.run(controller.curtail()) is False
    assert inverter.frames == []
    assert controller.get_grid_export_restore_state() is None


def test_curtail_reports_unconfirmed_readback(goodwe_module):
    inverter = _EmsInverter(accept_writes=False)
    controller = _controller(goodwe_module, inverter)

    assert asyncio.run(controller.curtail()) is False
    assert inverter.frames == [(47511, [9, 0])]


@pytest.mark.parametrize("baseline_mode,baseline_power", [(0, 0), (9, 0), (255, 0)])
def test_unset_stopped_or_leftover_hold_baseline_restores_self_use(
    goodwe_module, baseline_mode, baseline_power
):
    inverter = _EmsInverter(ems_mode=baseline_mode, ems_power=baseline_power)
    controller = _controller(goodwe_module, inverter)

    assert asyncio.run(controller.curtail())
    assert asyncio.run(controller.restore())

    assert inverter.registers[47511] == 1


def test_restore_does_not_overwrite_a_foreign_ems_command(goodwe_module):
    inverter = _EmsInverter()
    controller = _controller(goodwe_module, inverter)
    assert asyncio.run(controller.curtail())

    # SEMS / an EMS entity command / a force mode replaced the hold.
    inverter.registers[47511] = 11
    inverter.registers[47512] = 3000

    assert asyncio.run(controller.restore()) is True
    assert inverter.frames == [(47511, [9, 0])]
    assert inverter.registers[47511] == 11
    assert controller.get_grid_export_restore_state() is None


def test_restart_snapshot_restores_ems_even_if_method_was_switched_back(goodwe_module):
    first = _EmsInverter(ems_power=2500)
    owner = _controller(goodwe_module, first)
    assert asyncio.run(owner.curtail())
    snapshot = owner.get_grid_export_restore_state()

    restarted = _controller(goodwe_module, first, method="export_limit")
    assert restarted.restore_grid_export_restore_state(snapshot)
    assert restarted.uses_ems_load_following is True
    assert asyncio.run(restarted.restore())

    assert first.registers[47511] == 1
    assert first.registers[47512] == 2500
    assert first.setting_writes == []
    assert restarted.uses_ems_load_following is False


def test_legacy_export_limit_snapshot_still_restores_export_limit(goodwe_module):
    inverter = _EmsInverter()
    controller = _controller(goodwe_module, inverter)
    assert controller.restore_grid_export_restore_state(
        {"grid_export": 0, "grid_export_limit": 5000}
    )
    assert controller.uses_ems_load_following is False
    assert asyncio.run(controller.restore())
    assert ("grid_export", 0) in inverter.setting_writes
    assert inverter.frames == []


def test_single_register_fallback_writes_set_point_before_mode(goodwe_module):
    inverter = _SingleWriteEmsInverter()
    controller = _controller(goodwe_module, inverter)

    assert asyncio.run(controller.curtail())
    assert inverter.setting_writes == [("ems_power_limit", 0), ("ems_mode", 9)]


def test_force_charge_releases_load_following_hold_first(goodwe_module):
    inverter = _EmsInverter()
    controller = _controller(goodwe_module, inverter)
    assert asyncio.run(controller.curtail())

    calls: list[str] = []

    async def apply(mode, **kwargs):
        calls.append(f"mode={int(mode)} ems={inverter.registers[47511]}")
        return True

    controller._apply_operation_mode = apply
    fake_goodwe = types.ModuleType("goodwe")

    class _OperationMode:
        ECO_CHARGE = 98
        ECO_DISCHARGE = 99

    fake_goodwe.OperationMode = _OperationMode
    saved = sys.modules.get("goodwe")
    sys.modules["goodwe"] = fake_goodwe
    try:
        assert asyncio.run(controller.force_charge())
    finally:
        if saved is None:
            sys.modules.pop("goodwe", None)
        else:
            sys.modules["goodwe"] = saved

    assert calls == ["mode=98 ems=1"]
    assert controller.get_grid_export_restore_state() is None


def test_default_method_keeps_existing_export_limit_path(goodwe_module):
    inverter = _EmsInverter()
    controller = goodwe_module.GoodWeBatteryController("192.0.2.10")
    controller._inverter = inverter

    async def connect() -> bool:
        return True

    controller.connect = connect
    assert controller.uses_ems_load_following is False
    assert asyncio.run(controller.curtail())
    assert inverter.frames == []
    assert ("grid_export", 1) in inverter.setting_writes


def test_unknown_method_falls_back_to_export_limit(goodwe_module):
    controller = goodwe_module.GoodWeBatteryController(
        "192.0.2.10", curtailment_method="off_grid"
    )
    assert controller.curtailment_method == "export_limit"


class _HoldStore:
    data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


@pytest.fixture
def battery_hold_module(goodwe_module, monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "goodwe",
        types.SimpleNamespace(
            OperationMode=types.SimpleNamespace(GENERAL=0, ECO=3, ECO_CHARGE=98, ECO_DISCHARGE=99)
        ),
    )
    return goodwe_module


@pytest.fixture
def direct_hold_controller(battery_hold_module):
    path = Path(__file__).parents[1] / "custom_components/power_sync/coordinator.py"
    cls = next(
        node for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.ClassDef) and node.name == "GoodWeEnergyCoordinator"
    )
    members = [
        node for node in cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in {"set_backup_mode", "restore_normal", "direct_battery_hold_pending"}
    ]
    stub = ast.ClassDef(
        name="Coordinator", bases=[], keywords=[], body=members, decorator_list=[],
    )
    namespace = {"DOMAIN": "power_sync"}
    tree = ast.fix_missing_locations(ast.Module(body=[stub], type_ignores=[]))
    exec(compile(tree, str(path), "exec"), namespace)
    inverter = _EmsInverter()
    coordinator = namespace["Coordinator"]()
    coordinator._controller = _controller(battery_hold_module, inverter)
    coordinator._connected = True
    coordinator._ems_prefix = None
    coordinator._entry_id = "entry"
    coordinator.hass = types.SimpleNamespace(data={})
    coordinator._native_control_allowed = lambda operation: True
    return coordinator, inverter


@pytest.mark.parametrize("port", [8899, 502])
def test_battery_hold_restores_normal_with_readback(battery_hold_module, port):
    inverter = _EmsInverter()
    controller = battery_hold_module.GoodWeBatteryController("192.0.2.10", port=port)
    controller._inverter = inverter

    async def run():
        assert await controller.set_backup_mode() is True
        assert inverter.registers[47511] == 6
        assert inverter.registers[47512] == 16384
        assert await controller.restore_normal() is True

    asyncio.run(run())
    assert inverter.frames == [(47511, [6, 16384]), (47511, [1, 16384])]
    assert inverter.registers[47511] == 1
    assert inverter.work_mode == 0
    assert inverter.setting_writes == []


@pytest.mark.parametrize("fallback", [2, 3, None])
def test_battery_hold_refuses_unsupported_fallback(battery_hold_module, fallback):
    inverter = _EmsInverter(fallback=fallback)
    controller = _controller(battery_hold_module, inverter)

    assert asyncio.run(controller.set_backup_mode()) is False
    assert inverter.frames == []


def test_battery_hold_preserves_restore_after_rejected_write_and_restart(battery_hold_module):
    inverter = _EmsInverter()
    store = _HoldStore()

    def new_controller():
        controller = battery_hold_module.GoodWeBatteryController(
            "192.0.2.10", battery_hold_store=store,
        )
        controller._inverter = inverter
        return controller

    async def run():
        controller = new_controller()
        assert await controller.set_backup_mode()
        inverter.accept_writes = False
        assert await controller.restore_normal() is False
        assert inverter.registers[47511] == 6
        assert store.data
        # A new coordinator can still prove the Auto write and retire the hold.
        inverter.accept_writes = True
        assert await new_controller().recover_interrupted_battery_hold()
        assert inverter.registers[47511] == 1
        assert not store.data

    asyncio.run(run())


def test_battery_hold_does_not_claim_external_conserve(battery_hold_module):
    inverter = _EmsInverter(ems_mode=6)
    controller = _controller(battery_hold_module, inverter)

    async def run():
        assert not await controller.set_backup_mode()
        assert await controller.recover_interrupted_battery_hold()
        assert inverter.frames == []

    asyncio.run(run())


def test_interrupted_hold_on_another_inverter_is_left_alone(battery_hold_module):
    inverter = _EmsInverter(ems_mode=6)
    store = _HoldStore()
    store.data = {"serial": "PREVIOUS-INVERTER"}
    controller = battery_hold_module.GoodWeBatteryController(
        "192.0.2.10", battery_hold_store=store,
    )
    controller._inverter = inverter

    assert asyncio.run(controller.recover_interrupted_battery_hold())
    assert inverter.frames == []


def test_battery_hold_and_load_following_do_not_replace_each_other(battery_hold_module):
    inverter = _EmsInverter()
    controller = _controller(battery_hold_module, inverter)

    async def run():
        assert await controller.set_backup_mode()
        assert not await controller.curtail()
        assert inverter.registers[47511] == 6
        assert await controller.restore_normal()
        assert await controller.curtail()
        assert not await controller.set_backup_mode()
        assert inverter.registers[47511] == 9
        assert await controller.restore()
        assert inverter.registers[47511] == 1

    asyncio.run(run())


@pytest.mark.parametrize("method", ["force_charge", "force_discharge"])
def test_force_dispatch_releases_battery_hold_first(battery_hold_module, method):
    inverter = _EmsInverter()
    controller = _controller(battery_hold_module, inverter)
    work_mode_writes = []

    async def apply_operation_mode(mode, **kwargs):
        work_mode_writes.append(mode)
        assert inverter.registers[47511] == 1
        return True

    controller._apply_operation_mode = apply_operation_mode

    async def run():
        assert await controller.set_backup_mode()
        inverter.accept_writes = False
        assert not await getattr(controller, method)()
        assert work_mode_writes == []
        inverter.accept_writes = True
        assert await getattr(controller, method)()
        assert work_mode_writes == [98 if method == "force_charge" else 99]

    asyncio.run(run())
