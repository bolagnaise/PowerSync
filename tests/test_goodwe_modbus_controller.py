from __future__ import annotations

import asyncio
import importlib
import sys
import types
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"


def _load_goodwe_module():
    saved = {
        name: sys.modules.get(name)
        for name in (
            "pymodbus",
            "pymodbus.client",
            "pymodbus.exceptions",
            "power_sync",
            "power_sync.inverters",
            "power_sync.inverters.goodwe",
        )
    }

    pymodbus = types.ModuleType("pymodbus")
    pymodbus.__version__ = "3.9.0"
    pymodbus_client = types.ModuleType("pymodbus.client")
    pymodbus_exceptions = types.ModuleType("pymodbus.exceptions")

    class _AsyncModbusTcpClient:
        def __init__(self, *_args, **_kwargs) -> None:
            self.connected = False

        async def connect(self) -> bool:
            self.connected = True
            return True

        def close(self) -> None:
            self.connected = False

        async def read_holding_registers(self, **_kwargs):
            return _FakeResult()

        async def write_register(self, **_kwargs):
            return _FakeResult()

    pymodbus_client.AsyncModbusTcpClient = _AsyncModbusTcpClient
    pymodbus_exceptions.ModbusException = type("ModbusException", (Exception,), {})

    sys.modules["pymodbus"] = pymodbus
    sys.modules["pymodbus.client"] = pymodbus_client
    sys.modules["pymodbus.exceptions"] = pymodbus_exceptions

    power_sync = types.ModuleType("power_sync")
    power_sync.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = power_sync

    inverters = types.ModuleType("power_sync.inverters")
    inverters.__path__ = [str(COMPONENT_ROOT / "inverters")]
    sys.modules["power_sync.inverters"] = inverters
    sys.modules.pop("power_sync.inverters.goodwe", None)

    module = importlib.import_module("power_sync.inverters.goodwe")

    def restore() -> None:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    return module, restore


class _FakeResult:
    registers = [1, 2]

    def isError(self) -> bool:
        return False


class _ConcurrentTrackingClient:
    def __init__(self, tracker: dict[str, int]) -> None:
        self.connected = False
        self.tracker = tracker

    async def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.connected = False

    async def read_holding_registers(self, **_kwargs):
        await self._track_request()
        return _FakeResult()

    async def write_register(self, **_kwargs):
        await self._track_request()
        return _FakeResult()

    async def _track_request(self) -> None:
        self.tracker["active_requests"] += 1
        self.tracker["max_active_requests"] = max(
            self.tracker["max_active_requests"],
            self.tracker["active_requests"],
        )
        await asyncio.sleep(0.01)
        self.tracker["active_requests"] -= 1


class _RegisterBlockResult:
    def __init__(self, registers: list[int]) -> None:
        self.registers = registers

    def isError(self) -> bool:
        return False


class _MappedRegisterClient:
    def __init__(self, values: dict[int, int], calls: list[tuple[int, int]]) -> None:
        self.connected = False
        self.values = values
        self.calls = calls

    async def connect(self) -> bool:
        self.connected = True
        return True

    def close(self) -> None:
        self.connected = False

    async def read_holding_registers(self, **kwargs):
        address = kwargs["address"]
        count = kwargs["count"]
        self.calls.append((address, count))
        return _RegisterBlockResult(
            [
                self.values.get(address + offset, 0)
                for offset in range(count)
            ]
        )


def test_goodwe_modbus_reads_are_serialized_on_one_client():
    module, restore_module = _load_goodwe_module()
    try:
        controller = module.GoodWeController("192.0.2.10")
        tracker = {"active_requests": 0, "max_active_requests": 0}
        module.AsyncModbusTcpClient = (
            lambda *_args, **_kwargs: _ConcurrentTrackingClient(tracker)
        )

        async def run_reads() -> None:
            await asyncio.gather(
                controller._read_register(35103, 1),
                controller._read_register(35104, 1),
            )

        asyncio.run(run_reads())

        assert tracker["max_active_requests"] == 1
    finally:
        restore_module()


def test_goodwe_status_reads_telemetry_in_blocks():
    module, restore_module = _load_goodwe_module()
    try:
        controller = module.GoodWeController("192.0.2.10")
        values = {
            controller.REG_PV1_VOLTAGE: 2301,
            controller.REG_PV1_CURRENT: 52,
            controller.REG_PV1_POWER: 0,
            controller.REG_PV1_POWER + 1: 1200,
            controller.REG_PV2_VOLTAGE: 2297,
            controller.REG_PV2_CURRENT: 48,
            controller.REG_PV2_POWER: 0,
            controller.REG_PV2_POWER + 1: 1100,
            controller.REG_DAILY_PV: 72,
            controller.REG_GRID_POWER: 0xFFF6,
            controller.REG_DAILY_EXPORT: 12,
            controller.REG_DAILY_IMPORT: 5,
            controller.REG_TEMP_AIR: 312,
            controller.REG_BATTERY_VOLTAGE: 512,
            controller.REG_BATTERY_CURRENT: 0xFFF0,
            controller.REG_BATTERY_POWER: 0xFFFF,
            controller.REG_BATTERY_POWER + 1: 0xF830,
            controller.REG_BATTERY_SOC: 83,
            controller.REG_EXPORT_LIMIT_ENABLED: 1,
            controller.REG_EXPORT_LIMIT: 0,
        }
        calls: list[tuple[int, int]] = []
        clients: list[_MappedRegisterClient] = []

        def make_client(*_args, **_kwargs):
            client = _MappedRegisterClient(values, calls)
            clients.append(client)
            return client

        module.AsyncModbusTcpClient = make_client

        attrs = asyncio.run(controller._read_all_registers())

        assert calls == [
            (controller.REG_PV1_VOLTAGE, 16),
            (controller.REG_GRID_POWER, 20),
            (controller.REG_TEMP_AIR, 10),
            (controller.REG_BATTERY_SOC, 1),
            (controller.REG_EXPORT_LIMIT_ENABLED, 2),
        ]
        assert len(clients) == 5
        assert all(not client.connected for client in clients)
        assert attrs["pv1_voltage"] == 230.1
        assert attrs["pv1_current"] == 5.2
        assert attrs["pv1_power"] == 1200
        assert attrs["pv2_voltage"] == 229.7
        assert attrs["pv2_current"] == 4.8
        assert attrs["pv2_power"] == 1100
        assert attrs["daily_pv_generation"] == 7.2
        assert attrs["grid_power"] == -10
        assert attrs["daily_export"] == 1.2
        assert attrs["daily_import"] == 0.5
        assert attrs["inverter_temperature"] == 31.2
        assert attrs["battery_voltage"] == 51.2
        assert attrs["battery_current"] == -1.6
        assert attrs["battery_power"] == -2000
        assert attrs["battery_level"] == 83
        assert attrs["export_limit_enabled"] is True
        assert attrs["export_limit_w"] == 0
    finally:
        restore_module()


def test_goodwe_modbus_reads_and_writes_share_the_same_request_lock():
    module, restore_module = _load_goodwe_module()
    try:
        controller = module.GoodWeController("192.0.2.10")
        tracker = {"active_requests": 0, "max_active_requests": 0}
        module.AsyncModbusTcpClient = (
            lambda *_args, **_kwargs: _ConcurrentTrackingClient(tracker)
        )

        async def run_requests() -> None:
            await asyncio.gather(
                controller._read_register(35103, 1),
                controller._write_register(47510, 0),
            )

        asyncio.run(run_requests())

        assert tracker["max_active_requests"] == 1
    finally:
        restore_module()


class _Inverter:
    """Register map shared by every short-lived client connection."""

    def __init__(self, enabled: int, limit: int) -> None:
        # 47547-47552 is the owner's eco mode group 1 and must never change.
        self.registers = {47509: enabled, 47510: limit, 47549: 0xFF7F, 47550: 0xFFCE}
        self.writes: list[tuple[int, int]] = []
        self.ignore_writes = False

    def client(self, *_args, **_kwargs):
        inverter = self

        class _Client(_MappedRegisterClient):
            async def write_register(self, **kwargs):
                inverter.writes.append((kwargs["address"], kwargs["value"]))
                if not inverter.ignore_writes:
                    inverter.registers[kwargs["address"]] = kwargs["value"]
                return _RegisterBlockResult([])

        return _Client(self.registers, [])


class _Store:
    """Home Assistant Store double; class data survives a new controller."""

    saved: dict[str, dict] = {}
    fail_save = False

    def __init__(self, _hass, _version, key) -> None:
        self.key = key

    async def async_load(self):
        return self.saved.get(self.key)

    async def async_save(self, data) -> None:
        if self.fail_save:
            raise OSError("disk full")
        self.saved[self.key] = dict(data)


@pytest.fixture
def goodwe(monkeypatch):
    module, restore_module = _load_goodwe_module()
    storage = types.ModuleType("homeassistant.helpers.storage")
    storage.Store = _Store
    for name in ("homeassistant", "homeassistant.helpers"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", storage)
    monkeypatch.setattr(_Store, "saved", {})
    monkeypatch.setattr(_Store, "fail_save", False)
    monkeypatch.setattr(module.GoodWeController, "VERIFY_DELAY_SECONDS", 0)

    def make(inverter, model="et"):
        module.AsyncModbusTcpClient = inverter.client
        return module.GoodWeController("192.0.2.10", model=model, hass=object())

    yield make
    restore_module()


@pytest.mark.parametrize("original", [(0, 10000), (1, 5000), (0, 0), (1, 65535)])
def test_curtail_is_zero_export_and_restore_survives_a_restart(goodwe, original):
    inverter = _Inverter(*original)

    assert asyncio.run(goodwe(inverter).curtail(home_load_w=3200)) is True
    assert (inverter.registers[47509], inverter.registers[47510]) == (1, 0)

    # A new controller stands in for Home Assistant restarting mid-curtailment.
    assert asyncio.run(goodwe(inverter).restore()) is True
    assert (inverter.registers[47509], inverter.registers[47510]) == original
    assert {address for address, _ in inverter.writes} == {47509, 47510}
    assert (inverter.registers[47549], inverter.registers[47550]) == (0xFF7F, 0xFFCE)


def test_repeated_curtail_does_not_rewrite_or_lose_the_original(goodwe):
    inverter = _Inverter(1, 5000)
    controller = goodwe(inverter)
    assert asyncio.run(controller.curtail()) is True
    writes = len(inverter.writes)
    assert asyncio.run(controller.curtail(home_load_w=900)) is True
    assert len(inverter.writes) == writes
    assert asyncio.run(controller.restore()) is True
    assert inverter.registers[47510] == 5000


@pytest.mark.parametrize("limit", [(1, 0), (1, 5000)])
def test_restore_leaves_a_limit_powersync_did_not_set(goodwe, limit):
    inverter = _Inverter(*limit)
    controller = goodwe(inverter)
    if limit == (1, 0):
        assert asyncio.run(controller.curtail()) is True
    assert asyncio.run(controller.restore()) is True
    assert inverter.writes == []


def test_restore_keeps_a_limit_changed_while_curtailed(goodwe):
    inverter = _Inverter(0, 10000)
    controller = goodwe(inverter)
    assert asyncio.run(controller.curtail()) is True
    inverter.registers[47510] = 1500
    assert asyncio.run(controller.restore()) is True
    assert (inverter.registers[47509], inverter.registers[47510]) == (1, 1500)
    assert asyncio.run(controller._load_snapshot()) is None
    assert controller._snapshot is None


def test_recurtail_restores_the_limit_the_owner_set_meanwhile(goodwe):
    inverter = _Inverter(0, 10000)
    controller = goodwe(inverter)
    assert asyncio.run(controller.curtail()) is True
    inverter.registers[47510] = 1500
    assert asyncio.run(controller.curtail()) is True
    assert inverter.registers[47510] == 0
    assert asyncio.run(controller.restore()) is True
    assert (inverter.registers[47509], inverter.registers[47510]) == (1, 1500)


def test_unconfirmed_writes_fail_and_keep_the_restore_owed(goodwe):
    inverter = _Inverter(0, 10000)
    controller = goodwe(inverter)
    inverter.ignore_writes = True
    assert asyncio.run(controller.curtail()) is False
    inverter.ignore_writes = False
    assert asyncio.run(controller.curtail()) is True
    inverter.ignore_writes = True
    assert asyncio.run(controller.restore()) is False
    inverter.ignore_writes = False
    assert asyncio.run(controller.restore()) is True
    assert (inverter.registers[47509], inverter.registers[47510]) == (0, 10000)


@pytest.mark.parametrize("case", ["es", "em", "bad_enable", "store"])
def test_curtail_refuses_before_writing(goodwe, monkeypatch, case):
    inverter = _Inverter(0xFF7F if case == "bad_enable" else 0, 10000)
    monkeypatch.setattr(_Store, "fail_save", case == "store")
    controller = goodwe(inverter, model=case if case in ("es", "em") else "et")
    assert asyncio.run(controller.curtail()) is False
    assert inverter.writes == []


def test_status_reports_curtailment_and_fault_from_the_right_registers(goodwe):
    inverter = _Inverter(1, 0)
    # 35200 is an energy counter; 2 there was once mistaken for a fault.
    inverter.registers.update({35187: 1, 35200: 2})
    state = asyncio.run(goodwe(inverter).get_status())
    assert (state.status.value, state.is_curtailed) == ("curtailed", True)
    inverter.registers.update({35187: 3, 47509: 0})
    state = asyncio.run(goodwe(inverter).get_status())
    assert (state.status.value, state.is_curtailed) == ("error", False)
