from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


def _load_goodwe_controller_module():
    saved = {
        name: sys.modules.get(name)
        for name in (
            "power_sync",
            "power_sync.inverters",
            "power_sync.inverters.goodwe_battery",
        )
    }

    power_sync = types.ModuleType("power_sync")
    power_sync.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = power_sync

    inverters = types.ModuleType("power_sync.inverters")
    inverters.__path__ = [str(COMPONENT_ROOT / "inverters")]
    sys.modules["power_sync.inverters"] = inverters
    sys.modules.pop("power_sync.inverters.goodwe_battery", None)

    module = importlib.import_module("power_sync.inverters.goodwe_battery")

    def restore() -> None:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    return module, restore


class _FakeGoodWeInverter:
    def __init__(self) -> None:
        self.export_limits: list[int] = []
        self.settings: dict[str, int] = {
            "grid_export": 0,
            "grid_export_limit": 5000,
        }
        self.setting_writes: list[tuple[str, int]] = []

    async def set_grid_export_limit(self, value: int) -> None:
        if value > 65535:
            raise OverflowError("int too big to convert")
        self.export_limits.append(value)
        self.settings["grid_export_limit"] = value

    async def read_setting(self, setting_id: str) -> int:
        return self.settings[setting_id]

    async def write_setting(self, setting_id: str, value: int) -> None:
        self.setting_writes.append((setting_id, value))
        self.settings[setting_id] = value


class _NoOpGoodWeInverter(_FakeGoodWeInverter):
    """Acknowledges writes without changing the registers."""

    async def set_grid_export_limit(self, value: int) -> None:
        self.export_limits.append(value)

    async def write_setting(self, setting_id: str, value: int) -> None:
        self.setting_writes.append((setting_id, value))


class _DisabledLimitNormalizingGoodWeInverter(_FakeGoodWeInverter):
    """Reports 0W for the inactive limit while grid export is disabled."""

    async def read_setting(self, setting_id: str) -> int:
        if setting_id == "grid_export_limit" and self.settings["grid_export"] == 0:
            return 0
        return await super().read_setting(setting_id)


class _RetainedZeroExportLimitGoodWeInverter(_FakeGoodWeInverter):
    """Reports a still-enabled 0W limiter regardless of release writes."""

    async def read_setting(self, setting_id: str) -> int:
        if setting_id == "grid_export":
            return 1
        if setting_id == "grid_export_limit":
            return 0
        return await super().read_setting(setting_id)


def test_runtime_data_distinguishes_missing_battery_readings_from_zero():
    module, restore_module = _load_goodwe_controller_module()
    try:
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = types.SimpleNamespace(
            model_name="synthetic", serial_number="synthetic", rated_power=5000,
            read_runtime_data=AsyncMock(side_effect=[{}, {"battery_soc": 0, "pbattery1": 0}]),
        )
        missing = asyncio.run(controller.get_runtime_data())
        measured = asyncio.run(controller.get_runtime_data())

        for data in (missing, measured):
            assert data["battery_level"] == 0
            assert data["battery_power"] == 0
        assert missing["telemetry_observed_at"] == {
            "battery_level": None,
            "battery_power": None,
        }
        observed = measured["telemetry_observed_at"]
        assert observed["battery_level"] == observed["battery_power"]
        assert observed["battery_level"].utcoffset() is not None
    finally:
        restore_module()


def test_restore_uses_goodwe_export_limit_register_maximum():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _FakeGoodWeInverter()
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = inverter

        async def connect() -> bool:
            return True

        controller.connect = connect

        assert asyncio.run(controller.restore())
        assert inverter.export_limits == [65535]
        assert inverter.setting_writes == [("grid_export", 0)]
    finally:
        restore_module()


def test_set_grid_export_limit_clamps_to_goodwe_register_range():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _FakeGoodWeInverter()
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = inverter

        assert asyncio.run(controller.set_grid_export_limit(99999))
        assert inverter.export_limits == [65535]
    finally:
        restore_module()


def test_curtail_enables_goodwe_export_limit_before_setting_zero():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _FakeGoodWeInverter()
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = inverter

        async def connect() -> bool:
            return True

        controller.connect = connect

        assert asyncio.run(controller.curtail())
        assert inverter.setting_writes == [("grid_export", 1)]
        assert inverter.export_limits == [0]
        assert controller._saved_grid_export_enabled == 0
        assert controller._saved_grid_export_limit == 5000
    finally:
        restore_module()


def test_restore_returns_goodwe_export_limit_to_saved_state():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _FakeGoodWeInverter()
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = inverter

        async def connect() -> bool:
            return True

        controller.connect = connect

        assert asyncio.run(controller.curtail())
        assert asyncio.run(controller.restore())
        assert inverter.export_limits == [0, 5000]
        assert inverter.setting_writes == [("grid_export", 1), ("grid_export", 0)]
        assert controller._saved_grid_export_enabled is None
        assert controller._saved_grid_export_limit is None
        assert controller._grid_export_state_saved is False
    finally:
        restore_module()


def test_restore_for_export_command_does_not_keep_saved_zero_export_limit():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _FakeGoodWeInverter()
        inverter.settings["grid_export"] = 1
        inverter.settings["grid_export_limit"] = 0
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = inverter

        async def connect() -> bool:
            return True

        controller.connect = connect

        assert asyncio.run(controller.curtail())
        assert asyncio.run(controller.restore(allow_zero_export_limit=False))
        assert inverter.export_limits == [0, 65535]
        assert inverter.setting_writes == [("grid_export", 1), ("grid_export", 0)]
        assert controller._saved_grid_export_enabled is None
        assert controller._saved_grid_export_limit is None
        assert controller._grid_export_state_saved is False
    finally:
        restore_module()


def test_restore_for_export_accepts_disabled_zero_limit_normalization():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _DisabledLimitNormalizingGoodWeInverter()
        inverter.settings["grid_export"] = 1
        inverter.settings["grid_export_limit"] = 0
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = inverter

        async def connect() -> bool:
            return True

        controller.connect = connect

        assert asyncio.run(controller.curtail())
        assert asyncio.run(controller.restore(allow_zero_export_limit=False))
        assert inverter.export_limits == [0, 65535]
        assert inverter.setting_writes == [("grid_export", 1), ("grid_export", 0)]
        assert controller.get_grid_export_restore_state() is None
    finally:
        restore_module()


def test_restore_for_export_rejects_retained_enabled_zero_limit():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _RetainedZeroExportLimitGoodWeInverter()
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = inverter

        async def connect() -> bool:
            return True

        controller.connect = connect

        assert asyncio.run(controller.curtail())
        assert not asyncio.run(controller.restore(allow_zero_export_limit=False))
        assert controller.get_grid_export_restore_state() == {
            "grid_export": 1,
            "grid_export_limit": 0,
        }
    finally:
        restore_module()


def test_curtail_requires_goodwe_register_readback_before_success():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _NoOpGoodWeInverter()
        controller = module.GoodWeBatteryController("192.0.2.10")
        controller._inverter = inverter

        async def connect() -> bool:
            return True

        controller.connect = connect

        assert not asyncio.run(controller.curtail())
        assert controller.get_grid_export_restore_state() == {
            "grid_export": 0,
            "grid_export_limit": 5000,
        }
    finally:
        restore_module()


def test_restart_snapshot_prevents_recapturing_zero_export_as_user_baseline():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _FakeGoodWeInverter()
        first = module.GoodWeBatteryController("192.0.2.10")
        first._inverter = inverter
        second = module.GoodWeBatteryController("192.0.2.10")
        second._inverter = inverter

        async def connect() -> bool:
            return True

        first.connect = connect
        second.connect = connect

        assert asyncio.run(first.curtail())
        assert second.restore_grid_export_restore_state(
            first.get_grid_export_restore_state()
        )
        assert asyncio.run(second.curtail())
        assert asyncio.run(second.restore())
        assert inverter.settings == {"grid_export": 0, "grid_export_limit": 5000}
    finally:
        restore_module()


class _LibraryLikeModeInverter:
    """Mimics goodwe 0.4.10 ET settings handling for ``work_mode``.

    The library pops a setting from ``_settings`` when a read is rejected
    with ILLEGAL DATA ADDRESS; later writes of that id then raise
    ``Unknown setting``.
    """

    def __init__(self) -> None:
        self._settings: dict[str, object] = {"work_mode": object()}
        self.work_mode = 1
        self.reject_next_reads = 0
        self.mode_writes: list[int] = []

    async def read_setting(self, setting_id: str) -> int:
        if setting_id not in self._settings:
            raise ValueError(f'Unknown setting "{setting_id}"')
        if self.reject_next_reads:
            self.reject_next_reads -= 1
            self._settings.pop(setting_id, None)
            raise ValueError(f'Unknown sensor/setting "{setting_id}"')
        return self.work_mode

    async def write_setting(self, setting_id: str, value: int) -> None:
        if setting_id not in self._settings:
            raise ValueError(f'Unknown setting "{setting_id}"')
        self.mode_writes.append(int(value))
        self.work_mode = int(value)

    async def set_operation_mode(self, mode, **_kwargs) -> None:
        await self.write_setting("work_mode", int(mode))


def test_transient_work_mode_readback_rejection_does_not_disable_mode_writes():
    """Ticket 477: one rejected verification read must not break later writes."""
    import enum

    module, restore_module = _load_goodwe_controller_module()
    saved_goodwe = sys.modules.get("goodwe")
    goodwe_stub = types.ModuleType("goodwe")

    class OperationMode(enum.IntEnum):
        GENERAL = 0
        ECO_CHARGE = 98
        ECO_DISCHARGE = 99

    goodwe_stub.OperationMode = OperationMode
    sys.modules["goodwe"] = goodwe_stub
    try:
        controller = module.GoodWeBatteryController("192.0.2.10", port=8899)
        inverter = _LibraryLikeModeInverter()
        controller._inverter = inverter

        # Startup: the write lands but the read-back is rejected once.
        inverter.reject_next_reads = 1
        assert asyncio.run(controller.restore_normal()) is True
        assert "work_mode" in inverter._settings

        # Later restores still reach the inverter and verify.
        inverter.work_mode = 3
        assert asyncio.run(controller.restore_normal()) is True
        assert inverter.mode_writes == [0, 0]
        assert inverter.work_mode == 0
    finally:
        if saved_goodwe is None:
            sys.modules.pop("goodwe", None)
        else:
            sys.modules["goodwe"] = saved_goodwe
        restore_module()


def test_definition_preserving_read_keeps_ems_setting_after_rejection():
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _LibraryLikeModeInverter()
        inverter._settings["ems_mode"] = object()
        inverter.reject_next_reads = 1
        controller = module.GoodWeBatteryController("192.0.2.10", port=8899)
        controller._inverter = inverter

        assert asyncio.run(controller._read_ems_setting("ems_mode")) is None
        assert "ems_mode" in inverter._settings
    finally:
        restore_module()


def test_rejected_eco_mode_read_inside_mode_write_keeps_definition():
    """The library's ECO path reads eco_mode_1 itself; keep it on rejection."""
    module, restore_module = _load_goodwe_controller_module()
    try:
        inverter = _LibraryLikeModeInverter()
        inverter._settings["eco_mode_1"] = object()

        async def eco_write(mode, **_kwargs):
            # Library behaviour: rejected internal read pops the definition.
            inverter._settings.pop("eco_mode_1", None)
            raise ValueError('Unknown setting "eco_mode_1"')

        inverter.set_operation_mode = eco_write
        try:
            asyncio.run(
                module._set_operation_mode_keeping_definitions(inverter, 98)
            )
        except ValueError:
            pass
        assert "eco_mode_1" in inverter._settings
        assert "work_mode" in inverter._settings
    finally:
        restore_module()
