"""FoxESS PQ1 (Stackable AIO / PowerQ) Modbus support.

The PQ1 answers the H3 Smart detection probes (37612 readable, 41001-41006
invalid) but uses a different map: SOC at 31024, battery power S32
39237-39238, grid CT S32 31049-31050 (positive import), PV1-PV4 S32
39279-39286 and a bitfield remote enable word at 46001. Local writes to its
work-mode register are acknowledged but not applied, so PowerSync must
control it only through remote active power and must never write its
settings registers.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
from pathlib import Path
import sys
import types

import pytest


ROOT = Path(__file__).resolve().parent.parent
COMPONENT_ROOT = ROOT / "custom_components" / "power_sync"
COORDINATOR_PATH = COMPONENT_ROOT / "coordinator.py"

SETTINGS_REGISTERS = {41000, 41001, 41002, 41003, 41004, 41005, 41006,
                      41007, 41008, 41009, 41010, 41011, 46607, 46608,
                      46609, 46610, 46611, 49203}


def _snapshot_modules() -> dict[str, types.ModuleType]:
    return {
        name: module
        for name, module in sys.modules.items()
        if name == "pymodbus"
        or name.startswith("pymodbus.")
        or name == "power_sync"
        or name.startswith("power_sync.")
    }


def _restore_modules(snapshot: dict[str, types.ModuleType]) -> None:
    for name in list(sys.modules):
        if (
            name == "pymodbus"
            or name.startswith("pymodbus.")
            or name == "power_sync"
            or name.startswith("power_sync.")
        ):
            sys.modules.pop(name, None)
    sys.modules.update(snapshot)


def _write_fake_pymodbus(root: Path) -> None:
    package = root / "pymodbus"
    client = package / "client"
    framer = package / "framer"
    client.mkdir(parents=True)
    framer.mkdir(parents=True)
    (package / "__init__.py").write_text('__version__ = "3.10.0"\n', encoding="utf-8")
    (client / "__init__.py").write_text(
        "from pymodbus.client.tcp import AsyncModbusTcpClient\n"
        "from pymodbus.client.serial import AsyncModbusSerialClient\n",
        encoding="utf-8",
    )
    (framer / "__init__.py").write_text(
        "class FramerType:\n    SOCKET = 'socket'\n", encoding="utf-8"
    )
    (package / "exceptions.py").write_text(
        "class ModbusException(Exception):\n    pass\n", encoding="utf-8"
    )
    for name, cls in (("tcp", "AsyncModbusTcpClient"), ("serial", "AsyncModbusSerialClient")):
        (client / f"{name}.py").write_text(
            "from pymodbus.framer import FramerType\n\n"
            f"class {cls}:\n"
            "    def __init__(self, **kwargs):\n"
            "        self.kwargs = kwargs\n\n"
            "    async def connect(self):\n"
            "        return True\n\n"
            "    def close(self):\n"
            "        pass\n\n"
            "    async def read_input_registers(self, address, count=1, slave=None):\n"
            "        return None\n",
            encoding="utf-8",
        )


@pytest.fixture()
def foxess(tmp_path: Path, monkeypatch):
    """Import power_sync.inverters.foxess against a fake pymodbus."""
    snapshot = _snapshot_modules()
    original_path = list(sys.path)
    try:
        _restore_modules({})
        _write_fake_pymodbus(tmp_path)
        sys.path.insert(0, str(tmp_path))
        power_sync = types.ModuleType("power_sync")
        power_sync.__path__ = [str(COMPONENT_ROOT)]
        sys.modules["power_sync"] = power_sync
        inverters = types.ModuleType("power_sync.inverters")
        inverters.__path__ = [str(COMPONENT_ROOT / "inverters")]
        sys.modules["power_sync.inverters"] = inverters
        module = importlib.import_module("power_sync.inverters.foxess")

        async def no_sleep(_seconds):
            return None

        monkeypatch.setattr(module.asyncio, "sleep", no_sleep)
        yield module
    finally:
        sys.path[:] = original_path
        _restore_modules(snapshot)


def _ascii(name: str, *, packed: bool = False) -> dict[int, int]:
    """Holding-register bank entries for a model string at 30000."""
    if packed:
        padded = name + " " * (len(name) % 2)
        words = [(ord(padded[i]) << 8) | ord(padded[i + 1]) for i in range(0, len(padded), 2)]
    else:
        words = [ord(c) for c in name]
    words += [0x20] * (15 - len(words))
    return {30000 + i: w for i, w in enumerate(words)}


def _u32(value: int) -> tuple[int, int]:
    value &= 0xFFFFFFFF
    return (value >> 16) & 0xFFFF, value & 0xFFFF


class Bank:
    """Holding registers keyed by address; missing addresses fail to read."""

    def __init__(self, holding: dict[int, int], input_regs: dict[int, int] | None = None):
        self.holding = dict(holding)
        self.input = dict(input_regs or {})
        self.writes: list[tuple[int, object]] = []

    def attach(self, controller) -> None:
        async def read_holding(address: int, count: int = 1):
            if any(address + i not in self.holding for i in range(count)):
                return None
            return [self.holding[address + i] for i in range(count)]

        async def read_input(address: int, count: int = 1):
            if any(address + i not in self.input for i in range(count)):
                return None
            return [self.input[address + i] for i in range(count)]

        async def write_one(address: int, value: int):
            self.writes.append((address, value))
            self.holding[address] = value
            return True

        async def write_many(address: int, values: list[int]):
            self.writes.append((address, list(values)))
            for i, value in enumerate(values):
                self.holding[address + i] = value
            return True

        controller._read_holding_registers = read_holding
        controller._read_input_registers = read_input
        controller._write_holding_register = write_one
        controller._write_holding_registers = write_many

    def written_addresses(self) -> set[int]:
        return {address for address, _ in self.writes}


def _pq1_bank(overrides: dict[int, int] | None = None) -> dict[int, int]:
    bank = {
        **_ascii("PQ1-10.0"),
        31020: 2048,            # 204.8 V
        31021: 0,
        31024: 55,              # SOC %
        37612: 55,              # answers the H3 Pro/Smart probe
        37624: 98,              # SOH
        37635: 1000,            # 10.00 kWh nominal
        41000: 0,
        41007: 500,
        41008: 500,
        41009: 10,
        41010: 100,
        41011: 15,
        46001: 12,              # remote control disabled, target bits 3:2 = 3
        46002: 0,
        46003: 0,
        46004: 0,
        49203: 1,               # Self Use
        32005: 34,              # 3.4 kWh charged today
        32008: 21,              # 2.1 kWh discharged today
    }
    for low, value in ((39238, -2500), (31050, 1200), (39280, 3000), (39282, 1500),
                       (39284, 0), (39286, -1)):
        high_word, low_word = _u32(value)
        bank[low - 1] = high_word
        bank[low] = low_word
    bank.update(overrides or {})
    return bank


def _controller(foxess, bank: Bank, model_family: str | None = "PQ1"):
    controller = foxess.FoxESSController(host="192.0.2.10", model_family=model_family)
    bank.attach(controller)
    return controller


def test_model_name_decoding_and_pq1_match(foxess):
    assert foxess.decode_model_name(list(_ascii("PQ1-10.0").values())) == "PQ1-10.0"
    assert foxess.decode_model_name(list(_ascii("PQ1-8.0", packed=True).values())) == "PQ1-8.0"
    assert foxess.decode_model_name([0x20] + [ord(c) for c in "H3-10.0-E"]) == "H3-10.0-E"
    for name in ("PQ1-10.0", "PQ1-8.0", "PQ1-10.0-AC", "PQ1-6.0-P", "pq1-5.0"):
        assert foxess.is_pq1_model_name(name), name
    for name in ("", None, "H3-10.0-Smart", "P1-5.0-E", "H1-5.0-E-G2", "PQ1"):
        assert not foxess.is_pq1_model_name(name), name


def test_detect_model_identifies_pq1_before_h3_smart_probe(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank, model_family=None)

    family = asyncio.run(controller.detect_model())

    assert family is foxess.FoxESSModelFamily.PQ1
    assert controller._register_map is foxess.REGISTER_MAPS[foxess.FoxESSModelFamily.PQ1]
    assert bank.writes == []


def test_detect_model_without_pq1_name_keeps_existing_probe_order(foxess):
    # Unreadable model block: unchanged probing (this is how a PQ1 was
    # previously misread as an H3 Smart).
    no_name = {k: v for k, v in _pq1_bank().items() if not 30000 <= k < 30015}
    controller = _controller(foxess, Bank(no_name), model_family=None)
    assert asyncio.run(controller.detect_model()) is foxess.FoxESSModelFamily.H3_SMART

    smart = {**no_name, **_ascii("H3-10.0-Smart")}
    controller = _controller(foxess, Bank(smart), model_family=None)
    assert asyncio.run(controller.detect_model()) is foxess.FoxESSModelFamily.H3_SMART

    pro = {**smart, **_ascii("H3-PRO-15.0"), 41001: 0}
    controller = _controller(foxess, Bank(pro), model_family=None)
    assert asyncio.run(controller.detect_model()) is foxess.FoxESSModelFamily.H3_PRO


def test_pq1_status_decodes_signed_32bit_telemetry_without_writes(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)

    state = asyncio.run(controller.get_status())
    attrs = state.attributes

    assert state.status == foxess.InverterStatus.ONLINE
    assert attrs["model_family"] == "PQ1"
    assert attrs["model_name"] == "PQ1-10.0"
    assert attrs["battery_soc"] == 55
    assert attrs["battery_power_kw"] == pytest.approx(-2.5)   # charging
    assert attrs["grid_power_kw"] == pytest.approx(1.2)       # import, not inverted
    assert attrs["pv1_power_kw"] == pytest.approx(3.0)
    assert attrs["pv2_power_kw"] == pytest.approx(1.5)
    assert attrs["pv3_power_kw"] == pytest.approx(0.0)
    assert attrs["pv4_power_kw"] == pytest.approx(0.0)        # -1 W idle clamped
    assert attrs["pv_power_kw"] == pytest.approx(4.5)
    # Load = PV + grid import + battery (charging is negative).
    assert attrs["load_power_kw"] == pytest.approx(4.5 + 1.2 - 2.5)
    assert attrs["battery_voltage_v"] == pytest.approx(204.8)
    assert attrs["soh"] == 98
    assert attrs["nominal_energy_kwh"] == pytest.approx(10.0)
    assert attrs["min_soc"] == 15
    assert attrs["max_charge_current_a"] == pytest.approx(50.0)
    assert attrs["work_mode"] == 1
    assert attrs["work_mode_name"] == "Self Use"
    assert attrs["remote_idle_hold_active"] is False
    assert asyncio.run(controller.get_energy_summary()) == {
        "charge_today_kwh": pytest.approx(3.4),
        "discharge_today_kwh": pytest.approx(2.1),
    }
    assert bank.writes == []


def test_stored_h3_smart_family_switches_to_pq1_map(foxess, caplog):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank, model_family="H3-Smart")

    with caplog.at_level(logging.WARNING):
        state = asyncio.run(controller.get_status())

    assert controller._model_family is foxess.FoxESSModelFamily.PQ1
    assert state.attributes["grid_power_kw"] == pytest.approx(1.2)
    assert "identifies as PQ1-10.0" in caplog.text
    # The identity check runs once per controller.
    reads_before = dict(bank.holding)
    asyncio.run(controller.get_status())
    assert bank.holding == reads_before


def test_stored_non_pq1_family_is_unchanged(foxess):
    holding = {
        **_ascii("H3-10.0-Smart"),
        37612: 60,
    }
    controller = _controller(foxess, Bank(holding), model_family="H3-Smart")
    asyncio.run(controller._ensure_model_identity())
    assert controller._model_family is foxess.FoxESSModelFamily.H3_SMART


@pytest.mark.parametrize(
    ("method", "expected_word", "expected_power"),
    [
        ("force_charge", 0x0001, -2500),     # AC target
        ("force_discharge", 0x0009, 2500),   # Grid CT target
    ],
)
def test_pq1_force_uses_remote_bits_and_restores_installer_target(
    foxess, method, expected_word, expected_power
):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)

    assert asyncio.run(
        getattr(controller, method)(duration_minutes=5, power_w=2500, min_timeout_seconds=600)
    ) is True

    assert bank.holding[46001] == expected_word
    assert bank.holding[46002] == 600
    assert (bank.holding[46003], bank.holding[46004]) == _u32(expected_power)
    assert not bank.written_addresses() & SETTINGS_REGISTERS

    assert asyncio.run(controller.restore_normal()) is True
    assert bank.holding[46001] == 12          # installer target restored, disabled
    assert not bank.written_addresses() & SETTINGS_REGISTERS


def test_pq1_remote_word_preserves_unowned_bits(foxess):
    bank = Bank(_pq1_bank({46001: 0x0102}))
    controller = _controller(foxess, bank)

    assert asyncio.run(controller.force_discharge(duration_minutes=5, power_w=1000)) is True
    assert bank.holding[46001] == 0x010B
    assert asyncio.run(controller.restore_normal()) is True
    assert bank.holding[46001] == 0x0102


def test_pq1_release_without_baseline_only_clears_enable_bit(foxess):
    bank = Bank(_pq1_bank({46001: 0x000D}))
    controller = _controller(foxess, bank)

    assert asyncio.run(controller.restore()) is True
    assert bank.writes == [(46001, 0x000C)]


def test_pq1_unreadable_remote_word_sends_no_command(foxess):
    holding = _pq1_bank()
    del holding[46001]
    bank = Bank(holding)
    controller = _controller(foxess, bank)

    assert asyncio.run(controller.force_charge(duration_minutes=5, power_w=2000)) is False
    assert 46003 not in bank.written_addresses()
    assert not bank.written_addresses() & SETTINGS_REGISTERS


def test_pq1_idle_hold_is_zero_watt_battery_target_with_keepalive(foxess, monkeypatch):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    clock = [1000.0]
    monkeypatch.setattr(foxess.time, "monotonic", lambda: clock[0])

    assert asyncio.run(controller.set_backup_mode()) is True
    assert bank.holding[46001] == 0x0005
    assert bank.holding[46002] == foxess.PQ1_IDLE_HOLD_TIMEOUT_SECONDS
    assert (bank.holding[46003], bank.holding[46004]) == (0, 0)
    assert controller._remote_hold_active is True
    assert not bank.written_addresses() & SETTINGS_REGISTERS

    # Not due yet: no rewrite.
    writes = len(bank.writes)
    clock[0] += foxess.PQ1_IDLE_HOLD_REFRESH_SECONDS - 1
    assert asyncio.run(controller.refresh_remote_idle_hold()) is None
    assert len(bank.writes) == writes

    # Due: the full command is rewritten before the watchdog expires.
    clock[0] += 1
    assert asyncio.run(controller.refresh_remote_idle_hold()) is True
    assert len(bank.writes) > writes
    assert controller._remote_hold_written_at == clock[0]

    assert asyncio.run(controller.restore_work_mode_from_idle()) is True
    assert bank.holding[46001] == 12
    assert controller._remote_hold_active is False
    assert asyncio.run(controller.refresh_remote_idle_hold()) is None
    assert not bank.written_addresses() & SETTINGS_REGISTERS


def test_pq1_failed_keepalive_stays_active_for_retry(foxess, monkeypatch):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    clock = [50.0]
    monkeypatch.setattr(foxess.time, "monotonic", lambda: clock[0])
    assert asyncio.run(controller.set_backup_mode()) is True

    async def reject(*_args, **_kwargs):
        return False

    controller._write_remote_control = reject
    clock[0] += foxess.PQ1_IDLE_HOLD_REFRESH_SECONDS
    assert asyncio.run(controller.refresh_remote_idle_hold()) is False
    assert controller._remote_hold_active is True
    assert controller.remote_idle_hold_due() is True


def test_pq1_failed_initial_idle_hold_releases_remote_control(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)

    async def reject(*_args, **_kwargs):
        return False

    controller._write_remote_control = reject
    assert asyncio.run(controller.set_backup_mode()) is False
    assert controller._remote_hold_active is False
    assert bank.holding[46001] == 12


def test_failed_idle_release_is_not_renewed_by_keepalive(foxess, monkeypatch):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    clock = [10.0]
    monkeypatch.setattr(foxess.time, "monotonic", lambda: clock[0])
    assert asyncio.run(controller.set_backup_mode()) is True

    async def reject_write(address: int, value: int):
        return False

    controller._write_holding_register = reject_write
    assert asyncio.run(controller.restore_work_mode_from_idle()) is False
    clock[0] += foxess.PQ1_IDLE_HOLD_REFRESH_SECONDS * 2
    assert controller.remote_idle_hold_due() is False
    assert asyncio.run(controller.refresh_remote_idle_hold()) is None


def test_force_command_replaces_idle_hold(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    assert asyncio.run(controller.set_backup_mode()) is True
    assert asyncio.run(controller.force_charge(duration_minutes=5, power_w=3000)) is True
    assert controller._remote_hold_active is False
    assert bank.holding[46001] == 0x0001
    assert asyncio.run(controller.restore_normal()) is True
    assert bank.holding[46001] == 12


def test_pq1_settings_writes_are_refused(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)

    assert asyncio.run(controller.set_work_mode(2)) is False
    assert asyncio.run(controller.set_backup_reserve(30)) is False
    assert asyncio.run(controller.set_charge_rate_limit(20)) is False
    assert asyncio.run(controller.set_discharge_rate_limit(20)) is False
    assert asyncio.run(controller.get_backup_reserve()) == 15
    assert bank.writes == []


def test_h3_smart_remote_enable_still_writes_whole_register(foxess):
    holding = {46001: 0, 46002: 0, 46003: 0, 46004: 0}
    bank = Bank(holding)
    controller = _controller(foxess, bank, model_family="H3-Smart")
    controller._identity_checked = True

    assert asyncio.run(controller.force_discharge(duration_minutes=5, power_w=1000)) is True
    assert bank.holding[46001] == foxess.REMOTE_CONTROL_GRID
    assert asyncio.run(controller.restore()) is True
    assert bank.holding[46001] == 0


def test_32bit_pv_power_positive_values_unchanged_and_negative_clamped(foxess):
    holding = {}
    for low, value in ((39280, 6123), (39282, 70000), (39284, -3)):
        holding[low - 1], holding[low] = _u32(value)
    controller = _controller(foxess, Bank(holding), model_family="H3-Smart")

    assert asyncio.run(controller._read_pv_power_kw(39280, 1000))[0] == pytest.approx(6.123)
    assert asyncio.run(controller._read_pv_power_kw(39282, 1000))[0] == pytest.approx(70.0)
    assert asyncio.run(controller._read_pv_power_kw(39284, 1000))[0] == 0


def _coordinator_method(name: str) -> ast.AsyncFunctionDef:
    tree = ast.parse(COORDINATOR_PATH.read_text())
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "FoxESSEnergyCoordinator":
            for member in node.body:
                if isinstance(member, ast.AsyncFunctionDef) and member.name == name:
                    return member
    raise AssertionError(f"FoxESSEnergyCoordinator.{name} not found")


def test_coordinator_poll_refreshes_idle_hold_inside_modbus_lock():
    update = _coordinator_method("_async_update_data")
    lock_blocks = [
        node for node in ast.walk(update)
        if isinstance(node, ast.AsyncWith)
        and any("_modbus_lock" in ast.unparse(item.context_expr) for item in node.items)
    ]
    assert lock_blocks, "poll must hold the Modbus lock"
    body = "\n".join(ast.unparse(stmt) for stmt in lock_blocks[0].body)
    assert "self._refresh_foxess_idle_hold()" in body


def _coordinator_helpers() -> dict:
    tree = ast.parse(COORDINATOR_PATH.read_text())
    methods = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "FoxESSEnergyCoordinator":
            methods = [
                member for member in node.body
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                and member.name in {
                    "_refresh_foxess_idle_hold",
                    "_foxess_monitoring_mode_active",
                    "_abandon_foxess_idle_hold",
                    "restore_curtailment",
                }
            ]
    assert len(methods) == 4
    cls = ast.ClassDef(
        name="Coordinator", bases=[], keywords=[], body=methods, decorator_list=[]
    )
    module = ast.Module(body=[cls], type_ignores=[])
    ast.fix_missing_locations(module)
    namespace: dict = {
        "_LOGGER": logging.getLogger("test"),
        "CONF_MONITORING_MODE": "monitoring_mode",
    }
    exec(compile(module, str(COORDINATOR_PATH), "exec"), namespace)
    return namespace


class _Hold:
    def __init__(self, due: bool):
        self.due = due
        self.calls = 0
        self.abandoned = 0

    def remote_idle_hold_due(self):
        return self.due

    def abandon_remote_idle_hold(self):
        self.abandoned += 1
        self.due = False

    async def refresh_remote_idle_hold(self):
        self.calls += 1
        return True


def _coordinator(namespace: dict, controller, *, monitoring: bool):
    entry = types.SimpleNamespace(options={"monitoring_mode": monitoring}, data={})
    hass = types.SimpleNamespace(
        config_entries=types.SimpleNamespace(async_get_entry=lambda _id: entry)
    )
    coordinator = namespace["Coordinator"]()
    coordinator._controller = controller
    coordinator._entry_id = "entry"
    coordinator.hass = hass
    return coordinator


def test_coordinator_refresh_respects_monitoring_mode_and_due_state():
    namespace = _coordinator_helpers()

    due = _Hold(due=True)
    asyncio.run(_coordinator(namespace, due, monitoring=False)._refresh_foxess_idle_hold())
    assert due.calls == 1

    monitored = _Hold(due=True)
    asyncio.run(_coordinator(namespace, monitored, monitoring=True)._refresh_foxess_idle_hold())
    assert monitored.calls == 0
    assert monitored.abandoned == 1
    # Leaving Monitoring Mode must not revive the abandoned hold.
    asyncio.run(_coordinator(namespace, monitored, monitoring=False)._refresh_foxess_idle_hold())
    assert monitored.calls == 0

    not_due = _Hold(due=False)
    asyncio.run(_coordinator(namespace, not_due, monitoring=False)._refresh_foxess_idle_hold())
    assert not_due.calls == 0
    assert not_due.abandoned == 0

    # A hold displaced by curtailment is not "due" but is still abandoned.
    displaced = _Hold(due=False)
    asyncio.run(_coordinator(namespace, displaced, monitoring=True)._refresh_foxess_idle_hold())
    assert displaced.abandoned == 1

    # Cloud/entity controllers have no hold primitive.
    asyncio.run(
        _coordinator(namespace, object(), monitoring=False)._refresh_foxess_idle_hold()
    )


def test_abandoned_hold_is_not_renewed_and_writes_nothing(foxess, monkeypatch):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    clock = [0.0]
    monkeypatch.setattr(foxess.time, "monotonic", lambda: clock[0])
    assert asyncio.run(controller.set_backup_mode()) is True
    writes = len(bank.writes)

    controller.abandon_remote_idle_hold()
    clock[0] += foxess.PQ1_IDLE_HOLD_REFRESH_SECONDS * 3
    assert asyncio.run(controller.refresh_remote_idle_hold()) is None
    assert len(bank.writes) == writes


def test_curtailment_suspends_and_restores_idle_hold(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    assert asyncio.run(controller.set_backup_mode()) is True

    assert asyncio.run(controller.curtail()) is True
    assert bank.holding[46001] == foxess.REMOTE_CONTROL_GRID
    assert controller._remote_hold_active is False

    assert asyncio.run(controller.restore()) is True
    assert bank.holding[46001] == foxess.REMOTE_CONTROL_BATTERY
    assert (bank.holding[46003], bank.holding[46004]) == (0, 0)
    assert controller._remote_hold_active is True

    assert asyncio.run(controller.restore_work_mode_from_idle()) is True
    assert bank.holding[46001] == 12


def test_idle_exit_during_curtailment_keeps_curtailment(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    assert asyncio.run(controller.set_backup_mode()) is True
    assert asyncio.run(controller.curtail()) is True
    writes = len(bank.writes)

    assert asyncio.run(controller.restore_work_mode_from_idle()) is True
    assert len(bank.writes) == writes
    assert bank.holding[46001] == foxess.REMOTE_CONTROL_GRID

    # Curtailment restore now releases instead of resuming the ended hold.
    assert asyncio.run(controller.restore()) is True
    assert bank.holding[46001] == 12
    assert controller._remote_hold_active is False


def test_release_restores_watchdog_and_target_but_keeps_new_bits(foxess):
    bank = Bank(_pq1_bank({46002: 300}))
    controller = _controller(foxess, bank)
    assert asyncio.run(controller.force_charge(duration_minutes=5, power_w=2000)) is True
    assert bank.holding[46002] == 600
    bank.holding[46001] |= 0x0100   # another bit changed while active

    assert asyncio.run(controller.restore_normal()) is True
    assert bank.holding[46001] == 0x010C
    assert bank.holding[46002] == 300


def test_release_after_restart_uses_default_target(foxess):
    # A new controller (HA restart) finds PowerSync's grid target active.
    bank = Bank(_pq1_bank({46001: 0x0009}))
    controller = _controller(foxess, bank)
    assert asyncio.run(controller.restore_normal()) is True
    assert bank.holding[46001] == 12
    assert 46002 not in bank.written_addresses()


def test_identity_check_retries_failed_reads(foxess):
    holding = _pq1_bank()
    name_block = {k: v for k, v in holding.items() if 30000 <= k < 30015}
    for k in name_block:
        del holding[k]
    bank = Bank(holding)
    controller = _controller(foxess, bank, model_family="H3-Smart")

    asyncio.run(controller._ensure_model_identity())
    assert controller._identity_checked is False
    bank.holding.update(name_block)
    asyncio.run(controller._ensure_model_identity())
    assert controller._model_family is foxess.FoxESSModelFamily.PQ1
    assert controller._identity_checked is True

    unreadable = _controller(foxess, Bank({}), model_family="KH")
    for _ in range(foxess.MODEL_IDENTITY_MAX_ATTEMPTS):
        asyncio.run(unreadable._ensure_model_identity())
    assert unreadable._identity_checked is True
    assert unreadable._model_family is foxess.FoxESSModelFamily.KH


def test_pq1_status_reports_settings_not_writable(foxess):
    controller = _controller(foxess, Bank(_pq1_bank()))
    assert asyncio.run(controller.get_status()).attributes["settings_writable"] is False
    smart = _controller(foxess, Bank({**_ascii("H3-10.0-Smart"), 37612: 50}), model_family="H3-Smart")
    assert asyncio.run(smart.get_status()).attributes["settings_writable"] is True


def test_curtailment_restore_keeps_a_later_idle_hold(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    assert asyncio.run(controller.curtail()) is True
    assert asyncio.run(controller.set_backup_mode()) is True
    writes = len(bank.writes)

    assert asyncio.run(controller.restore()) is True
    assert len(bank.writes) == writes
    assert bank.holding[46001] == foxess.REMOTE_CONTROL_BATTERY
    assert controller._remote_hold_active is True


def test_abandon_drops_hold_displaced_by_curtailment(foxess):
    bank = Bank(_pq1_bank())
    controller = _controller(foxess, bank)
    assert asyncio.run(controller.set_backup_mode()) is True
    assert asyncio.run(controller.curtail()) is True

    controller.abandon_remote_idle_hold()
    assert asyncio.run(controller.restore()) is True
    assert bank.holding[46001] == 12
    assert controller._remote_hold_active is False


def test_coordinator_curtailment_restore_abandons_hold_in_monitoring_mode():
    namespace = _coordinator_helpers()
    events: list[str] = []

    class Controller:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def abandon_remote_idle_hold(self):
            events.append("abandon")

        async def restore(self):
            events.append("restore")
            return True

    coordinator = _coordinator(namespace, Controller(), monitoring=True)
    coordinator._modbus_lock = asyncio.Lock()
    assert asyncio.run(coordinator.restore_curtailment()) is True
    assert events == ["abandon", "restore"]

    events.clear()
    coordinator = _coordinator(namespace, Controller(), monitoring=False)
    coordinator._modbus_lock = asyncio.Lock()
    assert asyncio.run(coordinator.restore_curtailment()) is True
    assert events == ["restore"]
