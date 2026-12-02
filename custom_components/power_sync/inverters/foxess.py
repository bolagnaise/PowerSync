"""FoxESS inverter/battery controller via Modbus TCP or RS485 serial.

Supports FoxESS model families: H1, H3, H3-Pro, H3 Smart, KH (plus rebrands)
and the PQ1 (Stackable AIO / PowerQ) single-phase hybrid.
Control includes force charge/discharge, work mode switching, backup reserve, and solar curtailment.
PQ1 control is limited to the remote active-power registers (see REGISTER_MAPS).

Reference: https://github.com/nathanmarlor/foxess_modbus
"""
import asyncio
import logging
import re
import sys
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

_LOGGER = logging.getLogger(__name__)

_FOXESS_MODBUS_VENDOR_PYMODBUS = "/foxess_modbus/vendor/pymodbus/"


def _is_foxess_modbus_vendor_module(module: Any) -> bool:
    """Return True when a pymodbus module came from foxess_modbus' vendored copy."""
    module_file = getattr(module, "__file__", "")
    if not module_file:
        return False
    return _FOXESS_MODBUS_VENDOR_PYMODBUS in str(module_file).replace("\\", "/")


def _is_foxess_modbus_vendor_path(path: str) -> bool:
    return _FOXESS_MODBUS_VENDOR_PYMODBUS in str(path).replace("\\", "/")


def _purge_foxess_modbus_vendor_pymodbus() -> None:
    """Remove foxess_modbus vendored pymodbus modules before direct Modbus imports.

    foxess_modbus vendors pymodbus 3.6.x and can leave submodules such as
    pymodbus.framer in sys.modules. Mixing those with Home Assistant's current
    pymodbus package breaks imports before PowerSync can start direct TCP mode.
    """
    removed = [
        name
        for name, module in list(sys.modules.items())
        if (name == "pymodbus" or name.startswith("pymodbus."))
        and _is_foxess_modbus_vendor_module(module)
    ]
    for name in removed:
        sys.modules.pop(name, None)

    if removed:
        _LOGGER.debug(
            "Removed foxess_modbus vendored pymodbus modules before FoxESS direct Modbus import: %s",
            ", ".join(sorted(removed)),
        )


def _import_async_modbus_tcp_client():
    """Import the TCP client without retaining foxess_modbus vendored sys.path entries."""
    _purge_foxess_modbus_vendor_pymodbus()
    original_path = list(sys.path)
    sys.path[:] = [
        path for path in sys.path if not _is_foxess_modbus_vendor_path(path)
    ]
    try:
        from pymodbus.client.tcp import AsyncModbusTcpClient as client_cls
    finally:
        sys.path[:] = original_path
    return client_cls


def _import_async_modbus_serial_client():
    """Import the serial client with the same vendored-pymodbus guard as TCP."""
    _purge_foxess_modbus_vendor_pymodbus()
    original_path = list(sys.path)
    sys.path[:] = [
        path for path in sys.path if not _is_foxess_modbus_vendor_path(path)
    ]
    try:
        from pymodbus.client.serial import AsyncModbusSerialClient as client_cls
    finally:
        sys.path[:] = original_path
    return client_cls


AsyncModbusTcpClient = _import_async_modbus_tcp_client()
from pymodbus.exceptions import ModbusException

from .base import InverterController, InverterState, InverterStatus

# pymodbus 3.10+ renamed 'slave' to 'device_id'
def _detect_slave_kwarg() -> str:
    """Detect the correct keyword argument for the Modbus slave/device ID."""
    try:
        import inspect
        sig = inspect.signature(AsyncModbusTcpClient.read_input_registers)
        if "slave" in sig.parameters:
            return "slave"
    except (ValueError, TypeError):
        pass
    return "device_id"

_SLAVE_KWARG: str = _detect_slave_kwarg()

# Modbus scaling factors
GAIN_POWER = 1000       # kW × 0.001 → W (standard models)
GAIN_POWER_H3PRO = 10000  # kW × 0.0001 → W (H3-Pro models)
GAIN_SOC = 1            # % (no scaling)
GAIN_CURRENT = 10       # A × 0.1
GAIN_VOLTAGE = 10       # V × 0.1
GAIN_TEMPERATURE = 10   # °C × 0.1
GAIN_ENERGY = 10        # kWh × 0.1 (energy totals)

# Remote control re-send interval (seconds) — for future periodic resend if needed
REMOTE_CONTROL_RESEND_INTERVAL = 480  # 8 minutes

# Remote control enable bitfield values (register 46001 / 44000)
REMOTE_CONTROL_AC = 0x0001        # Target inverter AC output
REMOTE_CONTROL_GRID = 0x0009      # Target grid meter (CT) — auto-adjusts for load + PV
REMOTE_CONTROL_BATTERY = 0x0005   # PQ1: target battery port (used for 0 W IDLE hold)
# Remote control bitfield layout used by the PQ1 (bit 0 = enable, bits 3:2 =
# power measurement target: 0 AC, 4 Battery, 8 Grid CT/meter, 12 AC grid-first).
REMOTE_CONTROL_ENABLE_BIT = 0x0001
REMOTE_CONTROL_TARGET_MASK = 0x000C
REMOTE_CONTROL_OWNED_BITS = REMOTE_CONTROL_ENABLE_BIT | REMOTE_CONTROL_TARGET_MASK

# Model identification block (ASCII, one or two chars per register).
MODEL_NAME_REGISTER = 30000
MODEL_NAME_LENGTH = 15
_PQ1_MODEL_PATTERN = re.compile(r"^PQ1-\d")

# PQ1 IDLE hold: remote control watchdog and keepalive cadence (seconds).
PQ1_IDLE_HOLD_TIMEOUT_SECONDS = 600
PQ1_IDLE_HOLD_REFRESH_SECONDS = 240
# PQ1 remote control target when idle, as shipped (AC grid-first). Used to
# restore the target when the pre-control value was not captured in this run.
PQ1_DEFAULT_REMOTE_TARGET = 0x000C
# Model-name identity check attempts before the configured family is kept.
MODEL_IDENTITY_MAX_ATTEMPTS = 3


class FoxESSModelFamily(Enum):
    """FoxESS inverter model families."""
    H1 = "H1"
    H3 = "H3"
    H3_PRO = "H3-Pro"
    H3_SMART = "H3-Smart"
    KH = "KH"
    PQ1 = "PQ1"
    UNKNOWN = "unknown"


@dataclass
class FoxESSRegisterMap:
    """Model-specific Modbus register addresses for FoxESS inverters."""
    # Battery registers
    battery_soc: int
    battery_power: int          # Scaled by battery_pv_gain, signed (neg=charge, pos=discharge)
    battery_power_is_32bit: bool = False  # H3-Pro uses 32-bit battery power
    battery_voltage: int = 0
    battery_voltage_gain: int = GAIN_VOLTAGE   # scale 0.1 V
    battery_current: int = 0
    battery_temperature: int = 0

    # Static battery/inverter info (H3-Smart only)
    nominal_power_w: int = 0         # Rated inverter power, 32-bit high word, scale 1.0
    soh: int = 0                     # State of health %, scale 1.0
    nominal_energy_kwh: int = 0      # Nominal battery capacity, scale 0.01
    total_charged_energy_kwh: int = 0  # Lifetime charge energy, 32-bit high word, scale 0.01

    # PV registers
    pv1_power: int = 0         # Scaled by battery_pv_gain
    pv2_power: int = 0         # Scaled by battery_pv_gain
    pv3_power: int = 0         # Scaled by battery_pv_gain
    pv4_power: int = 0         # PQ1 (4 MPPT models); scaled by battery_pv_gain
    pv_power_is_32bit: bool = False  # H3-Pro/H3-Smart use 32-bit PV power

    # Grid registers
    grid_power: int = 0        # Scaled by power_gain, signed (neg=export, pos=import)
    grid_power_is_32bit: bool = False  # H3-Pro uses 32-bit grid power

    # CT2 meter registers (AC-coupled inverter measurement)
    ct2_power: int = 0             # Total CT2 power, signed
    ct2_power_is_32bit: bool = False

    # Load registers
    load_power: int = 0        # kW × 0.001

    # Control registers (holding — write)
    min_soc: int = 0           # % backup reserve
    max_charge_current: int = 0   # A × 0.1
    max_discharge_current: int = 0  # A × 0.1
    work_mode: int = 0         # Work mode register address

    # Work mode enum values (differ between register 41000 and 49203)
    # Register 41000 (H1/H3/KH): 0-based (0=Self Use, 1=Feed-in, 2=Backup)
    # Register 49203 (H3-Pro/Smart): 1-based (1=Self Use, 2=Feed-in, 3=Backup, 4=Peak Shaving)
    work_mode_self_use: int = 0
    work_mode_feed_in: int = 1
    work_mode_backup: int = 2

    # Remote control registers
    remote_enable: int = 0     # 0/1
    remote_timeout: int = 0    # seconds
    remote_active_power: int = 0  # W, signed
    remote_active_power_is_32bit: bool = False

    # Energy totals (daily)
    charge_energy_today: int = 0
    discharge_energy_today: int = 0
    energy_is_32bit: bool = False     # H3-Pro/Smart: 32-bit energy registers
    energy_gain: int = 10             # H1/H3/KH: 0.1 kWh (gain=10); H3-Pro/Smart: 0.01 kWh (gain=100)

    # Scaling factors for power registers (varies by model)
    # H1/H3/KH: all registers use gain=1000 (scale 0.001)
    # H3-Pro/H3-Smart: grid_ct uses gain=10000 (scale 0.0001),
    #   battery/PV/load use gain=1000 (scale 0.001)
    power_gain: int = 1000        # Grid power scaling (default 0.001)
    battery_pv_gain: int = 0      # Battery/PV scaling (0 = use power_gain)

    # Feature flags
    supports_bms: bool = True
    supports_energy_totals: bool = True
    supports_work_mode_rw: bool = True
    supports_charge_periods: bool = False
    # H3-Pro and H3 Smart use holding registers for ALL data (no input registers)
    all_holding: bool = False
    # Some FoxESS families return grid CT with positive=export, negative=import.
    # Negate those families to normalize to PowerSync's positive=import convention.
    grid_sign_inverted: bool = False
    # PQ1: work mode, minimum SOC and current-limit registers are readable but
    # local writes are not applied by the inverter (they are set in the FoxESS
    # app). PowerSync reads them for display and never writes them.
    settings_read_only: bool = False
    # PQ1: the remote enable register is a bitfield. Only the enable bit and
    # the target bits are owned by PowerSync; other bits are preserved and the
    # installer's original target is restored when remote control is released.
    remote_enable_preserve_bits: bool = False
    # PQ1: IDLE / no-discharge is a 0 W battery-target remote command that the
    # coordinator keeps alive. It lapses on the inverter watchdog if HA stops.
    remote_idle_hold: bool = False
    # Target bits restored on release when the pre-control word is unknown.
    remote_default_target: int = 0

    def get_work_mode_names(self) -> dict[int, str]:
        """Return model-specific work mode value→name mapping."""
        names = {
            self.work_mode_self_use: "Self Use",
            self.work_mode_feed_in: "Feed-in First",
            self.work_mode_backup: "Backup",
        }
        # H3-Pro/Smart (1-based) has Peak Shaving as mode 4
        if self.work_mode_self_use == 1:
            names[4] = "Peak Shaving"
        return names

    @property
    def settings_readable(self) -> bool:
        """Whether work mode / min SOC / current registers can be read."""
        return self.supports_work_mode_rw or self.settings_read_only


# Register maps for each model family
# Reference: https://github.com/nathanmarlor/foxess_modbus/tree/main/custom_components/foxess_modbus/entities
REGISTER_MAPS: dict[FoxESSModelFamily, FoxESSRegisterMap] = {
    FoxESSModelFamily.H1: FoxESSRegisterMap(
        battery_soc=31024,
        battery_power=31022,
        battery_voltage=31020,
        battery_current=31021,
        battery_temperature=31023,
        pv1_power=31002,
        pv2_power=31005,
        grid_power=31008,
        load_power=31016,
        min_soc=41009,
        max_charge_current=41007,
        max_discharge_current=41008,
        work_mode=41000,
        remote_enable=44000,
        remote_timeout=44001,
        remote_active_power=44002,
        charge_energy_today=31088,
        discharge_energy_today=31089,
        supports_bms=False,          # H1 LAN = no BMS; RS485 = BMS
        supports_energy_totals=False,  # H1 LAN = no; RS485 = yes
        supports_work_mode_rw=False,   # H1 LAN = no; RS485 = yes
        supports_charge_periods=False,
    ),
    FoxESSModelFamily.KH: FoxESSRegisterMap(
        battery_soc=31024,
        battery_power=31022,
        battery_voltage=31020,
        battery_current=31021,
        battery_temperature=31023,
        pv1_power=31002,
        pv2_power=31005,
        grid_power=31008,
        load_power=31016,
        min_soc=41009,
        max_charge_current=41007,
        max_discharge_current=41008,
        work_mode=41000,
        remote_enable=44000,
        remote_timeout=44001,
        remote_active_power=44002,
        charge_energy_today=31088,
        discharge_energy_today=31089,
        supports_bms=True,
        supports_energy_totals=True,
        supports_work_mode_rw=True,
        supports_charge_periods=False,
        grid_sign_inverted=True,
    ),
    FoxESSModelFamily.H3: FoxESSRegisterMap(
        battery_soc=31038,
        battery_power=31036,
        battery_voltage=31034,
        battery_current=31035,
        battery_temperature=31037,
        pv1_power=31002,
        pv2_power=31005,
        grid_power=31008,
        load_power=31016,
        min_soc=41009,
        max_charge_current=41007,
        max_discharge_current=41008,
        work_mode=41000,
        remote_enable=44000,
        remote_timeout=44001,
        remote_active_power=44002,
        charge_energy_today=31088,
        discharge_energy_today=31089,
        supports_bms=True,
        supports_energy_totals=True,
        supports_work_mode_rw=True,
        supports_charge_periods=False,
    ),
    FoxESSModelFamily.H3_PRO: FoxESSRegisterMap(
        battery_soc=37612,
        battery_power=39238,      # 32-bit: 39237 (high) + 39238 (low), scale 0.001
        battery_power_is_32bit=True,
        battery_voltage=37610,
        battery_current=37611,
        battery_temperature=37613,
        pv1_power=39280,          # 32-bit: 39279 (high) + 39280 (low), scale 0.001
        pv2_power=39282,          # 32-bit: 39281 (high) + 39282 (low), scale 0.001
        pv3_power=39284,          # 32-bit: 39283 (high) + 39284 (low), scale 0.001
        pv_power_is_32bit=True,
        grid_power=38815,         # 32-bit: 38814 (high) + 38815 (low), scale 0.0001
        grid_power_is_32bit=True,
        ct2_power=38915,          # 32-bit: 38914 (high) + 38915 (low), scale 0.0001
        ct2_power_is_32bit=True,
        load_power=0,             # H3-Pro: calculated from pv + ct2 + grid + battery
        power_gain=10000,         # Grid CT uses 0.0001 kW scaling
        battery_pv_gain=1000,     # Battery/PV use 0.001 kW scaling
        min_soc=46611,
        max_charge_current=46607,
        max_discharge_current=46608,
        work_mode=49203,
        work_mode_self_use=1,     # Register 49203 uses 1-based indexing
        work_mode_feed_in=2,
        work_mode_backup=3,
        remote_enable=46001,
        remote_timeout=46002,
        remote_active_power=46003,  # 32-bit: 46003 + 46004
        remote_active_power_is_32bit=True,
        charge_energy_today=39608,    # 32-bit: [39608, 39607], scale 0.01
        discharge_energy_today=39612, # 32-bit: [39612, 39611], scale 0.01
        energy_is_32bit=True,
        energy_gain=100,              # 0.01 kWh resolution
        supports_bms=True,
        supports_energy_totals=True,
        supports_work_mode_rw=True,
        supports_charge_periods=False,
        all_holding=True,
        grid_sign_inverted=True,
    ),
    # H3 Smart shares the H3-Pro register address space.
    # Native WiFi Modbus TCP — no external adapter needed.
    # Ref: https://github.com/nathanmarlor/foxess_modbus (H3_SMART profile)
    FoxESSModelFamily.H3_SMART: FoxESSRegisterMap(
        battery_soc=37612,
        battery_power=39238,      # 32-bit: scale 0.001
        battery_power_is_32bit=True,
        battery_voltage=39227,    # pack voltage, scale 0.1
        battery_current=37610,    # BMS1 Current
        battery_temperature=37611,  # BMS1 Ambient Temperature
        nominal_power_w=39053,    # 32-bit: 39053 (high) + 39054 (low), scale 1.0
        soh=37624,                # state of health %, scale 1.0
        nominal_energy_kwh=37635, # scale 0.01
        total_charged_energy_kwh=39625, # 32-bit: 39625 (high) + 39626 (low), scale 0.01
        pv1_power=39280,          # 32-bit: 39279 (high) + 39280 (low), scale 0.001
        pv2_power=39282,          # 32-bit: 39281 (high) + 39282 (low), scale 0.001
        pv3_power=39284,          # 32-bit: 39283 (high) + 39284 (low), scale 0.001
        pv_power_is_32bit=True,
        grid_power=38815,         # 32-bit: scale 0.0001
        grid_power_is_32bit=True,
        ct2_power=38915,          # 32-bit: 38914 (high) + 38915 (low), scale 0.0001
        ct2_power_is_32bit=True,
        load_power=0,             # Calculated from pv + ct2 + grid + battery
        power_gain=10000,         # Grid CT uses 0.0001 kW scaling
        battery_pv_gain=1000,     # Battery/PV use 0.001 kW scaling
        min_soc=46611,
        max_charge_current=46607,
        max_discharge_current=46608,
        work_mode=49203,
        work_mode_self_use=1,     # Register 49203 uses 1-based indexing
        work_mode_feed_in=2,
        work_mode_backup=3,
        remote_enable=46001,
        remote_timeout=46002,
        remote_active_power=46003,
        remote_active_power_is_32bit=True,
        charge_energy_today=39608,    # 32-bit: [39608, 39607], scale 0.01
        discharge_energy_today=39612, # 32-bit: [39612, 39611], scale 0.01
        energy_is_32bit=True,
        energy_gain=100,              # 0.01 kWh resolution
        supports_bms=True,
        supports_energy_totals=True,
        supports_work_mode_rw=True,
        supports_charge_periods=False,
        all_holding=True,
        grid_sign_inverted=True,
    ),
    # PQ1 (Stackable AIO / PowerQ, single phase, PQ1-x.x). Identified by the
    # model string at holding 30000. All addresses are holding registers.
    # Telemetry follows the PQ1-8.0 captures in nathanmarlor/foxess_modbus
    # issue #1274 / PR #1278 (Fox protocol V1.05.05.00): SOC 31024, battery
    # power S32 39237-39238 (+discharge), grid CT S32 31049-31050 (+import),
    # PV1-PV4 S32 39279-39286. Remote control 46001 (bitfield), 46002 watchdog,
    # 46003-46004 S32 power was exercised over native LAN. Writes to 41000
    # were acknowledged but not applied, so settings stay read-only and the
    # legacy charge periods (41001-41006) are never touched.
    FoxESSModelFamily.PQ1: FoxESSRegisterMap(
        battery_soc=31024,
        battery_power=39238,      # 32-bit: 39237 (high) + 39238 (low), scale 0.001
        battery_power_is_32bit=True,
        battery_voltage=31020,    # inverter battery voltage, scale 0.1
        battery_current=31021,
        battery_temperature=0,    # 31023 is unconfirmed on PQ1
        soh=37624,
        nominal_energy_kwh=37635, # nominal capacity, scale 0.01
        pv1_power=39280,          # 32-bit: 39279 (high) + 39280 (low), scale 0.001
        pv2_power=39282,
        pv3_power=39284,
        pv4_power=39286,
        pv_power_is_32bit=True,
        grid_power=31050,         # 32-bit: 31049 (high) + 31050 (low), scale 0.001
        grid_power_is_32bit=True,
        load_power=0,             # Calculated from pv + grid + battery
        power_gain=1000,
        battery_pv_gain=1000,
        min_soc=41011,            # Min SOC on grid (read-only here)
        max_charge_current=41007,
        max_discharge_current=41008,
        work_mode=49203,          # Basic work mode, 1-based (read-only here)
        work_mode_self_use=1,
        work_mode_feed_in=2,
        work_mode_backup=3,
        remote_enable=46001,
        remote_timeout=46002,
        remote_active_power=46003,  # 32-bit: 46003 (high) + 46004 (low)
        remote_active_power_is_32bit=True,
        charge_energy_today=32005,    # scale 0.1 kWh
        discharge_energy_today=32008, # scale 0.1 kWh
        energy_gain=10,
        supports_bms=True,
        supports_energy_totals=True,
        supports_work_mode_rw=False,
        supports_charge_periods=False,
        all_holding=True,
        grid_sign_inverted=False,
        settings_read_only=True,
        remote_enable_preserve_bits=True,
        remote_idle_hold=True,
        remote_default_target=PQ1_DEFAULT_REMOTE_TARGET,
    ),
}


def decode_model_name(registers: list[int]) -> str:
    """Decode the FoxESS model string (one or two ASCII chars per register)."""
    if not registers:
        return ""
    if (registers[0] & 0xFF00) != 0:
        chars: list[int] = []
        for register in registers:
            chars.append((register >> 8) & 0xFF)
            chars.append(register & 0xFF)
    else:
        chars = list(registers)
    model = ""
    for char in chars:
        if 0x20 <= char < 0x7F:
            model += chr(char)
        else:
            break
    return model.strip()


def is_pq1_model_name(model_name: str | None) -> bool:
    """Whether a decoded FoxESS model string identifies a PQ1 inverter."""
    return bool(model_name) and bool(_PQ1_MODEL_PATTERN.match(model_name.strip().upper()))


class FoxESSController(InverterController):
    """FoxESS inverter/battery controller via Modbus TCP or RS485 serial.

    Provides battery monitoring and control for FoxESS H1, H3, H3-Pro, H3 Smart,
    KH and PQ1 model families. Supports force charge/discharge via work mode
    switching and remote control registers.

    H3 Smart models have native WiFi Modbus TCP (no external adapter needed).
    PQ1 models are controlled only through the remote active-power registers.
    """

    def __init__(
        self,
        host: str,
        port: int = 502,
        slave_id: int = 247,
        model: Optional[str] = None,
        connection_type: str = "tcp",
        serial_port: Optional[str] = None,
        baudrate: int = 9600,
        model_family: Optional[str] = None,
    ):
        """Initialize FoxESS controller.

        Args:
            host: IP address for TCP connection
            port: Modbus TCP port (default: 502)
            slave_id: Modbus slave ID (default: 247)
            model: Model name string
            connection_type: "tcp" or "serial"
            serial_port: Serial device path (e.g., /dev/ttyUSB0)
            baudrate: Serial baud rate (default: 9600)
            model_family: Pre-detected model family (H1, H3, H3-Pro, H3-Smart, KH, PQ1)
        """
        # HA's NumberSelector stores values as floats (e.g. port=502.0,
        # slave_id=247.0). pymodbus builds its request PDU by calling
        # `.to_bytes()` on the slave id, which raises
        # `'float' object has no attribute 'to_bytes'`. Coerce here so
        # existing installs that saved floats keep working without a
        # reconfigure.
        super().__init__(host=host, port=int(port), slave_id=int(slave_id), model=model)
        self._client: Optional[AsyncModbusTcpClient] = None
        self._lock = asyncio.Lock()
        self._connection_type = connection_type
        self._serial_port = serial_port
        self._baudrate = int(baudrate)
        self._original_work_mode: Optional[int] = None
        self._original_min_soc: Optional[int] = None
        self._last_valid_load_power_kw: Optional[float] = None
        # Bit-preserving remote control (PQ1): remote enable word before
        # PowerSync first enabled remote control, restored on release.
        self._remote_enable_baseline: Optional[int] = None
        self._remote_timeout_baseline: Optional[int] = None
        # PQ1 IDLE hold (0 W battery-target remote command) keepalive state.
        self._remote_hold_active = False
        self._remote_hold_written_at: Optional[float] = None
        # PQ1: curtailment owns remote control; an IDLE hold it displaced is
        # re-applied when curtailment is restored.
        self._curtailment_active = False
        self._resume_hold_after_curtailment = False
        # Model string read from holding 30000 (None until read).
        self._model_name: Optional[str] = None
        self._identity_checked = False
        self._identity_attempts = 0

        # Model detection
        if model_family:
            try:
                self._model_family = FoxESSModelFamily(model_family)
            except ValueError:
                self._model_family = FoxESSModelFamily.UNKNOWN
        else:
            self._model_family = FoxESSModelFamily.UNKNOWN

        self._register_map: Optional[FoxESSRegisterMap] = REGISTER_MAPS.get(self._model_family)

    async def connect(self) -> bool:
        """Establish Modbus connection."""
        try:
            async with self._lock:
                # Close existing connection if any
                if self._client:
                    try:
                        self._client.close()
                    except Exception:
                        pass
                    self._client = None
                    self._connected = False

                if self._connection_type == "serial" and self._serial_port:
                    AsyncModbusSerialClient = _import_async_modbus_serial_client()
                    self._client = AsyncModbusSerialClient(
                        port=self._serial_port,
                        baudrate=self._baudrate,
                        bytesize=8,
                        parity="N",
                        stopbits=1,
                        timeout=5,
                    )
                else:
                    self._client = AsyncModbusTcpClient(
                        host=self.host,
                        port=self.port,
                        timeout=5,
                    )

                connected = await self._client.connect()
                if connected:
                    self._connected = True
                    _LOGGER.info(
                        "FoxESS Modbus connected: %s (%s)",
                        self.host if self._connection_type == "tcp" else self._serial_port,
                        self._connection_type,
                    )
                else:
                    _LOGGER.error("FoxESS Modbus connection failed")
                return connected

        except Exception as e:
            _LOGGER.error("FoxESS connection error: %s", e)
            self._connected = False
            return False

    async def disconnect(self) -> None:
        """Close Modbus connection."""
        async with self._lock:
            if self._client:
                self._client.close()
                self._client = None
            self._connected = False

    # ---- Low-level Modbus operations ----

    async def _read_input_registers(self, address: int, count: int = 1) -> Optional[list[int]]:
        """Read input registers."""
        if not self._client or not self._connected:
            return None
        try:
            result = await self._client.read_input_registers(
                address=address, count=count, **{_SLAVE_KWARG: self.slave_id}
            )
            if result.isError():
                _LOGGER.debug("FoxESS read input register %d error: %s", address, result)
                return None
            return list(result.registers)
        except (ModbusException, Exception) as e:
            _LOGGER.debug("FoxESS read input register %d exception: %s", address, e)
            return None

    async def _read_holding_registers(self, address: int, count: int = 1) -> Optional[list[int]]:
        """Read holding registers."""
        if not self._client or not self._connected:
            return None
        try:
            result = await self._client.read_holding_registers(
                address=address, count=count, **{_SLAVE_KWARG: self.slave_id}
            )
            if result.isError():
                _LOGGER.debug("FoxESS read holding register %d error: %s", address, result)
                return None
            return list(result.registers)
        except (ModbusException, Exception) as e:
            _LOGGER.debug("FoxESS read holding register %d exception: %s", address, e)
            return None

    async def _read_data_register(self, address: int, count: int = 1) -> Optional[list[int]]:
        """Read a data register using the correct type for the detected model.

        H3-Pro and H3-Smart use holding registers for all data.
        Other models use input registers for read-only data.
        """
        if self._register_map and self._register_map.all_holding:
            return await self._read_holding_registers(address, count)
        return await self._read_input_registers(address, count)

    async def _write_holding_register(self, address: int, value: int) -> bool:
        """Write a single holding register."""
        if not self._client or not self._connected:
            return False
        try:
            result = await self._client.write_register(
                address=address, value=value, **{_SLAVE_KWARG: self.slave_id}
            )
            if result.isError():
                _LOGGER.error("FoxESS write register %d error: %s", address, result)
                return False
            return True
        except (ModbusException, Exception) as e:
            _LOGGER.error("FoxESS write register %d exception: %s", address, e)
            return False

    async def _write_holding_registers(self, address: int, values: list[int]) -> bool:
        """Write multiple holding registers."""
        if not self._client or not self._connected:
            return False
        try:
            result = await self._client.write_registers(
                address=address, values=values, **{_SLAVE_KWARG: self.slave_id}
            )
            if result.isError():
                _LOGGER.error("FoxESS write registers %d error: %s", address, result)
                return False
            return True
        except (ModbusException, Exception) as e:
            _LOGGER.error("FoxESS write registers %d exception: %s", address, e)
            return False

    @staticmethod
    def _to_signed16(value: int) -> int:
        """Convert unsigned 16-bit to signed."""
        if value >= 0x8000:
            return value - 0x10000
        return value

    @staticmethod
    def _to_signed32(high: int, low: int) -> int:
        """Convert two unsigned 16-bit registers to signed 32-bit."""
        value = (high << 16) | low
        if value >= 0x80000000:
            return value - 0x100000000
        return value

    async def _read_pv_power_kw(self, address: int, gain: int) -> tuple[float | None, list[int] | None]:
        """Read a PV string power register using the active model's encoding."""
        if not address:
            return None, None
        if self._register_map and self._register_map.pv_power_is_32bit:
            raw = await self._read_holding_registers(address - 1, 2)
            if raw and len(raw) == 2:
                # The protocol defines PV string power as S32. Idle strings can
                # report small negative values; an unsigned decode would turn
                # -1 W into ~4.3 GW, so decode signed and clamp to zero.
                return max(0, self._to_signed32(raw[0], raw[1])) / gain, raw
            return None, raw

        raw = await self._read_data_register(address, 1)
        if raw:
            return raw[0] / gain, raw
        return None, raw

    # ---- Model detection ----

    async def _probe_register(self, address: int) -> bool:
        """Probe a register address, trying both input and holding types.

        H3-Pro and H3-Smart use holding registers for everything, while
        H1/H3/KH use input registers for read-only data. During detection
        we don't know the model yet, so try both.
        """
        result = await self._read_input_registers(address, 1)
        if result is not None:
            return True
        result = await self._read_holding_registers(address, 1)
        return result is not None

    async def read_model_name(self) -> Optional[str]:
        """Read and decode the model string at holding 30000 (None on failure)."""
        raw = await self._read_holding_registers(MODEL_NAME_REGISTER, MODEL_NAME_LENGTH)
        if not raw:
            return None
        name = decode_model_name(raw)
        self._model_name = name or None
        return self._model_name

    def _use_model_family(self, family: FoxESSModelFamily) -> None:
        self._model_family = family
        self._register_map = REGISTER_MAPS.get(family)

    async def _ensure_model_identity(self) -> None:
        """Correct a stored model family when the inverter identifies as PQ1.

        Before PQ1 support, PQ1 inverters could be detected as H3 Smart (they
        answer 37612 and reject 41001-41006). The H3 Smart map reads grid power
        from registers the PQ1 does not use and writes the whole remote enable
        word. Check the model string once per controller and switch to the PQ1
        map if it matches. Other models keep their configured family.
        """
        if self._identity_checked:
            return
        if self._model_family == FoxESSModelFamily.UNKNOWN:
            self._identity_checked = True
            return
        name = await self.read_model_name()
        self._identity_attempts += 1
        if name is None and self._identity_attempts < MODEL_IDENTITY_MAX_ATTEMPTS:
            return  # read failed; retry on a later poll
        self._identity_checked = True
        if self._model_family == FoxESSModelFamily.PQ1:
            if name and not is_pq1_model_name(name):
                _LOGGER.warning(
                    "FoxESS is configured as PQ1 but the inverter identifies as %s; "
                    "check the selected FoxESS model",
                    name,
                )
            return
        if is_pq1_model_name(name):
            _LOGGER.warning(
                "FoxESS inverter identifies as %s but is configured as %s; "
                "using the PQ1 register map. Reconfigure the FoxESS connection "
                "to store the PQ1 model.",
                name,
                self._model_family.value,
            )
            self._use_model_family(FoxESSModelFamily.PQ1)

    async def detect_model(self) -> FoxESSModelFamily:
        """Auto-detect FoxESS model family by probing registers.

        The model string (holding 30000) is read first: a PQ1 is identified
        only by its model name, never by register probing, because it answers
        the H3 Smart probe registers but uses a different map.

        Probe order: PQ1 model name → H3-Pro/Smart (37612) → H3 (31038) → H1/KH (31024).
        H1 vs KH is distinguished by feature availability.
        H3-Pro vs H3 Smart is distinguished by 41xxx register availability
        (H3 Smart's 41001-41006 are invalid per the Modbus protocol spec).

        Each probe tries both input and holding register types because
        H3-Pro/Smart use holding registers for all data while H1/H3/KH
        use input registers.

        Returns:
            Detected model family enum
        """
        model_name = await self.read_model_name()
        self._identity_checked = True
        if is_pq1_model_name(model_name):
            self._use_model_family(FoxESSModelFamily.PQ1)
            _LOGGER.info("FoxESS model detected: PQ1 (model name %s)", model_name)
            return self._model_family

        # Try H3-Pro/Smart first (unique register 37612)
        if await self._probe_register(37612):
            # Both H3-Pro and H3 Smart respond on 37612.
            # Distinguish by probing holding register 41001, which is valid
            # on H3-Pro but invalid on H3 Smart (per FoxESS Modbus protocol
            # V1.05.03.00 — 41001-41006 are not specified for H3 Smart).
            h3pro_check = await self._read_holding_registers(41001, 1)
            if h3pro_check is not None:
                self._model_family = FoxESSModelFamily.H3_PRO
                _LOGGER.info("FoxESS model detected: H3-Pro (registers 37612 + 41001 responded)")
            else:
                self._model_family = FoxESSModelFamily.H3_SMART
                _LOGGER.info(
                    "FoxESS model detected: H3 Smart (register 37612 responded, "
                    "41001 invalid — native WiFi Modbus)"
                )
            self._register_map = REGISTER_MAPS[self._model_family]
            return self._model_family

        # Try H3 (register 31038)
        if await self._probe_register(31038):
            self._model_family = FoxESSModelFamily.H3
            self._register_map = REGISTER_MAPS[self._model_family]
            _LOGGER.info("FoxESS model detected: H3 (register 31038 responded)")
            return self._model_family

        # Try H1/KH (register 31024)
        if await self._probe_register(31024):
            # Try to distinguish H1 from KH by checking BMS register availability
            bms_check = await self._read_holding_registers(41009, 1)
            if bms_check is not None:
                self._model_family = FoxESSModelFamily.KH
                _LOGGER.info("FoxESS model detected: KH (holding register 41009 accessible)")
            else:
                self._model_family = FoxESSModelFamily.H1
                _LOGGER.info("FoxESS model detected: H1 (holding register 41009 not accessible)")
            self._register_map = REGISTER_MAPS[self._model_family]
            return self._model_family

        _LOGGER.warning("FoxESS model detection failed — no registers responded")
        self._model_family = FoxESSModelFamily.UNKNOWN
        return self._model_family

    # ---- Status reading ----

    async def get_status(self) -> InverterState:
        """Read current inverter/battery status."""
        await self._ensure_model_identity()
        if not self._register_map:
            return InverterState(
                status=InverterStatus.ERROR,
                is_curtailed=False,
                error_message="No register map — model not detected",
            )

        reg = self._register_map
        attrs: dict[str, Any] = {
            "model_family": self._model_family.value,
            "connection_type": self._connection_type,
            "host": self.host if self._connection_type == "tcp" else self._serial_port,
        }
        if self._model_name:
            attrs["model_name"] = self._model_name

        try:
            # Battery SOC
            soc_raw = await self._read_data_register(reg.battery_soc, 1)
            battery_soc = soc_raw[0] if soc_raw else None
            attrs["battery_soc"] = battery_soc

            # Scaling: grid CT may use a different gain than battery/PV
            # H3-Pro/H3-Smart: grid=0.0001 (gain 10000), battery/PV=0.001 (gain 1000)
            # H1/H3/KH: all use 0.001 (gain 1000)
            grid_gain = reg.power_gain
            bp_gain = reg.battery_pv_gain or reg.power_gain

            # Battery power
            if reg.battery_power_is_32bit and reg.battery_power:
                bp_raw = await self._read_holding_registers(reg.battery_power - 1, 2)
                if bp_raw and len(bp_raw) == 2:
                    battery_power_kw = self._to_signed32(bp_raw[0], bp_raw[1]) / bp_gain
                else:
                    battery_power_kw = None
            elif reg.battery_power:
                bp_raw = await self._read_data_register(reg.battery_power, 1)
                battery_power_kw = self._to_signed16(bp_raw[0]) / bp_gain if bp_raw else None
            else:
                battery_power_kw = None
            attrs["battery_power_kw"] = battery_power_kw
            attrs["battery_power_w"] = battery_power_kw * 1000 if battery_power_kw is not None else None

            # PV power
            pv1_kw, pv1_raw = await self._read_pv_power_kw(reg.pv1_power, bp_gain)
            pv2_kw, pv2_raw = await self._read_pv_power_kw(reg.pv2_power, bp_gain)
            pv3_kw, pv3_raw = await self._read_pv_power_kw(reg.pv3_power, bp_gain)
            pv4_kw, _pv4_raw = await self._read_pv_power_kw(reg.pv4_power, bp_gain)
            total_pv_kw = (pv1_kw or 0) + (pv2_kw or 0) + (pv3_kw or 0) + (pv4_kw or 0)
            attrs["pv1_power_kw"] = pv1_kw
            attrs["pv2_power_kw"] = pv2_kw
            attrs["pv3_power_kw"] = pv3_kw
            if reg.pv4_power:
                attrs["pv4_power_kw"] = pv4_kw
            attrs["pv_power_kw"] = total_pv_kw
            attrs["pv_power_w"] = total_pv_kw * 1000

            _LOGGER.debug(
                "FoxESS PV raw: pv1_reg=%s pv1_raw=%s pv1=%.3f kW, pv2_reg=%s pv2_raw=%s pv2=%.3f kW, pv3_reg=%s pv3_raw=%s pv3=%.3f kW, gain=%d, 32bit=%s",
                reg.pv1_power, list(pv1_raw) if pv1_raw else None, pv1_kw or 0,
                reg.pv2_power, list(pv2_raw) if pv2_raw else None, pv2_kw or 0,
                reg.pv3_power, list(pv3_raw) if pv3_raw else None, pv3_kw or 0,
                bp_gain, reg.pv_power_is_32bit,
            )

            # Grid power
            if reg.grid_power_is_32bit and reg.grid_power:
                gp_raw = await self._read_holding_registers(reg.grid_power - 1, 2)
                if gp_raw and len(gp_raw) == 2:
                    grid_power_kw = self._to_signed32(gp_raw[0], gp_raw[1]) / grid_gain
                else:
                    grid_power_kw = None
            elif reg.grid_power:
                gp_raw = await self._read_data_register(reg.grid_power, 1)
                grid_power_kw = self._to_signed16(gp_raw[0]) / grid_gain if gp_raw else None
            else:
                grid_power_kw = None
            # Some FoxESS grid CT registers have inverted sign (pos=export, neg=import).
            # Negate to normalize to our convention (pos=import, neg=export).
            if reg.grid_sign_inverted and grid_power_kw is not None:
                grid_power_kw = -grid_power_kw
            attrs["grid_power_kw"] = grid_power_kw

            # CT2 power (AC-coupled inverter meter)
            ct2_power_kw = 0.0
            if reg.ct2_power:
                ct2_raw = None
                if reg.ct2_power_is_32bit:
                    ct2_raw = await self._read_holding_registers(reg.ct2_power - 1, 2)
                    if ct2_raw and len(ct2_raw) == 2:
                        ct2_power_kw = self._to_signed32(ct2_raw[0], ct2_raw[1]) / grid_gain
                    else:
                        _LOGGER.debug("FoxESS CT2 read failed: reg=%d, raw=%s", reg.ct2_power, ct2_raw)
                else:
                    ct2_raw = await self._read_data_register(reg.ct2_power, 1)
                    if ct2_raw:
                        ct2_power_kw = self._to_signed16(ct2_raw[0]) / grid_gain
                _LOGGER.debug("FoxESS CT2 raw: reg=%d raw=%s ct2=%.3f kW, gain=%d, 32bit=%s",
                              reg.ct2_power, list(ct2_raw) if ct2_raw else None, ct2_power_kw,
                              grid_gain, reg.ct2_power_is_32bit)
                # CT2 measures AC-coupled inverter generation — positive = generating.
                # Do NOT apply grid_sign_inverted: grid CT sign is about import/export
                # direction, but CT2 is unidirectional generation measurement.
            attrs["ct2_power_kw"] = ct2_power_kw

            # Load/home power
            load_power_is_calculated = False
            if reg.load_power:
                lp_raw = await self._read_data_register(reg.load_power, 1)
                load_power_kw = lp_raw[0] / bp_gain if lp_raw else None
            else:
                # H3-Pro/H3-Smart: no load register, calculate from energy balance
                # Sign convention: battery positive=discharge, grid positive=import
                # Load = PV_DC + CT2_AC + battery_discharge + grid_import
                load_power_is_calculated = True
                if grid_power_kw is not None and battery_power_kw is not None:
                    load_power_kw = total_pv_kw + ct2_power_kw + grid_power_kw + battery_power_kw
                else:
                    load_power_kw = None
            if load_power_is_calculated and load_power_kw is not None:
                if load_power_kw > 0:
                    self._last_valid_load_power_kw = load_power_kw
                elif self._last_valid_load_power_kw is not None:
                    _LOGGER.debug(
                        "FoxESS calculated load %.3f kW invalid; keeping previous %.3f kW",
                        load_power_kw,
                        self._last_valid_load_power_kw,
                    )
                    load_power_kw = self._last_valid_load_power_kw
                else:
                    load_power_kw = 0.0
            attrs["load_power_kw"] = load_power_kw

            # Work mode (holding register)
            if reg.work_mode and reg.settings_readable:
                wm_raw = await self._read_holding_registers(reg.work_mode, 1)
                work_mode = wm_raw[0] if wm_raw else None
            else:
                work_mode = None
            attrs["work_mode"] = work_mode
            wm_names = reg.get_work_mode_names()
            attrs["work_mode_name"] = wm_names.get(work_mode, f"Unknown ({work_mode})") if work_mode is not None else None

            # Min SOC / backup reserve
            if reg.min_soc and reg.settings_readable:
                ms_raw = await self._read_holding_registers(reg.min_soc, 1)
                min_soc = ms_raw[0] if ms_raw else None
            else:
                min_soc = None
            attrs["min_soc"] = min_soc

            # Charge/discharge current limits
            if reg.max_charge_current and reg.settings_readable:
                mc_raw = await self._read_holding_registers(reg.max_charge_current, 1)
                max_charge_a = mc_raw[0] / GAIN_CURRENT if mc_raw else None
            else:
                max_charge_a = None
            attrs["max_charge_current_a"] = max_charge_a

            if reg.max_discharge_current and reg.settings_readable:
                md_raw = await self._read_holding_registers(reg.max_discharge_current, 1)
                max_discharge_a = md_raw[0] / GAIN_CURRENT if md_raw else None
            else:
                max_discharge_a = None
            attrs["max_discharge_current_a"] = max_discharge_a

            # Battery pack voltage — needed so force_charge/force_discharge can
            # convert the inverter's configured max current to an accurate
            # power_w. Without this we had to assume a conservative 300 V, which
            # underestimated HV packs (FoxESS CQ6 ≈ 500 V nominal) and capped
            # H3-Pro 25 kW systems at ~15 kW = 50 A × 300 V.
            battery_voltage_v = None
            if reg.battery_voltage:
                bv_raw = await self._read_data_register(reg.battery_voltage, 1)
                if bv_raw:
                    battery_voltage_v = bv_raw[0] / reg.battery_voltage_gain
            attrs["battery_voltage_v"] = battery_voltage_v

            # Battery temperature
            battery_temp = None
            if reg.battery_temperature:
                bt_raw = await self._read_data_register(reg.battery_temperature, 1)
                if bt_raw:
                    battery_temp = self._to_signed16(bt_raw[0]) / GAIN_TEMPERATURE
            attrs["battery_temperature"] = battery_temp

            # H3-Smart extended registers
            if reg.soh:
                soh_raw = await self._read_data_register(reg.soh, 1)
                attrs["soh"] = soh_raw[0] if soh_raw else None

            if reg.nominal_power_w:
                np_raw = await self._read_data_register(reg.nominal_power_w, 2)
                attrs["nominal_power_w"] = (
                    (np_raw[0] << 16) | np_raw[1] if np_raw and len(np_raw) == 2 else None
                )

            if reg.nominal_energy_kwh:
                ne_raw = await self._read_data_register(reg.nominal_energy_kwh, 1)
                attrs["nominal_energy_kwh"] = ne_raw[0] / 100.0 if ne_raw else None

            if reg.total_charged_energy_kwh:
                tc_raw = await self._read_data_register(reg.total_charged_energy_kwh, 2)
                attrs["total_charged_energy_kwh"] = (
                    ((tc_raw[0] << 16) | tc_raw[1]) / 100.0 if tc_raw and len(tc_raw) == 2 else None
                )

            if reg.remote_idle_hold:
                attrs["remote_idle_hold_active"] = self._remote_hold_active
            attrs["settings_writable"] = not reg.settings_read_only

            is_curtailed = False  # Determined by export limit state if tracked

            return InverterState(
                status=InverterStatus.ONLINE,
                is_curtailed=is_curtailed,
                power_output_w=total_pv_kw * 1000 if total_pv_kw else 0,
                power_limit_percent=100,
                attributes=attrs,
            )

        except Exception as e:
            _LOGGER.error("FoxESS get_status error: %s", e, exc_info=True)
            return InverterState(
                status=InverterStatus.ERROR,
                is_curtailed=False,
                error_message=str(e),
            )

    # ---- Battery control methods ----

    async def set_work_mode(self, mode: int, _from_force: bool = False) -> bool:
        """Set FoxESS work mode.

        Args:
            mode: Model-specific work mode register value.
                  H1/H3/KH (reg 41000): 0=Self Use, 1=Feed-in, 2=Backup
                  H3-Pro/Smart (reg 49203): 1=Self Use, 2=Feed-in, 3=Backup, 4=Peak Shaving
            _from_force: Internal flag — skip remote control clear when called
                        from force_charge/force_discharge (they write it next).
        """
        if not self._register_map or not self._register_map.work_mode:
            _LOGGER.error("Work mode register not available for model %s", self._model_family.value)
            return False
        if self._register_map.settings_read_only:
            _LOGGER.error(
                "FoxESS %s work mode cannot be changed over Modbus; set it in the FoxESS app",
                self._model_family.value,
            )
            return False

        wm_names = self._register_map.get_work_mode_names()
        _LOGGER.info("FoxESS setting work mode to %d (%s)", mode, wm_names.get(mode, f"Unknown ({mode})"))

        # Clear any active remote control so the mode change takes immediate
        # effect. Without this, force charge/discharge continues until the
        # remote timeout even after the user changes mode.
        if not _from_force and self._register_map.remote_enable:
            remote_cleared = await self._disable_remote_control()
            if not remote_cleared:
                _LOGGER.error(
                    "FoxESS failed to disable remote control before setting work mode"
                )
                return False

        return await self._write_holding_register(self._register_map.work_mode, mode)

    async def _remote_enable_word(
        self, reg: 'FoxESSRegisterMap', enable_val: int
    ) -> Optional[int]:
        """Return the remote enable word to write for ``enable_val``.

        Most families take the enable value as the whole register. Families
        with ``remote_enable_preserve_bits`` (PQ1) own only the enable bit and
        the target bits: read the current word, keep every other bit, and
        remember the pre-control word so release can restore the installer's
        target. Returns None when the current word cannot be read.
        """
        if not reg.remote_enable_preserve_bits:
            return enable_val
        current = await self._read_holding_registers(reg.remote_enable, 1)
        if not current:
            _LOGGER.error(
                "FoxESS could not read remote control register %d; not sending command",
                reg.remote_enable,
            )
            return None
        word = current[0] & 0xFFFF
        if self._remote_enable_baseline is None and not word & REMOTE_CONTROL_ENABLE_BIT:
            self._remote_enable_baseline = word
            if reg.remote_timeout:
                timeout = await self._read_holding_registers(reg.remote_timeout, 1)
                self._remote_timeout_baseline = timeout[0] if timeout else None
        return (word & ~REMOTE_CONTROL_OWNED_BITS & 0xFFFF) | (
            enable_val & REMOTE_CONTROL_OWNED_BITS
        )

    async def _disable_remote_control(self) -> bool:
        """Release remote control (enable bit cleared) for the active model.

        Any release attempt ends the PQ1 IDLE keepalive first, so a failed
        release is never renewed; the inverter watchdog ends the command while
        the caller retries the release.
        """
        self._remote_hold_active = False
        self._remote_hold_written_at = None
        self._resume_hold_after_curtailment = False
        self._curtailment_active = False
        reg = self._register_map
        if not reg or not reg.remote_enable:
            return True
        if not reg.remote_enable_preserve_bits:
            return await self._write_holding_register(reg.remote_enable, 0)

        # Clear only the enable bit and put back the target bits; keep every
        # other bit as currently set. The target is the pre-control value
        # captured in this run, else the model's shipped default.
        current = await self._read_holding_registers(reg.remote_enable, 1)
        if not current:
            _LOGGER.error(
                "FoxESS could not read remote control register %d to release it",
                reg.remote_enable,
            )
            return False
        target = (
            self._remote_enable_baseline
            if self._remote_enable_baseline is not None
            else reg.remote_default_target
        ) & REMOTE_CONTROL_TARGET_MASK
        word = (current[0] & ~REMOTE_CONTROL_OWNED_BITS & 0xFFFF) | target
        cleared = await self._write_holding_register(reg.remote_enable, word)
        if not cleared:
            return False
        self._remote_enable_baseline = None
        if self._remote_timeout_baseline is not None and reg.remote_timeout:
            if not await self._write_holding_register(
                reg.remote_timeout, self._remote_timeout_baseline
            ):
                _LOGGER.warning(
                    "FoxESS remote control released but the original watchdog "
                    "timeout could not be restored"
                )
        self._remote_timeout_baseline = None
        return True

    async def _write_remote_control(self, reg: 'FoxESSRegisterMap', power_val: int,
                                    duration_minutes: int, timeout_seconds: int,
                                    label: str,
                                    enable_val: int = REMOTE_CONTROL_AC) -> bool:
        """Write remote control registers and verify they took effect.

        Writes remote_enable, remote_timeout, and remote_active_power, then
        reads back remote_enable to confirm. Retries once on verification
        failure (covers silent Modbus collisions from concurrent integrations).

        enable_val selects the remote control mode:
          REMOTE_CONTROL_AC (0x0001) — commands inverter AC output directly;
            battery discharges at exactly power_w regardless of PV or load.
          REMOTE_CONTROL_GRID (0x0009) — targets the grid meter CT; inverter
            auto-reduces battery discharge to account for active PV so total
            grid feed-in is held at power_w.
        Use AC mode for force_charge (EV load would otherwise steal the setpoint).
        Use Grid mode for force_discharge (precise export target for tariff events).
        """
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            enable_word = enable_val
            if reg.remote_enable:
                composed = await self._remote_enable_word(reg, enable_val)
                if composed is None:
                    if attempt < max_attempts:
                        await asyncio.sleep(1)
                        continue
                    return False
                enable_word = composed
                await self._write_holding_register(reg.remote_enable, enable_word)
                if reg.remote_timeout:
                    await self._write_holding_register(reg.remote_timeout, timeout_seconds)
                # H3-Smart silently clears reg 46003/4 if the power setpoint
                # arrives before the inverter finishes processing remote_enable.
                # A brief sleep prevents this race condition.
                await asyncio.sleep(1.0)

            # Write active power
            write_val = power_val
            if reg.remote_active_power_is_32bit:
                if write_val < 0:
                    write_val = write_val + 0x100000000
                high = (write_val >> 16) & 0xFFFF
                low = write_val & 0xFFFF
                success = await self._write_holding_registers(reg.remote_active_power, [high, low])
            else:
                raw = write_val & 0xFFFF
                success = await self._write_holding_register(reg.remote_active_power, raw)

            if not success:
                _LOGGER.warning("FoxESS %s write failed on attempt %d/%d", label, attempt, max_attempts)
                if attempt < max_attempts:
                    await asyncio.sleep(1)
                    continue
                return False

            # Verify step 1: read back remote_enable to confirm register write
            if reg.remote_enable:
                await asyncio.sleep(0.5)
                verify = await self._read_holding_registers(reg.remote_enable, 1)
                if not verify or verify[0] != enable_word:
                    _LOGGER.warning(
                        "FoxESS %s register verify failed: remote_enable=%s expected=%s (attempt %d/%d)",
                        label, verify, enable_word, attempt, max_attempts,
                    )
                    if attempt < max_attempts:
                        await asyncio.sleep(1)
                        continue
                    return False

                # Verify step 2: read back active power after a longer delay to
                # confirm the inverter actually actioned the remote control command.
                # FoxESS H3-Smart can acknowledge the register write but not switch
                # mode if the firmware is in a transitional state.
                await asyncio.sleep(2)
                read_count = 2 if reg.remote_active_power_is_32bit else 1
                power_readback = await self._read_holding_registers(
                    reg.remote_active_power,
                    read_count,
                )
                rb_val: int | None = None
                if power_readback and len(power_readback) == read_count:
                    if reg.remote_active_power_is_32bit:
                        rb_val = (power_readback[0] << 16) | power_readback[1]
                        if rb_val > 0x7FFFFFFF:
                            rb_val -= 0x100000000
                    else:
                        rb_val = power_readback[0]
                        if rb_val > 0x7FFF:
                            rb_val -= 0x10000
                _LOGGER.debug(
                    "FoxESS %s power readback: wrote=%d read=%s",
                    label,
                    power_val,
                    rb_val,
                )
                if rb_val is not None and rb_val != power_val:
                    _LOGGER.warning(
                        "FoxESS %s power verify mismatch: wrote %d, read %s "
                        "(attempt %d/%d)",
                        label,
                        power_val,
                        rb_val,
                        attempt,
                        max_attempts,
                    )
                    if attempt < max_attempts:
                        await asyncio.sleep(2)
                        continue
                    _LOGGER.error(
                        "FoxESS %s power did not verify after %d attempts",
                        label,
                        max_attempts,
                    )
                    return False
                if rb_val is None:
                    _LOGGER.warning(
                        "FoxESS %s power readback unavailable; trusting the "
                        "confirmed register write for compatibility",
                        label,
                    )

                _LOGGER.info(
                    "FoxESS %s activated for %d minutes (timeout %ds)%s",
                    label, duration_minutes, timeout_seconds,
                    "" if attempt == 1 else f" (attempt {attempt})",
                )
                return True
            else:
                # No remote_enable register to verify — trust the write
                _LOGGER.info("FoxESS %s activated for %d minutes (timeout %ds)", label, duration_minutes, timeout_seconds)
                return True

        return False

    async def _cleanup_failed_remote_force(
        self,
        label: str,
        *,
        restore_work_mode: bool,
    ) -> bool:
        """Clear an unconfirmed remote command and restore changed work mode."""
        if restore_work_mode:
            cleaned = await self.restore_normal()
        else:
            reg = self._register_map
            cleaned = bool(reg and await self._disable_remote_control())
            if cleaned:
                # Pro/Smart force paths do not change work mode or min SOC.
                # Once remote control is confirmed off, their snapshots are no
                # longer needed and must not become stale restore targets.
                self._original_work_mode = None
                self._original_min_soc = None

        if cleaned:
            _LOGGER.info("FoxESS %s failure cleanup confirmed", label)
        else:
            _LOGGER.error(
                "FoxESS %s cleanup failed; saved baseline retained for retry",
                label,
            )
        return cleaned

    async def force_charge(
        self,
        duration_minutes: int = 60,
        power_w: float = 5000,
        min_timeout_seconds: int = 600,
    ) -> bool:
        """Force battery to charge from grid via remote control registers."""
        if not self._register_map:
            return False

        reg = self._register_map

        # Save current work mode for restore (only on first call, not re-entry).
        # The optimizer re-issues force every cycle to keep the hardware
        # timeout alive; without this guard, a later cycle would read back
        # the temporary work mode and overwrite the real baseline.
        if self._original_work_mode is None and reg.work_mode and reg.supports_work_mode_rw:
            wm_raw = await self._read_holding_registers(reg.work_mode, 1)
            if wm_raw:
                self._original_work_mode = wm_raw[0]

        # Save current min_soc for restore (only on first call, not re-entry)
        if self._original_min_soc is None and reg.min_soc and reg.supports_work_mode_rw:
            ms_raw = await self._read_holding_registers(reg.min_soc, 1)
            if ms_raw:
                self._original_min_soc = ms_raw[0]

        # H3-Pro/Smart: remote control works without mode change.
        # Changing mode causes post-timeout corruption (mode stays as
        # Backup instead of reverting). H1/H3/KH need the mode change.
        is_pro_smart = self._model_family in (FoxESSModelFamily.H3_PRO, FoxESSModelFamily.H3_SMART)
        mode_transition_attempted = False
        if not is_pro_smart and reg.work_mode and reg.supports_work_mode_rw:
            mode_transition_attempted = True
            if not await self.set_work_mode(reg.work_mode_backup, _from_force=True):
                _LOGGER.error(
                    "FoxESS force charge could not confirm Backup mode; restoring baseline"
                )
                await self._cleanup_failed_remote_force(
                    "force charge mode transition",
                    restore_work_mode=True,
                )
                return False

        timeout_seconds = max(duration_minutes * 60, min_timeout_seconds)
        power_val = -int(abs(power_w))
        # A force command replaces any PQ1 IDLE hold or curtailment on the
        # same registers.
        self._replace_remote_owner()
        confirmed = await self._write_remote_control(
            reg,
            power_val,
            duration_minutes,
            timeout_seconds,
            "force charge",
        )
        if not confirmed:
            _LOGGER.error(
                "FoxESS force charge was not confirmed; clearing failed remote control"
            )
            await self._cleanup_failed_remote_force(
                "force charge",
                restore_work_mode=mode_transition_attempted,
            )
        return confirmed

    async def force_discharge(
        self,
        duration_minutes: int = 60,
        power_w: float = 5000,
        min_timeout_seconds: int = 600,
    ) -> bool:
        """Force battery to discharge/export via remote control registers."""
        if not self._register_map:
            return False

        reg = self._register_map

        # Save current work mode for restore (only on first call, not re-entry).
        # The optimizer re-issues force every cycle to keep the hardware
        # timeout alive; without this guard, a later cycle would read back
        # the temporary work mode and overwrite the real baseline.
        if self._original_work_mode is None and reg.work_mode and reg.supports_work_mode_rw:
            wm_raw = await self._read_holding_registers(reg.work_mode, 1)
            if wm_raw:
                self._original_work_mode = wm_raw[0]

        # Save current min_soc for restore (only on first call, not re-entry)
        if self._original_min_soc is None and reg.min_soc and reg.supports_work_mode_rw:
            ms_raw = await self._read_holding_registers(reg.min_soc, 1)
            if ms_raw:
                self._original_min_soc = ms_raw[0]

        # H3-Pro/Smart: remote control works without mode change.
        # Changing mode causes post-timeout corruption (mode stays as
        # Feed-in instead of reverting). H1/H3/KH need the mode change.
        is_pro_smart = self._model_family in (FoxESSModelFamily.H3_PRO, FoxESSModelFamily.H3_SMART)
        mode_transition_attempted = False
        if not is_pro_smart and reg.work_mode and reg.supports_work_mode_rw:
            mode_transition_attempted = True
            if not await self.set_work_mode(reg.work_mode_feed_in, _from_force=True):
                _LOGGER.error(
                    "FoxESS force discharge could not confirm Feed-in mode; restoring baseline"
                )
                await self._cleanup_failed_remote_force(
                    "force discharge mode transition",
                    restore_work_mode=True,
                )
                return False

        timeout_seconds = max(duration_minutes * 60, min_timeout_seconds)
        power_val = int(abs(power_w))
        self._replace_remote_owner()
        # Grid target mode: hold total grid feed-in at power_w.
        # Inverter auto-reduces battery contribution when PV is active, so the
        # export figure is precise (e.g. GloBird bonus export tariff).
        # force_charge still uses AC mode — see _write_remote_control docstring.
        confirmed = await self._write_remote_control(
            reg, power_val, duration_minutes, timeout_seconds, "force discharge",
            enable_val=REMOTE_CONTROL_GRID,
        )
        if not confirmed:
            _LOGGER.error(
                "FoxESS force discharge was not confirmed; clearing failed remote control"
            )
            await self._cleanup_failed_remote_force(
                "force discharge",
                restore_work_mode=mode_transition_attempted,
            )
        return confirmed

    async def restore_normal(self) -> bool:
        """Restore normal operation (Self Use mode)."""
        if not self._register_map:
            return False

        reg = self._register_map

        if reg.settings_read_only:
            # PQ1: PowerSync never changed work mode or minimum SOC, so normal
            # operation is restored by releasing remote control.
            success = await self._disable_remote_control()
            if success:
                self._original_work_mode = None
                self._original_min_soc = None
                _LOGGER.info("FoxESS %s restored to normal operation (remote control released)", self._model_family.value)
            else:
                _LOGGER.error("FoxESS %s failed to release remote control", self._model_family.value)
            return success

        # Restore to saved mode or default Self Use (model-specific value)
        target_mode = self._original_work_mode if self._original_work_mode is not None else reg.work_mode_self_use
        success = await self.set_work_mode(target_mode)

        # Restore original min_soc if saved
        if self._original_min_soc is not None and self._register_map.min_soc:
            min_soc_restored = await self._write_holding_register(
                self._register_map.min_soc, self._original_min_soc
            )
            if not min_soc_restored:
                _LOGGER.error("FoxESS failed to restore original min SOC")
                success = False

        if success:
            self._original_work_mode = None
            self._original_min_soc = None
            _LOGGER.info("FoxESS restored to normal operation (mode %d)", target_mode)
        else:
            _LOGGER.error(
                "FoxESS restore to normal operation failed; saved baseline retained for retry"
            )

        return success

    async def set_backup_mode(self) -> bool:
        """Set FoxESS to Backup mode for IDLE (prevents self-consumption discharge).

        In Self Use mode, min_soc is only a passive floor — the battery still
        discharges to serve home load until it reaches min_soc. In Backup mode,
        the battery does NOT discharge for self-consumption at all (only for
        grid outages), making it the FoxESS equivalent of Tesla's autonomous
        mode for holding SOC.

        Disables remote control first (if active from a prior force_charge/
        force_discharge), then saves current state for later restoration.
        """
        if not self._register_map:
            return False

        reg = self._register_map

        if reg.remote_idle_hold:
            # As on other FoxESS families, entering IDLE ends curtailment's
            # remote command.
            self._curtailment_active = False
            self._resume_hold_after_curtailment = False
            return await self._apply_remote_idle_hold()

        # Disable remote control if previously enabled — the inverter may
        # reject work_mode and min_soc writes while remote control is active.
        # Matches nathanmarlor/foxess_modbus: _disable_remote_control(BACK_UP).
        if reg.remote_enable:
            remote_cleared = await self._disable_remote_control()
            if not remote_cleared:
                _LOGGER.error("FoxESS failed to disable remote control before Backup mode")
                return False

        # Save current work mode for restore (only on first call, not re-entry)
        if self._original_work_mode is None and reg.work_mode and reg.supports_work_mode_rw:
            wm_raw = await self._read_holding_registers(reg.work_mode, 1)
            if wm_raw:
                self._original_work_mode = wm_raw[0]

        # Save current min_soc for restore (only on first call)
        if self._original_min_soc is None and reg.min_soc and reg.supports_work_mode_rw:
            ms_raw = await self._read_holding_registers(reg.min_soc, 1)
            if ms_raw:
                self._original_min_soc = ms_raw[0]

        # Remote control was already cleared above; avoid issuing a duplicate
        # clear that could fail after the first write succeeded.
        success = await self.set_work_mode(reg.work_mode_backup, _from_force=True)
        if success:
            _LOGGER.info("FoxESS set to Backup mode (IDLE hold, remote control disabled)")
        return success

    async def restore_work_mode_from_idle(self) -> bool:
        """Restore work mode to Self Use after IDLE Backup mode.

        Unlike restore_normal(), this only changes work mode and does not
        touch remote control registers. New optimizer holds leave min_soc
        unchanged; the optimizer separately restores any pending reserve
        target retained from a legacy hold.
        """
        if not self._register_map:
            return False

        if self._register_map.remote_idle_hold:
            if self._curtailment_active:
                # Curtailment owns remote control; only drop the pending hold.
                self._resume_hold_after_curtailment = False
                self._remote_hold_active = False
                self._remote_hold_written_at = None
                _LOGGER.info(
                    "FoxESS %s IDLE hold ended while curtailment keeps remote control",
                    self._model_family.value,
                )
                return True
            success = await self._disable_remote_control()
            if success:
                _LOGGER.info("FoxESS %s IDLE hold released", self._model_family.value)
            else:
                _LOGGER.error(
                    "FoxESS %s IDLE hold release failed; will retry", self._model_family.value
                )
            return success

        target_mode = (
            self._original_work_mode
            if self._original_work_mode is not None
            else self._register_map.work_mode_self_use
        )
        success = await self.set_work_mode(target_mode)

        if success:
            # Clear saved state only after the complete restore succeeds.
            self._original_work_mode = None
            self._original_min_soc = None
            _LOGGER.info("FoxESS restored from IDLE Backup mode (mode %d)", target_mode)
        else:
            _LOGGER.error(
                "FoxESS restore from IDLE Backup mode failed; saved baseline retained for retry"
            )
        return success

    async def _apply_remote_idle_hold(self, *, refresh: bool = False) -> bool:
        """Hold the battery at 0 W with a battery-target remote command (PQ1).

        The PQ1 does not apply local work-mode writes, so IDLE uses remote
        control instead of Backup mode. The command expires on the inverter
        watchdog (``PQ1_IDLE_HOLD_TIMEOUT_SECONDS``) unless the coordinator
        refreshes it, so the inverter returns to its own mode if HA stops.

        A failed initial command is released and reported so the optimizer
        retries. A failed keepalive stays marked active so the next poll
        retries; meanwhile the inverter watchdog bounds the old command.
        """
        reg = self._register_map
        if not reg or not reg.remote_enable:
            return False
        confirmed = await self._write_remote_control(
            reg,
            0,
            duration_minutes=PQ1_IDLE_HOLD_TIMEOUT_SECONDS // 60,
            timeout_seconds=PQ1_IDLE_HOLD_TIMEOUT_SECONDS,
            label="IDLE hold",
            enable_val=REMOTE_CONTROL_BATTERY,
        )
        if confirmed:
            self._remote_hold_active = True
            self._remote_hold_written_at = time.monotonic()
            return True
        if refresh:
            _LOGGER.warning(
                "FoxESS %s IDLE hold keepalive was not confirmed; retrying next poll",
                self._model_family.value,
            )
            return False
        _LOGGER.error("FoxESS %s IDLE hold was not confirmed; releasing", self._model_family.value)
        self._remote_hold_active = False
        await self._disable_remote_control()
        return False

    def _replace_remote_owner(self) -> None:
        """A new remote command replaces any hold or curtailment state."""
        self._remote_hold_active = False
        self._remote_hold_written_at = None
        self._resume_hold_after_curtailment = False
        self._curtailment_active = False

    def abandon_remote_idle_hold(self) -> None:
        """Stop renewing an IDLE hold without writing (e.g. Monitoring Mode).

        The inverter watchdog ends the last command; PowerSync no longer
        claims the hold, so it is not renewed after Monitoring Mode ends.
        """
        if self._remote_hold_active or self._resume_hold_after_curtailment:
            _LOGGER.info(
                "FoxESS %s IDLE hold abandoned without a write; the inverter watchdog ends it",
                self._model_family.value,
            )
        self._remote_hold_active = False
        self._remote_hold_written_at = None
        self._resume_hold_after_curtailment = False

    def remote_idle_hold_due(self, now: Optional[float] = None) -> bool:
        """Whether an active PQ1 IDLE hold needs its keepalive rewrite."""
        if not self._remote_hold_active or self._remote_hold_written_at is None:
            return False
        current = time.monotonic() if now is None else now
        return current - self._remote_hold_written_at >= PQ1_IDLE_HOLD_REFRESH_SECONDS

    async def refresh_remote_idle_hold(self) -> Optional[bool]:
        """Rewrite an active PQ1 IDLE hold before its watchdog expires.

        Returns None when no refresh was due, otherwise the command result.
        """
        if not self.remote_idle_hold_due():
            return None
        _LOGGER.debug("FoxESS %s refreshing IDLE hold", self._model_family.value)
        return await self._apply_remote_idle_hold(refresh=True)

    async def set_backup_reserve(self, percent: int) -> bool:
        """Set minimum SOC (backup reserve).

        Args:
            percent: Minimum SOC percentage (0-100)
        """
        if not self._register_map or not self._register_map.min_soc:
            _LOGGER.error("Min SOC register not available for model %s", self._model_family.value)
            return False
        if self._register_map.settings_read_only:
            _LOGGER.error(
                "FoxESS %s minimum SOC cannot be changed over Modbus; set it in the FoxESS app",
                self._model_family.value,
            )
            return False

        percent = max(0, min(100, percent))
        _LOGGER.info("FoxESS setting min SOC to %d%%", percent)
        return await self._write_holding_register(self._register_map.min_soc, percent)

    async def get_backup_reserve(self) -> Optional[int]:
        """Read current minimum SOC (backup reserve)."""
        if not self._register_map or not self._register_map.min_soc:
            return None

        result = await self._read_holding_registers(self._register_map.min_soc, 1)
        return result[0] if result else None

    async def set_charge_rate_limit(self, amps: float) -> bool:
        """Set maximum charge current.

        Args:
            amps: Maximum charge current in amps
        """
        if not self._register_map or not self._register_map.max_charge_current:
            return False
        if self._register_map.settings_read_only:
            _LOGGER.error(
                "FoxESS %s charge current limit cannot be changed over Modbus",
                self._model_family.value,
            )
            return False

        raw_value = int(amps * GAIN_CURRENT)
        _LOGGER.info("FoxESS setting max charge current to %.1f A (raw=%d)", amps, raw_value)
        return await self._write_holding_register(self._register_map.max_charge_current, raw_value)

    async def set_discharge_rate_limit(self, amps: float) -> bool:
        """Set maximum discharge current.

        Args:
            amps: Maximum discharge current in amps
        """
        if not self._register_map or not self._register_map.max_discharge_current:
            return False
        if self._register_map.settings_read_only:
            _LOGGER.error(
                "FoxESS %s discharge current limit cannot be changed over Modbus",
                self._model_family.value,
            )
            return False

        raw_value = int(amps * GAIN_CURRENT)
        _LOGGER.info("FoxESS setting max discharge current to %.1f A (raw=%d)", amps, raw_value)
        return await self._write_holding_register(self._register_map.max_discharge_current, raw_value)

    # ---- Solar curtailment ----

    async def curtail(
        self,
        home_load_w: Optional[float] = None,
        rated_capacity_w: Optional[float] = None,
    ) -> bool:
        """Curtail solar export by enabling remote control with limited export power.

        If home_load_w is provided, limits export to match home load (load-following).
        Otherwise sets remote active power to 0 (zero export).
        """
        if not self._register_map:
            return False

        reg = self._register_map

        power_w = int(home_load_w) if home_load_w is not None and home_load_w > 0 else 0
        # Curtailment displaces a PQ1 IDLE hold; restore() re-applies it.
        if reg.remote_idle_hold:
            self._resume_hold_after_curtailment = (
                self._remote_hold_active or self._resume_hold_after_curtailment
            )
            self._remote_hold_active = False
            self._remote_hold_written_at = None

        success = await self._write_remote_control(
            reg,
            power_w,
            duration_minutes=10,
            timeout_seconds=600,
            label="curtailment",
            enable_val=REMOTE_CONTROL_GRID,
        )
        if not success:
            _LOGGER.error("FoxESS solar export curtailment failed")
            return False
        self._curtailment_active = True

        if power_w > 0:
            _LOGGER.info(f"FoxESS solar export curtailed (load-following: {power_w}W)")
        else:
            _LOGGER.info("FoxESS solar export curtailed (remote power = 0)")
        return True

    async def restore(self) -> bool:
        """Restore normal solar export by disabling remote control."""
        if not self._register_map:
            return False

        if (
            self._register_map.remote_idle_hold
            and self._remote_hold_active
            and not self._curtailment_active
        ):
            # A later IDLE hold replaced curtailment; it is not ours to end.
            _LOGGER.info("FoxESS solar export restore: IDLE hold already owns remote control")
            return True

        if self._register_map.remote_idle_hold and self._resume_hold_after_curtailment:
            # Curtailment displaced an IDLE hold that is still wanted.
            self._curtailment_active = False
            self._resume_hold_after_curtailment = False
            if await self._apply_remote_idle_hold():
                _LOGGER.info("FoxESS solar export restored; IDLE hold re-applied")
                return True
            _LOGGER.error("FoxESS solar export restore could not re-apply the IDLE hold")
            return False

        # Disable remote control — inverter returns to normal autonomous operation
        if self._register_map.remote_enable:
            success = await self._disable_remote_control()
            if not success:
                _LOGGER.error("FoxESS solar export restore failed to disable remote control")
                return False

        _LOGGER.info("FoxESS solar export restored (remote control disabled)")
        return True

    # ---- Energy summary ----

    async def get_energy_summary(self) -> Optional[dict[str, float]]:
        """Read daily energy totals."""
        if not self._register_map or not self._register_map.supports_energy_totals:
            return None

        reg = self._register_map
        gain = reg.energy_gain  # Per-model gain (10 for H1/H3/KH, 100 for H3-Pro/Smart)
        result: dict[str, float] = {}

        if reg.charge_energy_today:
            if reg.energy_is_32bit:
                # 32-bit: low word at register address, high word at address-1
                raw = await self._read_holding_registers(reg.charge_energy_today - 1, 2)
                if raw and len(raw) == 2:
                    val = (raw[0] << 16) | raw[1]  # unsigned 32-bit
                    result["charge_today_kwh"] = val / gain
            else:
                raw = await self._read_data_register(reg.charge_energy_today, 1)
                if raw is None and not reg.all_holding:
                    raw = await self._read_holding_registers(reg.charge_energy_today, 1)
                if raw:
                    result["charge_today_kwh"] = raw[0] / gain

        if reg.discharge_energy_today:
            if reg.energy_is_32bit:
                raw = await self._read_holding_registers(reg.discharge_energy_today - 1, 2)
                if raw and len(raw) == 2:
                    val = (raw[0] << 16) | raw[1]  # unsigned 32-bit
                    result["discharge_today_kwh"] = val / gain
            else:
                raw = await self._read_data_register(reg.discharge_energy_today, 1)
                if raw is None and not reg.all_holding:
                    raw = await self._read_holding_registers(reg.discharge_energy_today, 1)
                if raw:
                    result["discharge_today_kwh"] = raw[0] / gain

        _LOGGER.debug("FoxESS energy summary: %s (gain=%d, 32bit=%s)", result, gain, reg.energy_is_32bit)
        return result if result else None

    # ---- Battery data for connection test ----

    async def get_battery_data(self) -> Optional[dict[str, Any]]:
        """Read battery SOC (used for connection testing)."""
        if not self._register_map:
            # Try to detect model first
            await self.detect_model()

        if not self._register_map:
            return None

        soc_raw = await self._read_data_register(self._register_map.battery_soc, 1)
        if soc_raw is not None:
            return {
                "battery_soc": soc_raw[0],
                "model_family": self._model_family.value,
            }
        return None

    # ---- Async context manager ----

    async def __aenter__(self):
        """Enter async context."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Exit async context."""
        await self.disconnect()
