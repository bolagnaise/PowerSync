"""Regression tests for Sigenergy Modbus dispatch controls."""

from __future__ import annotations

import asyncio
import ast
import importlib
import logging
import sys
import types
import typing
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
_SENTINEL = object()
_STUB_MODULE_NAMES = (
    "power_sync",
    "power_sync.inverters",
    "pymodbus",
    "pymodbus.client",
    "pymodbus.exceptions",
)


def _load_grid_nodes(filename, names, namespace):
    tree = ast.parse((COMPONENT_ROOT / filename).read_text())
    selected = [node for node in tree.body if getattr(node, "name", None) in names]
    assert len(selected) == len(names)
    source = "from __future__ import annotations\n" + "\n".join(ast.unparse(n) for n in selected)
    exec(compile(source, filename, "exec"), namespace)
    return namespace


@pytest.mark.parametrize("inverter_fallback", [False, True])
@pytest.mark.parametrize("code,expected", [(0, "Active"), (1, "Inactive"), (2, "Inactive"), (65535, None), (None, None)])
def test_sigenergy_grid_status_uses_plant_slave_and_preserves_unknown(
    sigenergy_module, inverter_fallback, code, expected,
):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1", slave_id=2)
    controller._use_inverter_registers = inverter_fallback
    calls = []

    async def connect():
        return True

    async def power_readings():
        return {"battery_soc": 50, "pv_power_kw": 0, "_success_count": 2}

    async def read_input(address, count=1, slave_id=None):
        calls.append((address, count, slave_id))
        # A disconnected meter does not establish that the plant is off-grid.
        return {30009: None if code is None else [code], 30004: [0]}.get(address)

    async def read_holding(*args):
        return None

    controller.connect = connect
    controller._read_plant_registers = power_readings
    controller._read_inverter_registers = power_readings
    controller._read_input_registers = read_input
    controller._read_holding_registers = read_holding
    status = asyncio.run(controller.get_status())
    assert status.status == sigenergy_module.InverterStatus.ONLINE
    assert status.attributes.get("grid_status") == expected
    assert status.attributes.get("grid_sensor_connected") is False
    assert set(calls) == {(30009, 1, 247), (30004, 1, 247)}


def _sigenergy_grid_coordinator(attrs, previous=None):
    source = ast.parse((COMPONENT_ROOT / "coordinator.py").read_text())
    cls = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "SigenergyEnergyCoordinator")
    method = next(n for n in cls.body if getattr(n, "name", None) == "_async_update_data")
    namespace = {
        "_LOGGER": logging.getLogger(__name__),
        "UpdateFailed": RuntimeError,
        "dt_util": types.SimpleNamespace(utcnow=lambda: 123),
        "_fresh_site_ev_load": lambda *args: (0, True),
        "_get_current_prices": lambda *args: (0, 0),
    }
    exec(compile("from __future__ import annotations\n" + ast.unparse(method), "coordinator.py", "exec"), namespace)

    async def get_status():
        return types.SimpleNamespace(attributes=attrs, is_curtailed=False)

    async def read_ev():
        return None

    coordinator = types.SimpleNamespace(
        _controller=types.SimpleNamespace(get_status=get_status),
        _energy_acc=types.SimpleNamespace(_last_update=1, update=lambda *args: None, as_dict=lambda: {}),
        data=previous,
        hass=types.SimpleNamespace(config_entries=types.SimpleNamespace(async_get_entry=lambda _: None)),
        _entry_id="synthetic-site",
        _rated_charge_power_kw=5,
        _rated_discharge_power_kw=5,
        _async_read_evdc_charger_state=read_ev,
    )
    return coordinator, namespace["_async_update_data"]


@pytest.mark.parametrize("status", ["Active", "Inactive", None])
def test_sigenergy_grid_status_reaches_energy_sensor(status):
    coordinator, update = _sigenergy_grid_coordinator({"battery_soc": 50, "grid_status": status})
    data = asyncio.run(update(coordinator))
    value = _load_grid_nodes("sensor.py", {"_grid_status_value"}, {
        "_SUPPORTED_GRID_STATUS_VALUES": {"active", "inactive"},
    })["_grid_status_value"]
    assert "grid_status" in data
    assert value(data) == status


def test_sigenergy_grid_status_does_not_survive_failed_battery_read():
    previous = {"battery_level": 50, "grid_status": "Active", "on_off_grid_status": 0, "grid_sensor_connected": True}
    coordinator, update = _sigenergy_grid_coordinator({}, previous)
    data = asyncio.run(update(coordinator))
    assert data["battery_level"] == 50
    assert data["grid_status"] is None
    assert data["on_off_grid_status"] is None
    assert data["grid_sensor_connected"] is None
    assert previous["grid_status"] == "Active"


def _sigenergy_islanded_nodes():
    class Entity:
        async def async_added_to_hass(self):
            pass

        def async_on_remove(self, callback):
            self.remove_callback = callback

        def async_write_ha_state(self):
            self.writes = getattr(self, "writes", 0) + 1

    return _load_grid_nodes("binary_sensor.py", {
        "SigenergyIslandedBinarySensor", "_grid_status_is_off_grid", "async_setup_entry",
    }, {
        "BinarySensorEntity": Entity,
        "EntityCategory": types.SimpleNamespace(DIAGNOSTIC="diagnostic"),
        "DOMAIN": "power_sync",
        "CONF_TESLA_ENERGY_SITE_ID": "tesla_energy_site_id",
        "SENSOR_FAMILY_GRID_HOME": "grid_home",
        "family_device_info": lambda *args: args,
    })


def test_sigenergy_islanded_entity_is_entry_scoped_and_tracks_refreshes():
    nodes = _sigenergy_islanded_nodes()
    coord = types.SimpleNamespace(data={"grid_status": "Inactive"}, last_update_success=True)
    listeners = []

    def subscribe(callback):
        listeners.append(callback)
        return lambda: listeners.remove(callback)

    coord.async_add_listener = subscribe
    entry = types.SimpleNamespace(entry_id="synthetic-site", options={}, data={})
    hass = types.SimpleNamespace(data={"power_sync": {entry.entry_id: {"sigenergy_coordinator": coord}}})
    entities = []
    asyncio.run(nodes["async_setup_entry"](hass, entry, entities.extend))
    assert len(entities) == 1
    entity = entities[0]
    assert entity._attr_suggested_object_id == "power_sync_sigenergy_islanded"
    assert entity.is_on is True
    asyncio.run(entity.async_added_to_hass())
    coord.data = {"grid_status": "Active"}
    listeners[0]()
    assert entity.writes == 1
    assert entity.is_on is False
    coord.data = {"grid_status": None}
    assert entity.is_on is None
    coord.data = {"grid_status": "Inactive"}
    coord.last_update_success = False
    assert entity.available is False
    assert entity.is_on is None
    entity.remove_callback()
    assert listeners == []


@pytest.fixture()
def sigenergy_module():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    saved_modules = {
        name: sys.modules.get(name, _SENTINEL)
        for name in _STUB_MODULE_NAMES
    }
    for name in _STUB_MODULE_NAMES:
        sys.modules.pop(name, None)

    power_sync = types.ModuleType("power_sync")
    power_sync.__path__ = [str(COMPONENT_ROOT)]
    sys.modules["power_sync"] = power_sync

    inverters = types.ModuleType("power_sync.inverters")
    inverters.__path__ = [str(COMPONENT_ROOT / "inverters")]
    sys.modules["power_sync.inverters"] = inverters

    pymodbus = types.ModuleType("pymodbus")
    pymodbus.__version__ = "3.8.0"
    pymodbus_client = types.ModuleType("pymodbus.client")
    pymodbus_exceptions = types.ModuleType("pymodbus.exceptions")

    class _AsyncModbusTcpClient:
        connected = False

        def __init__(self, *args, **kwargs) -> None:
            pass

    pymodbus_client.AsyncModbusTcpClient = _AsyncModbusTcpClient
    pymodbus_exceptions.ModbusException = type("ModbusException", (Exception,), {})
    sys.modules["pymodbus"] = pymodbus
    sys.modules["pymodbus.client"] = pymodbus_client
    sys.modules["pymodbus.exceptions"] = pymodbus_exceptions

    try:
        yield importlib.import_module("power_sync.inverters.sigenergy")
    finally:
        sys.modules.pop("power_sync.inverters.sigenergy", None)
        sys.modules.pop("power_sync.inverters.base", None)
        for name in _STUB_MODULE_NAMES:
            if saved_modules[name] is _SENTINEL:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved_modules[name]
        loop.close()
        asyncio.set_event_loop(None)


def _stub_force_discharge_reads(controller, *, rated_discharge_w=19200):
    async def read_holding(address, count, slave_id=None):
        values = {
            controller.REG_REMOTE_EMS_ENABLE: [1],
            controller.REG_REMOTE_EMS_CONTROL_MODE: [controller.REMOTE_EMS_MODE_SELF_CONSUMPTION],
            controller.REG_ESS_MAX_DISCHARGE_LIMIT: controller._from_unsigned32(19200),
            controller.REG_GRID_EXPORT_LIMIT: controller._from_unsigned32(16800),
        }
        return values[address]

    async def read_input(address, count, slave_id=None):
        assert address == controller.REG_ESS_RATED_DISCHARGE_POWER
        return controller._from_unsigned32(rated_discharge_w)

    controller._read_holding_registers = read_holding
    controller._read_input_registers = read_input


def test_force_charge_applies_requested_charge_limit_before_mode(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_charge(power_kw=1.0))

    assert writes == [
        (
            controller.REG_ESS_MAX_CHARGE_LIMIT,
            controller._from_unsigned32(1000),
        ),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (
            controller.REG_REMOTE_EMS_CONTROL_MODE,
            [controller.REMOTE_EMS_MODE_CHARGE_PV],
        ),
    ]


def test_force_charge_does_not_enter_charge_mode_when_limit_write_fails(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return False

    controller.connect = connect
    controller._write_holding_registers = write

    assert not asyncio.run(controller.force_charge(power_kw=1.0))
    assert writes == [
        (
            controller.REG_ESS_MAX_CHARGE_LIMIT,
            controller._from_unsigned32(1000),
        ),
    ]


def test_force_charge_does_not_exceed_configured_charge_cap(sigenergy_module):
    controller = sigenergy_module.SigenergyController(
        host="127.0.0.1",
        configured_charge_rate_limit_kw=5.0,
    )
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_charge(power_kw=10.0))
    assert writes[0] == (
        controller.REG_ESS_MAX_CHARGE_LIMIT,
        controller._from_unsigned32(5000),
    )


def test_solar_export_hold_reads_finite_export_and_charge_limits(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")

    async def connect():
        return True

    async def read_holding(address, count, slave_id=None):
        values = {
            controller.REG_GRID_EXPORT_LIMIT: controller._from_unsigned32(5000),
            controller.REG_ESS_MAX_CHARGE_LIMIT: controller._from_unsigned32(0),
        }
        return values[address]

    controller.connect = connect
    controller._read_holding_registers = read_holding

    assert asyncio.run(controller.get_grid_export_limit_kw()) == 5.0
    assert asyncio.run(controller.get_charge_rate_limit_kw()) == 0.0


def test_solar_export_hold_rejects_unlimited_export_limit(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")

    async def connect():
        return True

    async def read_holding(address, count, slave_id=None):
        assert address == controller.REG_GRID_EXPORT_LIMIT
        return controller._from_unsigned32(controller.EXPORT_LIMIT_UNLIMITED)

    controller.connect = connect
    controller._read_holding_registers = read_holding

    assert asyncio.run(controller.get_grid_export_limit_kw()) is None


def test_force_discharge_uses_pv_first_mode_when_solar_can_cover_target(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(attributes={"pv_power_kw": 5.2})

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_discharge(power_kw=5.0))

    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
        (
            controller.REG_ESS_MAX_DISCHARGE_LIMIT,
            controller._from_unsigned32(19200),
        ),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_DISCHARGE_PV]),
    ]


def test_optimizer_force_discharge_preserves_battery_target_and_pcc_ceiling(sigenergy_module):
    """Ticket #52: PV must not satisfy a battery-export request by itself.

    The battery-origin target selects ESS-first mode; it is not a ceiling.
    Register 40034 keeps full rated headroom so live home load cannot eat the
    export allowance (#72), and 40038 alone bounds the grid point.
    """
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(attributes={"pv_power_kw": 0.0})

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(
        controller.force_discharge(
            power_kw=10.0,
            battery_discharge_kw=5.59,
        )
    )

    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(10000)),
        (controller.REG_ESS_MAX_DISCHARGE_LIMIT, controller._from_unsigned32(19200)),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_DISCHARGE_ESS]),
    ]


def test_optimizer_force_discharge_covers_live_home_demand(sigenergy_module):
    """Ticket #410: an export action must not push the house onto the grid.

    Register 40034 is an ESS capability ceiling.  Clamping it to the LP's
    forecast-derived battery figure (0.391 kW) while the house was drawing
    0.64 kW from battery plus grid handed the shortfall to the grid, so an
    "export" action imported at 33.52 c/kWh for its whole four-minute window.
    """
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        # The production snapshot at 16:21:39: solar 1.90 kW, battery already
        # supplying 0.63 kW, meter balanced at +0.01 kW.  Raw Sigenergy signs:
        # battery is negative while discharging, grid positive while importing.
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": 1.90,
                "battery_power_kw": -0.63,
                "grid_power_kw": 0.01,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(
        controller.force_discharge(
            power_kw=0.7608383467969406,
            battery_discharge_kw=0.391,
        )
    )

    by_register = dict(writes)
    ess_regs = by_register[controller.REG_ESS_MAX_DISCHARGE_LIMIT]
    ess_limit_w = controller._to_unsigned32(ess_regs[0], ess_regs[1])

    # The battery must still be allowed to supply the 0.64 kW the house is
    # taking from battery plus grid, not the 0.391 kW the plan assumed.
    assert ess_limit_w >= 640
    # Fresh PV is present, so mode selection stays PV-first (#352).
    assert by_register[controller.REG_REMOTE_EMS_CONTROL_MODE] == [
        controller.REMOTE_EMS_MODE_DISCHARGE_PV
    ]
    # The PCC ceiling is untouched: this raises battery headroom, not export.
    assert by_register[controller.REG_GRID_EXPORT_LIMIT] == (
        controller._from_unsigned32(760)
    )


def test_optimizer_force_discharge_survives_a_step_load_mid_window(sigenergy_module):
    """Ticket #72: the ESS ceiling must not be a snapshot-derived shared cap.

    The optimizer dispatches once per window and never re-reads live load, so
    an oven or air-conditioner switched on after the write is not covered
    until the next run.  Any ceiling below rated therefore hands the step load
    to the grid for the rest of a high-price export block.  Register 40038
    already bounds the grid point, so the battery keeps full rated headroom.
    """
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller, rated_discharge_w=12000)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        # Dusk: no PV, a modest 1.0 kW house already served by the battery.
        # Raw Sigenergy signs: battery negative while discharging, grid
        # positive while importing.
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": 0.0,
                "battery_power_kw": -1.0,
                "grid_power_kw": 0.0,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    # Plan: 5.0 kW PCC export on a 6.0 kW battery target (1.0 kW forecast home
    # load plus the export), against a 12.0 kW rated battery.
    assert asyncio.run(
        controller.force_discharge(power_kw=5.0, battery_discharge_kw=6.0)
    )

    by_register = dict(writes)
    ess_regs = by_register[controller.REG_ESS_MAX_DISCHARGE_LIMIT]
    ess_limit_w = controller._to_unsigned32(ess_regs[0], ess_regs[1])

    # Full rated headroom: a later 8 kW step load is served from the battery,
    # not bought from the grid at the price the export window exists to sell at.
    assert ess_limit_w == 12000
    # The PCC ceiling still owns export, unchanged.
    assert by_register[controller.REG_GRID_EXPORT_LIMIT] == (
        controller._from_unsigned32(5000)
    )
    # No PV to preserve, so mode selection stays ESS-first (#352).
    assert by_register[controller.REG_REMOTE_EMS_CONTROL_MODE] == [
        controller.REMOTE_EMS_MODE_DISCHARGE_ESS
    ]


def test_optimizer_force_discharge_adds_export_on_top_of_live_home_demand(
    sigenergy_module,
):
    """Ticket #72: a live-load floor must not replace the planned export.

    ``max(plan, live demand)`` leaves a perfectly fresh snapshot broken: with
    8.0 kW of house load and a 5.0 kW export plan the ceiling lands at 8.0 kW,
    the house consumes all of it, and the planned export delivers nothing.
    """
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller, rated_discharge_w=12000)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        # 8.0 kW of house load on the grid, no PV, battery idle.
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": 0.0,
                "battery_power_kw": 0.0,
                "grid_power_kw": 8.0,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(
        controller.force_discharge(power_kw=5.0, battery_discharge_kw=5.0)
    )

    by_register = dict(writes)
    ess_regs = by_register[controller.REG_ESS_MAX_DISCHARGE_LIMIT]
    ess_limit_w = controller._to_unsigned32(ess_regs[0], ess_regs[1])

    # The ceiling must leave room for the house *and* the planned export, so
    # it cannot sit at the 8.0 kW live demand the floor alone would produce.
    assert ess_limit_w > 8000
    assert ess_limit_w == 12000


def test_optimizer_force_discharge_keeps_ess_headroom_when_home_is_solar_fed(
    sigenergy_module,
):
    """Ticket #72: the plan target never becomes the ESS capability ceiling.

    Solar covers the house and the site is already exporting, so the battery
    owes the house nothing right now -- but the ceiling still stays at rated
    so a cloud transient cannot push the house onto the grid mid-window.
    """
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        # Exporting 4.2 kW on solar alone while the battery charges at 0.3 kW;
        # the battery owes the house nothing, so the plan target must stand.
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": 6.0,
                "battery_power_kw": 0.3,
                "grid_power_kw": -4.2,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(
        controller.force_discharge(power_kw=2.0, battery_discharge_kw=1.5)
    )

    by_register = dict(writes)
    assert by_register[controller.REG_ESS_MAX_DISCHARGE_LIMIT] == (
        controller._from_unsigned32(19200)
    )
    # Export is still bounded by the PCC ceiling alone.
    assert by_register[controller.REG_GRID_EXPORT_LIMIT] == (
        controller._from_unsigned32(2000)
    )


def test_optimizer_force_discharge_preserves_active_pv_before_battery_target(
    sigenergy_module,
):
    """Ticket #352: do not suppress PV to satisfy an export battery target."""
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(attributes={"pv_power_kw": 3.69})

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(
        controller.force_discharge(
            power_kw=2.501,
            battery_discharge_kw=1.089,
        )
    )
    assert writes[-1] == (
        controller.REG_REMOTE_EMS_CONTROL_MODE,
        [controller.REMOTE_EMS_MODE_DISCHARGE_PV],
    )
    assert writes[:3] == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(2501)),
        (controller.REG_ESS_MAX_DISCHARGE_LIMIT, controller._from_unsigned32(19200)),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
    ]


def test_optimizer_force_discharge_keeps_active_pv_below_pcc_ceiling(
    sigenergy_module,
):
    """Ticket #410: a PCC ceiling must not select PV-suppressing ESS-first."""
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(attributes={"pv_power_kw": 2.88})

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(
        controller.force_discharge(
            power_kw=5.0,
            battery_discharge_kw=1.327,
        )
    )
    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
        (controller.REG_ESS_MAX_DISCHARGE_LIMIT, controller._from_unsigned32(19200)),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_DISCHARGE_PV]),
    ]


def test_optimizer_force_discharge_refuses_without_fresh_pv_status(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        raise RuntimeError("Modbus unavailable")

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert not asyncio.run(
        controller.force_discharge(power_kw=2.501, battery_discharge_kw=1.089)
    )
    assert writes == []


def test_force_discharge_caps_ess_without_reducing_grid_export_ceiling(sigenergy_module):
    controller = sigenergy_module.SigenergyController(
        host="127.0.0.1",
        configured_discharge_rate_limit_kw=3.0,
    )
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(attributes={"pv_power_kw": 5.0})

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_discharge(power_kw=10.0))
    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(10000)),
        (
            controller.REG_ESS_MAX_DISCHARGE_LIMIT,
            controller._from_unsigned32(3000),
        ),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_DISCHARGE_PV]),
    ]


@pytest.mark.parametrize(
    "pv_kw,third_party_pv_kw",
    [(1.72, 0.0), (0.0, 1.72), (2.0, 0.5)],
)
def test_manual_force_discharge_preserves_pv_below_export_ceiling(
    sigenergy_module, pv_kw, third_party_pv_kw,
):
    """Ticket #410: manual export must not sacrifice available solar."""
    controller = sigenergy_module.SigenergyController(
        host="127.0.0.1", max_export_limit_kw=5.0,
    )
    _stub_force_discharge_reads(controller, rated_discharge_w=14400)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": pv_kw,
                "third_party_pv_power_kw": third_party_pv_kw,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_discharge(power_kw=14.4))

    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
        (
            controller.REG_ESS_MAX_DISCHARGE_LIMIT,
            controller._from_unsigned32(14400),
        ),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_DISCHARGE_PV]),
    ]


def test_force_discharge_keeps_ess_headroom_when_battery_was_charging(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": 0.0,
                "grid_power_kw": -0.1,
                "battery_power_kw": 1.06,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_discharge(power_kw=0.1))

    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(100)),
        (
            controller.REG_ESS_MAX_DISCHARGE_LIMIT,
            controller._from_unsigned32(19200),
        ),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_DISCHARGE_ESS]),
    ]


def test_force_discharge_mode_selection_uses_configured_export_cap(sigenergy_module):
    controller = sigenergy_module.SigenergyController(
        host="127.0.0.1",
        max_export_limit_kw=5.0,
    )
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(attributes={"pv_power_kw": 4.5})

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_discharge(power_kw=24.0))

    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
        (
            controller.REG_ESS_MAX_DISCHARGE_LIMIT,
            controller._from_unsigned32(19200),
        ),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_DISCHARGE_PV]),
    ]


@pytest.mark.parametrize("pv_kw,mode", [(0.7, 5), (0.0, 6)])
def test_force_discharge_uses_available_ess_cap_for_modes_five_and_six(
    sigenergy_module, pv_kw, mode,
):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": pv_kw,
                "grid_power_kw": -4.4,
                "battery_power_kw": -5.0,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_discharge(power_kw=5.0))

    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
        (
            controller.REG_ESS_MAX_DISCHARGE_LIMIT,
            controller._from_unsigned32(19200),
        ),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [mode]),
    ]


def test_force_discharge_keeps_ess_headroom_for_site_load_changes(sigenergy_module):
    """A one-time load snapshot must not turn the ESS limit into a shared cap."""
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller, rated_discharge_w=14400)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": 0.0,
                "grid_power_kw": 0.0,
                "battery_power_kw": -0.34,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_discharge(power_kw=5.0))
    assert writes[:2] == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
        (
            controller.REG_ESS_MAX_DISCHARGE_LIMIT,
            controller._from_unsigned32(14400),
        ),
    ]


def test_force_discharge_fails_when_ess_discharge_limit_write_fails(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(attributes={"pv_power_kw": 0.0})

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return address != controller.REG_ESS_MAX_DISCHARGE_LIMIT

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert not asyncio.run(controller.force_discharge(power_kw=5.0))
    assert writes[:2] == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
        (controller.REG_ESS_MAX_DISCHARGE_LIMIT, controller._from_unsigned32(19200)),
    ]
    assert writes[-4:] == [
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_SELF_CONSUMPTION]),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_ESS_MAX_DISCHARGE_LIMIT, controller._from_unsigned32(19200)),
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(16800)),
    ]


def test_force_discharge_clamps_ess_limit_to_hardware_rating(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller, rated_discharge_w=5000)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(
            attributes={
                "pv_power_kw": 0.7,
                "grid_power_kw": -4.4,
                "battery_power_kw": -5.0,
            }
        )

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert asyncio.run(controller.force_discharge(power_kw=5.0))
    assert writes[0] == (
        controller.REG_GRID_EXPORT_LIMIT,
        controller._from_unsigned32(5000),
    )
    assert writes[1] == (
        controller.REG_ESS_MAX_DISCHARGE_LIMIT,
        controller._from_unsigned32(5000),
    )


def test_force_discharge_fails_closed_when_rated_power_is_unavailable(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def read_input(address, count, slave_id=None):
        return None

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller._read_input_registers = read_input
    controller._write_holding_registers = write

    assert not asyncio.run(controller.force_discharge(power_kw=5.0))
    assert writes == []


def test_force_discharge_rolls_back_when_mode_write_fails(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    _stub_force_discharge_reads(controller)
    writes: list[tuple[int, list[int]]] = []
    mode_attempted = False

    async def connect():
        return True

    async def get_status():
        return types.SimpleNamespace(attributes={"pv_power_kw": 0.0})

    async def write(address, values, slave_id=None):
        nonlocal mode_attempted
        writes.append((address, list(values)))
        if address == controller.REG_REMOTE_EMS_CONTROL_MODE and not mode_attempted:
            mode_attempted = True
            return False
        return True

    controller.connect = connect
    controller.get_status = get_status
    controller._write_holding_registers = write

    assert not asyncio.run(controller.force_discharge(power_kw=5.0))
    assert writes[-4:] == [
        (controller.REG_REMOTE_EMS_CONTROL_MODE, [controller.REMOTE_EMS_MODE_SELF_CONSUMPTION]),
        (controller.REG_REMOTE_EMS_ENABLE, [1]),
        (controller.REG_ESS_MAX_DISCHARGE_LIMIT, controller._from_unsigned32(19200)),
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(16800)),
    ]


def test_force_charge_holds_shared_host_lock_until_all_writes_finish(sigenergy_module):
    async def run_test():
        first = sigenergy_module.SigenergyController(host="192.0.2.44")
        second = sigenergy_module.SigenergyController(host="192.0.2.44")
        events: list[tuple[str, int | bool | None]] = []
        pending_disconnect: asyncio.Task | None = None

        async def connect():
            return True

        class FakeClient:
            def close(self):
                events.append(("disconnect", None))

        second._client = FakeClient()
        second._connected = True

        async def write(address, values, slave_id=None):
            nonlocal pending_disconnect
            events.append(("write", address))
            if address == first.REG_ESS_MAX_CHARGE_LIMIT:
                pending_disconnect = asyncio.create_task(second.disconnect())
                await asyncio.sleep(0)
                events.append(("disconnect_done_early", pending_disconnect.done()))
            return True

        first.connect = connect
        first._write_holding_registers = write

        assert await first.force_charge(power_kw=1.0)
        assert pending_disconnect is not None
        await pending_disconnect
        return events

    events = asyncio.run(run_test())

    assert ("disconnect_done_early", False) in events
    write_indexes = [
        index for index, event in enumerate(events)
        if event[0] == "write"
    ]
    disconnect_index = events.index(("disconnect", None))
    assert disconnect_index > max(write_indexes)


def test_write_holding_registers_reconnects_once_after_not_connected(sigenergy_module):
    async def run_test():
        controller = sigenergy_module.SigenergyController(host="192.0.2.55")
        connects = 0

        class SuccessResult:
            def isError(self):
                return False

        class FakeClient:
            connected = True
            calls = 0

            async def write_registers(self, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    self.connected = False
                    raise RuntimeError("Cancel send, because not connected!")
                return SuccessResult()

            def close(self):
                self.connected = False

        client = FakeClient()
        controller._client = client

        async def connect():
            nonlocal connects
            connects += 1
            client.connected = True
            controller._client = client
            return True

        controller.connect = connect

        success = await controller._write_holding_registers(40029, [1])
        return success, client.calls, connects

    success, calls, connects = asyncio.run(run_test())

    assert success is True
    assert calls == 2
    assert connects == 1


def test_restore_normal_keeps_remote_ems_for_powersync_control(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    controller._restore_backup_reserve_pct = 25
    events: list[tuple[str, int | str, list[int] | None]] = []

    async def connect():
        return True

    async def restore_export_limit():
        events.append(("restore_export_limit", "called", None))
        return True

    async def restore_ess_limits(*, use_configured_caps=True):
        events.append(("restore_ess_limits", "called", use_configured_caps))
        return True

    async def write(address, values, slave_id=None):
        events.append(("write", address, list(values)))
        return True

    async def set_backup_reserve(percent):
        events.append(("set_backup_reserve", percent, None))
        return True

    controller.connect = connect
    controller.restore_export_limit = restore_export_limit
    controller._restore_ess_max_limits_to_rated = restore_ess_limits
    controller._write_holding_registers = write
    controller.set_backup_reserve = set_backup_reserve

    assert asyncio.run(controller.restore_normal())

    assert events == [
        ("write", controller.REG_REMOTE_EMS_ENABLE, [1]),
        (
            "write",
            controller.REG_REMOTE_EMS_CONTROL_MODE,
            [controller.REMOTE_EMS_MODE_SELF_CONSUMPTION],
        ),
        ("restore_export_limit", "called", None),
        ("restore_ess_limits", "called", True),
        ("set_backup_reserve", 25, None),
    ]


def test_restore_normal_preserves_active_zero_export_for_optimizer(sigenergy_module):
    """Optimizer cleanup must reassert zero export while restoring limits."""
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    controller._restore_backup_reserve_pct = 25
    events: list[tuple[str, int | float | bool, object]] = []

    async def connect():
        return True

    async def set_export_limit(limit_kw):
        events.append(("set_export_limit", limit_kw, None))
        return True

    async def restore_export_limit():
        events.append(("restore_export_limit", "called", None))
        return True

    async def restore_ess_limits(*, use_configured_caps=True):
        events.append(("restore_ess_limits", "called", use_configured_caps))
        return True

    async def write(address, values, slave_id=None):
        events.append(("write", address, list(values)))
        return True

    async def set_backup_reserve(percent):
        events.append(("set_backup_reserve", percent, None))
        return True

    controller.connect = connect
    controller.set_export_limit = set_export_limit
    controller.restore_export_limit = restore_export_limit
    controller._restore_ess_max_limits_to_rated = restore_ess_limits
    controller._write_holding_registers = write
    controller.set_backup_reserve = set_backup_reserve

    assert asyncio.run(controller.restore_normal(preserve_export_limit=True))

    assert events == [
        ("write", controller.REG_REMOTE_EMS_ENABLE, [1]),
        (
            "write",
            controller.REG_REMOTE_EMS_CONTROL_MODE,
            [controller.REMOTE_EMS_MODE_SELF_CONSUMPTION],
        ),
        ("set_export_limit", 0.0, None),
        ("restore_ess_limits", "called", True),
        ("set_backup_reserve", 25, None),
    ]
    assert not any(event[0] == "restore_export_limit" for event in events)


def test_restore_normal_native_control_disables_remote_ems(sigenergy_module):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    controller._restore_backup_reserve_pct = 25
    events: list[tuple[str, int | str, list[int] | None]] = []

    async def connect():
        return True

    async def restore_export_limit():
        events.append(("restore_export_limit", "called", None))
        return True

    async def restore_ess_limits(*, use_configured_caps=True):
        events.append(("restore_ess_limits", "called", use_configured_caps))
        return True

    async def write(address, values, slave_id=None):
        events.append(("write", address, list(values)))
        return True

    async def set_backup_reserve(percent):
        events.append(("set_backup_reserve", percent, None))
        return True

    controller.connect = connect
    controller.restore_export_limit = restore_export_limit
    controller._restore_ess_max_limits_to_rated = restore_ess_limits
    controller._write_holding_registers = write
    controller.set_backup_reserve = set_backup_reserve

    # Native/VPP handoff always restores the normal cap, even if a caller
    # accidentally carries the optimizer-only preservation flag.
    assert asyncio.run(
        controller.restore_normal(
            native_control=True,
            preserve_export_limit=True,
        )
    )

    assert events == [
        ("restore_export_limit", "called", None),
        ("restore_ess_limits", "called", False),
        ("set_backup_reserve", 25, None),
        ("write", controller.REG_REMOTE_EMS_ENABLE, [0]),
    ]


@pytest.mark.parametrize(
    (
        "configured_charge",
        "configured_discharge",
        "native_control",
        "expected_charge",
        "expected_discharge",
    ),
    [
        (10.0, 10.0, False, 10000, 10000),
        (0.0, 0.0, False, 0, 0),
        (None, None, False, 16800, 19200),
        (10.0, 10.0, True, 16800, 19200),
    ],
)
def test_restore_normal_uses_configured_or_rated_ess_limits(
    sigenergy_module,
    configured_charge,
    configured_discharge,
    native_control,
    expected_charge,
    expected_discharge,
):
    """Configured caps survive PowerSync restores but not native handoff."""
    controller = sigenergy_module.SigenergyController(
        host="127.0.0.1",
        configured_charge_rate_limit_kw=configured_charge,
        configured_discharge_rate_limit_kw=configured_discharge,
    )
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def set_self_consumption_mode():
        return True

    async def restore_export_limit():
        return True

    async def disable_remote_ems():
        return True

    async def read_input(address, count, slave_id=None):
        values = {
            controller.REG_ESS_RATED_CHARGE_POWER: 16800,
            controller.REG_ESS_RATED_DISCHARGE_POWER: 19200,
        }
        return controller._from_unsigned32(values[address])

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller.set_self_consumption_mode = set_self_consumption_mode
    controller.restore_export_limit = restore_export_limit
    controller.disable_remote_ems = disable_remote_ems
    controller._read_input_registers = read_input
    controller._write_holding_registers = write

    assert asyncio.run(controller.restore_normal(native_control=native_control))
    assert writes == [
        (
            controller.REG_ESS_MAX_CHARGE_LIMIT,
            controller._from_unsigned32(expected_charge),
        ),
        (
            controller.REG_ESS_MAX_DISCHARGE_LIMIT,
            controller._from_unsigned32(expected_discharge),
        ),
    ]


@pytest.mark.parametrize("failure_mode", ["false", "exception", "missing_rated"])
def test_restore_normal_reports_incomplete_ess_cleanup_and_keeps_remote_ems(
    sigenergy_module,
    failure_mode,
):
    """Native handoff must not hide a stranded PowerSync hardware limit."""
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    disabled_remote_ems = False

    async def connect():
        return True

    async def restore_export_limit():
        return True

    async def read_input(address, count, slave_id=None):
        if failure_mode == "missing_rated" and address == controller.REG_ESS_RATED_CHARGE_POWER:
            return None
        rated = {
            controller.REG_ESS_RATED_CHARGE_POWER: 16800,
            controller.REG_ESS_RATED_DISCHARGE_POWER: 19200,
        }
        return controller._from_unsigned32(rated[address])

    async def write(address, values, slave_id=None):
        if address == controller.REG_ESS_MAX_DISCHARGE_LIMIT:
            if failure_mode == "false":
                return False
            if failure_mode == "exception":
                raise RuntimeError("write failed")
        return True

    async def disable_remote_ems():
        nonlocal disabled_remote_ems
        disabled_remote_ems = True
        return True

    controller.connect = connect
    controller.restore_export_limit = restore_export_limit
    controller._read_input_registers = read_input
    controller._write_holding_registers = write
    controller.disable_remote_ems = disable_remote_ems

    assert not asyncio.run(controller.restore_normal(native_control=True))
    assert disabled_remote_ems is False


def test_restore_normal_reserve_failure_prevents_native_handoff(sigenergy_module):
    controller = sigenergy_module.SigenergyController(
        host="127.0.0.1",
        configured_charge_rate_limit_kw=10.0,
        configured_discharge_rate_limit_kw=10.0,
    )
    controller._restore_backup_reserve_pct = 20
    disabled_remote_ems = False

    async def connect():
        return True

    async def restore_export_limit():
        return True

    async def read_input(address, count, slave_id=None):
        rated = {
            controller.REG_ESS_RATED_CHARGE_POWER: 16800,
            controller.REG_ESS_RATED_DISCHARGE_POWER: 19200,
        }
        return controller._from_unsigned32(rated[address])

    async def write(address, values, slave_id=None):
        return True

    async def set_backup_reserve(percent):
        return False

    async def disable_remote_ems():
        nonlocal disabled_remote_ems
        disabled_remote_ems = True
        return True

    controller.connect = connect
    controller.restore_export_limit = restore_export_limit
    controller._read_input_registers = read_input
    controller._write_holding_registers = write
    controller.set_backup_reserve = set_backup_reserve
    controller.disable_remote_ems = disable_remote_ems

    assert not asyncio.run(controller.restore_normal(native_control=True))
    assert disabled_remote_ems is False


def test_sigenergy_restore_preservation_propagates_cached_curtailment():
    """Every non-native Sigenergy restore route honors cached curtailment.

    Ticket #350: a user-sourced "Resume Auto" wrote the 5 kW safety cap to
    register 40038 while PowerSync's own zero-export curtailment was active, so
    the gate is no longer restricted to optimizer-owned restores. Only a
    native/VPP handoff hands the export cap back.
    """
    coordinator_source = (COMPONENT_ROOT / "coordinator.py").read_text()
    coordinator_tree = ast.parse(coordinator_source)
    sigenergy_coordinator = next(
        node
        for node in coordinator_tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "SigenergyEnergyCoordinator"
    )
    no_discharge = next(
        node
        for node in sigenergy_coordinator.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "restore_no_discharge_mode"
    )
    no_discharge_source = ast.get_source_segment(coordinator_source, no_discharge)
    assert no_discharge_source is not None
    assert "preserve_export_limit=preserve_export_limit" in no_discharge_source
    assert (
        'entry_data.get("sigenergy_curtailment_state") == "curtailed"'
        in no_discharge_source
    )

    init_source = (COMPONENT_ROOT / "__init__.py").read_text()
    init_tree = ast.parse(init_source)
    setup = next(
        node
        for node in init_tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_setup_entry"
    )
    restore = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "handle_restore_normal"
    )
    restore_source = ast.get_source_segment(init_source, restore)
    assert restore_source is not None
    assert 'source in ("optimizer", "force_timer")' not in restore_source
    assert "not native_control" in restore_source
    assert "preserve_export_limit=" in restore_source
    assert (
        'entry_data.get("sigenergy_curtailment_state")' in restore_source
    )

    self_consumption = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "handle_set_self_consumption"
    )
    self_consumption_source = ast.get_source_segment(init_source, self_consumption)
    assert self_consumption_source is not None
    assert "preserve_export_limit=" in self_consumption_source
    assert (
        'entry_data.get("sigenergy_curtailment_state")' in self_consumption_source
    )


def test_configured_rate_target_changes_only_after_successful_write(sigenergy_module):
    controller = sigenergy_module.SigenergyController(
        host="127.0.0.1",
        configured_charge_rate_limit_kw=16.8,
        configured_discharge_rate_limit_kw=19.2,
    )

    async def charge_success(limit_kw):
        return True

    async def discharge_failure(limit_kw):
        return False

    controller.set_charge_rate_limit = charge_success
    controller.set_discharge_rate_limit = discharge_failure

    assert asyncio.run(controller.apply_configured_charge_rate_limit(10.0))
    assert not asyncio.run(controller.apply_configured_discharge_rate_limit(10.0))
    assert controller._configured_charge_rate_limit_kw == 10.0
    assert controller._configured_discharge_rate_limit_kw == 19.2


def test_curtail_does_not_capture_curtailed_zero_as_original(sigenergy_module):
    """HD-14 regression: a fresh controller (e.g. after a config reload) that
    calls curtail() while the export limit register already reads 0 (already
    curtailed) must not treat that 0 as the 'original' limit to restore to —
    doing so silently discards an inverter-side-only DNSP export cap."""
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    assert controller._original_pv_limit is None

    async def connect():
        return True

    async def get_current_export_limit():
        # Simulates a fresh controller instance reading the register while
        # it is already curtailed to zero (e.g. after a reload mid-curtailment).
        return 0

    async def write(address, values, slave_id=None):
        return True

    controller.connect = connect
    controller._get_current_export_limit = get_current_export_limit
    controller._write_holding_registers = write

    assert asyncio.run(controller.curtail())

    assert controller._original_pv_limit is None


def test_restore_treats_stored_zero_as_valid_original_limit(sigenergy_module):
    """HD-14 regression: restore() must not use a falsy check on
    _original_pv_limit — a stored value of 0 is a legitimate captured limit
    distinct from 'no original captured' (None) and must not fall through to
    the safety-cap/unlimited fallback."""
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    controller._original_pv_limit = 0
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    async def get_status():
        return types.SimpleNamespace(is_curtailed=False)

    async def fail_safety_cap():
        raise AssertionError(
            "safety cap fallback should not be used when an original limit is stored"
        )

    controller.connect = connect
    controller._write_holding_registers = write
    controller.get_status = get_status
    controller._get_effective_export_safety_cap_kw = fail_safety_cap

    assert asyncio.run(controller.restore())

    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(0)),
    ]


def test_restore_uses_stored_original_limit_not_safety_cap(sigenergy_module):
    """Regression guard: a legitimately captured original limit (e.g. a
    5 kW DNSP cap) must still be restored verbatim, not overridden by the
    safety-cap/unlimited fallback."""
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    controller._original_pv_limit = 5000
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    async def get_status():
        return types.SimpleNamespace(is_curtailed=False)

    controller.connect = connect
    controller._write_holding_registers = write
    controller.get_status = get_status

    assert asyncio.run(controller.restore())

    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
    ]
    assert controller._original_pv_limit is None


def test_configured_export_cap_replaces_active_curtailment_restore_baseline(
    sigenergy_module,
):
    """A mobile cap change during curtailment must become the restore target.

    The controller may already hold the pre-curtailment rated limit.  Keeping
    that stale snapshot would restore above the user's newly selected cap when
    the tariff leaves the curtailment window.
    """
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    controller._original_pv_limit = 16800
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    async def get_status():
        return types.SimpleNamespace(is_curtailed=False)

    controller.connect = connect
    controller._write_holding_registers = write
    controller.get_status = get_status

    controller.set_configured_export_limit(5.0)

    assert controller._configured_max_export_limit_kw == 5.0
    assert controller._original_pv_limit == 5000
    assert asyncio.run(controller.restore())
    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
    ]


def test_apply_configured_export_cap_keeps_active_curtailment_at_zero(
    sigenergy_module,
):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    controller._original_pv_limit = 16800
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    controller.connect = connect
    controller._write_holding_registers = write

    assert asyncio.run(
        controller.apply_configured_export_limit(5.0, curtailment_active=True)
    )
    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(0)),
    ]
    assert controller._configured_max_export_limit_kw == 5.0
    assert controller._original_pv_limit == 5000


def test_apply_active_export_cap_does_not_recapture_stale_live_limit(
    sigenergy_module,
):
    controller = sigenergy_module.SigenergyController(host="127.0.0.1")
    assert controller._original_pv_limit is None
    writes: list[tuple[int, list[int]]] = []

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        writes.append((address, list(values)))
        return True

    async def get_current_export_limit():
        raise AssertionError("active cap update must not recapture the live register")

    async def get_status():
        return types.SimpleNamespace(is_curtailed=False)

    controller.connect = connect
    controller._write_holding_registers = write
    controller._get_current_export_limit = get_current_export_limit
    controller.get_status = get_status

    assert asyncio.run(
        controller.apply_configured_export_limit(5.0, curtailment_active=True)
    )
    assert controller._original_pv_limit == 5000
    assert asyncio.run(controller.restore())
    assert writes == [
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(0)),
        (controller.REG_GRID_EXPORT_LIMIT, controller._from_unsigned32(5000)),
    ]


def test_apply_configured_export_cap_rolls_back_after_failed_write(
    sigenergy_module,
):
    controller = sigenergy_module.SigenergyController(
        host="127.0.0.1",
        max_export_limit_kw=16.8,
    )
    controller._original_pv_limit = 16800

    async def connect():
        return True

    async def write(address, values, slave_id=None):
        return False

    controller.connect = connect
    controller._write_holding_registers = write

    assert not asyncio.run(
        controller.apply_configured_export_limit(5.0, curtailment_active=False)
    )
    assert controller._configured_max_export_limit_kw == 16.8
    assert controller._original_pv_limit == 16800


def test_sigenergy_settings_post_persists_and_reoptimizes_export_cap():
    """The Controls API must update durable restore and planning state."""
    source = (COMPONENT_ROOT / "__init__.py").read_text()
    tree = ast.parse(source)
    view = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SigenergySettingsView"
    )
    post = next(
        node
        for node in view.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "post"
    )
    post_source = ast.get_source_segment(source, post)

    assert post_source is not None
    assert "controller.apply_configured_charge_rate_limit" in post_source
    assert "controller.apply_configured_discharge_rate_limit" in post_source
    assert "CONF_SIGENERGY_CHARGE_RATE_LIMIT_KW" in post_source
    assert "CONF_SIGENERGY_DISCHARGE_RATE_LIMIT_KW" in post_source
    assert "controller.apply_configured_export_limit" in post_source
    assert "CONF_SIGENERGY_EXPORT_LIMIT_KW" in post_source
    assert 'entry_data["_skip_reload"] = True' in post_source
    assert "opt_coordinator.update_config(" in post_source
    assert "max_grid_export_w" in post_source
    assert "opt_coordinator.force_reoptimize()" in post_source
    assert post_source.index("if success:") < post_source.index(
        'entry_data["_skip_reload"] = True'
    )
    assert '"max_charge_w": CONF_OPTIMIZATION_MAX_CHARGE_W' in post_source
    assert '"max_discharge_w": CONF_OPTIMIZATION_MAX_DISCHARGE_W' in post_source
    assert "sigenergy_capped_optimizer_limit_w(" in post_source


def test_sigenergy_token_refresh_persistence_skips_config_entry_reload():
    """Persisting refreshed cloud tokens must not reload the integration."""
    source_path = COMPONENT_ROOT / "__init__.py"
    tree = ast.parse(source_path.read_text())
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    helper = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_persist_sigenergy_tokens"
    )
    # The helper resolves live entry data through this sibling closure.  Extract
    # the real one rather than stubbing it, so the generation check stays part of
    # what this test exercises -- a name missing from the exec namespace would
    # otherwise be swallowed by the helper's own except clause and read as
    # "persisted nothing".
    entry_data_getter = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.FunctionDef)
        and node.name == "_aemo_dispatch_entry_data"
    )
    helper_module = ast.Module(body=[entry_data_getter, helper], type_ignores=[])
    ast.fix_missing_locations(helper_module)

    class FakeConfigEntries:
        def __init__(self):
            self.updates = []
            self.reloads = []

        def async_update_entry(self, entry, *, data):
            self.updates.append((entry, data))

        async def async_reload(self, entry_id):
            self.reloads.append(entry_id)

    entry = types.SimpleNamespace(
        entry_id="entry-1",
        data={
            "sigenergy_access_token": "old-access",
            "sigenergy_refresh_token": "old-refresh",
            "sigenergy_token_expires_at": "old-expiry",
        },
    )
    config_entries = FakeConfigEntries()
    generation = object()
    hass = types.SimpleNamespace(
        data={"power_sync": {"entry-1": {"aemo_dispatch_generation": generation}}},
        config_entries=config_entries,
    )
    namespace = {
        "hass": hass,
        "entry": entry,
        "DOMAIN": "power_sync",
        "Any": typing.Any,
        "aemo_dispatch_generation": generation,
        "CONF_SIGENERGY_ACCESS_TOKEN": "sigenergy_access_token",
        "CONF_SIGENERGY_REFRESH_TOKEN": "sigenergy_refresh_token",
        "CONF_SIGENERGY_TOKEN_EXPIRES_AT": "sigenergy_token_expires_at",
        "_LOGGER": types.SimpleNamespace(
            debug=lambda *args: None,
            info=lambda *args: None,
            warning=lambda *args: None,
        ),
    }
    exec(compile(helper_module, str(source_path), "exec"), namespace)

    asyncio.run(
        namespace["_persist_sigenergy_tokens"](
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_at": "new-expiry",
            }
        )
    )

    assert len(config_entries.updates) == 1
    assert hass.data["power_sync"]["entry-1"]["_skip_reload"] is True

    listener = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_async_options_update_listener"
    )
    listener_module = ast.Module(body=[listener], type_ignores=[])
    ast.fix_missing_locations(listener_module)
    async def _no_stand_down(*_args):
        return False

    namespace.update({
        "HomeAssistant": object,
        "ConfigEntry": object,
        "_stand_down_automation_discharge_if_export_blocked": _no_stand_down,
    })
    exec(compile(listener_module, str(source_path), "exec"), namespace)
    asyncio.run(namespace["_async_options_update_listener"](hass, entry))

    assert config_entries.reloads == []
    assert "_skip_reload" not in hass.data["power_sync"]["entry-1"]


def test_sigenergy_token_refresh_noop_does_not_strand_skip_reload():
    """An unchanged token callback must not leave a stale reload-skip flag."""
    source_path = COMPONENT_ROOT / "__init__.py"
    source = source_path.read_text()
    tree = ast.parse(source)
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    helper = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_persist_sigenergy_tokens"
    )
    helper_module = ast.Module(body=[helper], type_ignores=[])
    ast.fix_missing_locations(helper_module)

    class FakeConfigEntries:
        def __init__(self):
            self.updates = []

        def async_update_entry(self, entry, *, data):
            self.updates.append((entry, data))

    token_data = {
        "sigenergy_access_token": "same-access",
        "sigenergy_refresh_token": "same-refresh",
        "sigenergy_token_expires_at": "same-expiry",
    }
    entry = types.SimpleNamespace(entry_id="entry-1", data=token_data.copy())
    config_entries = FakeConfigEntries()
    hass = types.SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=config_entries,
    )
    namespace = {
        "hass": hass,
        "entry": entry,
        "DOMAIN": "power_sync",
        "CONF_SIGENERGY_ACCESS_TOKEN": "sigenergy_access_token",
        "CONF_SIGENERGY_REFRESH_TOKEN": "sigenergy_refresh_token",
        "CONF_SIGENERGY_TOKEN_EXPIRES_AT": "sigenergy_token_expires_at",
        "_LOGGER": types.SimpleNamespace(debug=lambda *args: None, warning=lambda *args: None),
    }
    exec(compile(helper_module, str(source_path), "exec"), namespace)

    asyncio.run(
        namespace["_persist_sigenergy_tokens"](
            {
                "access_token": "same-access",
                "refresh_token": "same-refresh",
                "expires_at": "same-expiry",
            }
        )
    )

    assert config_entries.updates == []
    assert "_skip_reload" not in hass.data["power_sync"]["entry-1"]


def test_sigenergy_token_refresh_update_failure_clears_skip_reload():
    """A failed token write must not suppress a later real settings update."""
    source_path = COMPONENT_ROOT / "__init__.py"
    tree = ast.parse(source_path.read_text())
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    helper = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_persist_sigenergy_tokens"
    )
    helper_module = ast.Module(body=[helper], type_ignores=[])
    ast.fix_missing_locations(helper_module)

    class FailingConfigEntries:
        def async_update_entry(self, entry, *, data):
            raise RuntimeError("write failed")

    entry = types.SimpleNamespace(entry_id="entry-1", data={})
    hass = types.SimpleNamespace(
        data={"power_sync": {"entry-1": {}}},
        config_entries=FailingConfigEntries(),
    )
    warnings = []
    namespace = {
        "hass": hass,
        "entry": entry,
        "DOMAIN": "power_sync",
        "CONF_SIGENERGY_ACCESS_TOKEN": "sigenergy_access_token",
        "CONF_SIGENERGY_REFRESH_TOKEN": "sigenergy_refresh_token",
        "CONF_SIGENERGY_TOKEN_EXPIRES_AT": "sigenergy_token_expires_at",
        "_LOGGER": types.SimpleNamespace(
            debug=lambda *args: None,
            warning=lambda *args: warnings.append(args),
        ),
    }
    exec(compile(helper_module, str(source_path), "exec"), namespace)

    asyncio.run(
        namespace["_persist_sigenergy_tokens"](
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_at": "new-expiry",
            }
        )
    )

    assert warnings
    assert "_skip_reload" not in hass.data["power_sync"]["entry-1"]


def test_setup_clears_token_refresh_skip_before_registering_listener():
    """A setup-time token write cannot suppress the next real entry update."""
    source_path = COMPONENT_ROOT / "__init__.py"
    source = source_path.read_text()
    tree = ast.parse(source)
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    registration = next(
        node
        for node in setup.body
        if "entry.add_update_listener(_async_options_update_listener)"
        in (ast.get_source_segment(source, node) or "")
    )
    registration_index = setup.body.index(registration)
    cleanup = setup.body[registration_index - 1]
    cleanup_source = ast.get_source_segment(source, cleanup)

    assert cleanup_source is not None
    assert '.pop("_skip_reload", None)' in cleanup_source
    assert not any(isinstance(node, ast.Await) for node in ast.walk(cleanup))


def test_sigenergy_settings_get_prefers_configured_rate_caps_including_zero():
    """Controls shows durable caps while retaining live register diagnostics."""
    source = (COMPONENT_ROOT / "__init__.py").read_text()
    tree = ast.parse(source)
    resolver = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_sigenergy_controls_rate_limit_kw"
    )
    resolver_module = ast.Module(body=[resolver], type_ignores=[])
    ast.fix_missing_locations(resolver_module)
    namespace: dict[str, object] = {}
    exec(compile(resolver_module, str(COMPONENT_ROOT / "__init__.py"), "exec"), namespace)
    resolve = namespace["_sigenergy_controls_rate_limit_kw"]

    assert callable(resolve)
    assert resolve(10.0, 16.8) == 10.0
    assert resolve(0.0, 16.8) == 0.0
    assert resolve(None, 0.0) == 0.0
    assert resolve(None, 19.2) == 19.2

    view = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SigenergySettingsView"
    )
    get = next(
        node
        for node in view.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get"
    )
    get_source = ast.get_source_segment(source, get)

    assert get_source is not None
    assert '"configured_charge_rate_limit_kw": configured_charge_limit_kw' in get_source
    assert '"effective_charge_rate_limit_kw": effective_charge_limit_kw' in get_source
    assert '"configured_discharge_rate_limit_kw": configured_discharge_limit_kw' in get_source
    assert '"effective_discharge_rate_limit_kw": effective_discharge_limit_kw' in get_source


def test_sigenergy_setup_threads_rate_caps_into_restore_and_optimizer():
    """Restart paths retain both hardware restore targets and LP limits."""
    init_source = (COMPONENT_ROOT / "__init__.py").read_text()
    coordinator_source = (COMPONENT_ROOT / "coordinator.py").read_text()

    # Persistent energy coordinator plus every force/restore scratch controller.
    assert init_source.count(
        "configured_charge_rate_limit_kw=entry.data.get("
    ) >= 6
    assert init_source.count(
        "configured_discharge_rate_limit_kw=entry.data.get("
    ) >= 6
    assert "sigenergy_capped_optimizer_limit_w(" in init_source
    assert "saved_max_charge_w," in init_source
    assert "saved_max_discharge_w," in init_source
    assert "configured_charge_rate_limit_kw=configured_charge_rate_limit_kw" in coordinator_source
    assert (
        "configured_discharge_rate_limit_kw=configured_discharge_rate_limit_kw"
        in coordinator_source
    )


def test_sigenergy_optimizer_cap_never_raises_raw_planning_limit():
    source_path = COMPONENT_ROOT / "optimization" / "coordinator.py"
    source = source_path.read_text()
    tree = ast.parse(source)
    helper = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "sigenergy_capped_optimizer_limit_w"
    )
    helper_module = ast.Module(body=[helper], type_ignores=[])
    ast.fix_missing_locations(helper_module)
    namespace: dict[str, object] = {"Any": object}
    exec(compile(helper_module, str(source_path), "exec"), namespace)
    cap = namespace["sigenergy_capped_optimizer_limit_w"]

    assert callable(cap)
    assert cap(3000, 5) == 3000
    assert cap(3000, 10) == 3000
    assert cap(8000, 5) == 5000
    assert cap(8000, 0) == 0
    assert cap(0, 5) == 0
    assert cap(None, 5) == 5000


def test_optimizer_settings_persist_raw_sigenergy_limit_but_apply_cap():
    source = (COMPONENT_ROOT / "optimization" / "coordinator.py").read_text()
    tree = ast.parse(source)
    coordinator = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "OptimizationCoordinator"
    )
    set_settings = next(
        node
        for node in coordinator.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "set_settings"
    )
    method_source = ast.get_source_segment(source, set_settings)

    assert method_source is not None
    assert "raw_config_updates =" in method_source
    assert "sigenergy_capped_optimizer_limit_w(" in method_source
    assert 'raw_config_updates["max_charge_w"]' in method_source
    assert 'raw_config_updates["max_discharge_w"]' in method_source
    assert 'int(settings["max_charge_w"])' in method_source
    assert 'int(settings["max_discharge_w"])' in method_source


def test_sigenergy_settings_validate_complete_payload_before_hardware_writes():
    source_path = COMPONENT_ROOT / "__init__.py"
    source = source_path.read_text()
    tree = ast.parse(source)
    validator = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_validate_sigenergy_settings_payload"
    )
    validator_module = ast.Module(body=[validator], type_ignores=[])
    ast.fix_missing_locations(validator_module)
    namespace: dict[str, object] = {"Any": object}
    exec(compile(validator_module, str(source_path), "exec"), namespace)
    validate = namespace["_validate_sigenergy_settings_payload"]

    assert callable(validate)
    assert validate(
        {
            "backup_reserve": "20",
            "charge_rate_limit_kw": "5",
            "discharge_rate_limit_kw": 8,
            "export_limit_kw": None,
        }
    ) == (
        {
            "backup_reserve": 20,
            "charge_rate_limit_kw": 5.0,
            "discharge_rate_limit_kw": 8.0,
            "export_limit_kw": None,
        },
        None,
    )
    assert validate(
        {"charge_rate_limit_kw": 5, "discharge_rate_limit_kw": "invalid"}
    )[0] == {}

    view = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SigenergySettingsView"
    )
    post = next(
        node
        for node in view.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "post"
    )
    post_source = ast.get_source_segment(source, post)
    assert post_source is not None
    validation_index = post_source.index("_validate_sigenergy_settings_payload(body)")
    hardware_write_indexes = [
        post_source.index("controller.set_backup_reserve"),
        post_source.index("controller.apply_configured_charge_rate_limit"),
        post_source.index("controller.apply_configured_discharge_rate_limit"),
        post_source.index("controller.apply_configured_export_limit"),
    ]
    assert validation_index < min(hardware_write_indexes)


def test_sigenergy_restore_failure_keeps_force_state_active():
    """The restore service must clear state only after hardware success."""
    source = (COMPONENT_ROOT / "__init__.py").read_text()
    tree = ast.parse(source)
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    restore = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_restore_normal"
    )
    restore_source = ast.get_source_segment(source, restore)
    assert restore_source is not None
    failure_index = restore_source.index('else:\n                        _LOGGER.warning("Sigenergy restore_normal failed")')
    failure_return_index = restore_source.index("return", failure_index)
    state_clear_index = restore_source.index(
        'force_discharge_state["active"] = False',
        failure_index,
    )
    assert failure_index < failure_return_index < state_clear_index


def test_sigenergy_restore_failure_schedules_bounded_retry():
    """A partial restore must retry while preserving active force state."""
    source = (COMPONENT_ROOT / "__init__.py").read_text()
    tree = ast.parse(source)
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    restore = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "handle_restore_normal"
    )
    restore_source = ast.get_source_segment(source, restore)

    assert restore_source is not None
    assert "def _schedule_sigenergy_restore_retry" in restore_source
    assert "if restore_retry_count >= 3:" in restore_source
    assert '"_restore_retry": next_retry' in restore_source
    assert '"_native_control": sigenergy_native_control' in restore_source
    assert 'if source != "optimizer" and not (' in restore_source
    assert 'if source == "optimizer":\n                            raise HomeAssistantError(' in restore_source
    failure_index = restore_source.index(
        'else:\n                        _LOGGER.warning("Sigenergy restore_normal failed")'
    )
    retry_index = restore_source.index(
        '_schedule_sigenergy_restore_retry("hardware restore returned false")',
        failure_index,
    )
    failure_return_index = restore_source.index("return", retry_index)
    assert failure_index < retry_index < failure_return_index


def test_sigenergy_self_consumption_failure_propagates_to_optimizer():
    """The HA service must raise so the optimizer wrapper can retry."""
    source = (COMPONENT_ROOT / "__init__.py").read_text()
    tree = ast.parse(source)
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
    )
    handler = next(
        node
        for node in ast.walk(setup)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "handle_set_self_consumption"
    )
    handler_source = ast.get_source_segment(source, handler)

    assert handler_source is not None
    sigenergy_index = handler_source.index(
        "is_sigenergy = bool(entry.data.get(CONF_SIGENERGY_STATION_ID))"
    )
    sigenergy_source = handler_source[sigenergy_index:]
    assert "Sigenergy self-consumption restore failed" in sigenergy_source
    assert "Sigenergy self-consumption coordinator/controller unavailable" in sigenergy_source
    assert "except HomeAssistantError:\n                raise" in sigenergy_source


def test_optimizer_restore_failure_retains_force_state_and_action_marker():
    """Failed Sigenergy cleanup must remain retryable on the next optimizer cycle."""
    source = (COMPONENT_ROOT / "optimization" / "coordinator.py").read_text()

    reserve_log = "Optimizer: Force-discharge reserve restore failed; "
    reserve_index = source.index(reserve_log)
    reserve_section = source[reserve_index - 1400:reserve_index + 700]
    assert "restore_success = await battery.restore_normal()" in reserve_section
    assert "if restore_success is False:" in reserve_section
    assert reserve_section.index("if restore_success is False:") < reserve_section.index(
        "self._clear_optimizer_force_state()"
    )
    assert 'self._last_executed_action = "self_consumption"' not in reserve_section[
        reserve_section.index("if restore_success is False:"):
        reserve_section.index("self._clear_optimizer_force_state()")
    ]

    cancel_log = "Optimizer: Restore after canceling force %s failed; "
    cancel_index = source.index(cancel_log)
    # Anchor on the cancel branch itself: a fixed window broke when the
    # restore call grew (f432653 added keep_reserve), though behaviour held.
    cancel_start = source.rindex('"Optimizer: LP changed mind', 0, cancel_index)
    cancel_section = source[cancel_start:cancel_index + 500]
    assert "optimizer_force_snapshot = dict(self._optimizer_force_state)" in cancel_section
    # Plain restore, or keep_reserve when a Tesla EV hold follows (ticket 480).
    assert "await battery.restore_normal()" in cancel_section
    assert "self._optimizer_force_state = optimizer_force_snapshot" in cancel_section
    # The snapshot is taken before the restore, and the failure branch returns
    # before the action marker can move on.
    assert cancel_section.index("optimizer_force_snapshot = dict(") < cancel_section.index(
        "restore_success = ("
    )
    failure = cancel_section[cancel_section.index("if restore_success is False:"):]
    assert "return" in failure[:failure.index(cancel_log)+len(cancel_log)+200]
    assert "self._last_executed_action" not in failure[:failure.index(cancel_log)]


def test_sigenergy_settings_get_keeps_configured_cap_visible_during_curtailment():
    """Controls must not replace the durable cap with the temporary live 0 kW.

    Sigenergy curtailment writes zero to the physical export-limit register.
    The existing mobile client renders ``export_limit_kw`` as the Controls
    value, so that field must prefer the configured site cap while exposing
    the live register separately for diagnostics.
    """
    source = (COMPONENT_ROOT / "__init__.py").read_text()
    tree = ast.parse(source)
    resolver = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_sigenergy_controls_export_limit_kw"
    )
    resolver_module = ast.Module(body=[resolver], type_ignores=[])
    ast.fix_missing_locations(resolver_module)
    namespace: dict[str, object] = {}
    exec(compile(resolver_module, str(COMPONENT_ROOT / "__init__.py"), "exec"), namespace)
    resolve = namespace["_sigenergy_controls_export_limit_kw"]

    assert callable(resolve)
    assert resolve(5.0, 0.0) == 5.0
    assert resolve(0.0, 16.8) == 0.0
    assert resolve(None, 16.8) == 16.8
    assert resolve(5.0, None) == 5.0

    view = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SigenergySettingsView"
    )
    get = next(
        node
        for node in view.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get"
    )
    get_source = ast.get_source_segment(source, get)

    assert get_source is not None
    assert "configured_export_limit_kw = entry.data.get(" in get_source
    assert "CONF_SIGENERGY_EXPORT_LIMIT_KW" in get_source
    assert '"effective_export_limit_kw": effective_export_limit_kw' in get_source
    assert '"export_limit_kw": _sigenergy_controls_export_limit_kw(' in get_source
