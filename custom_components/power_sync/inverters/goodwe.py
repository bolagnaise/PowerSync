"""GoodWe inverter controller via Modbus TCP.

Supports GoodWe ET/EH/BT/BH series hybrid inverters.
Curtails with the inverter's own grid export limit, set to 0 W. The inverter
then follows house load by itself, so no home-load target is written.

Reference: https://github.com/marcelblijleven/goodwe
"""
import asyncio
import logging
from typing import Any, Optional

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException
import pymodbus

from .base import InverterController, InverterState, InverterStatus

_LOGGER = logging.getLogger(__name__)

# pymodbus 3.9+ changed 'slave' parameter to 'device_id'
try:
    _pymodbus_version = tuple(int(x) for x in pymodbus.__version__.split(".")[:2])
    _SLAVE_PARAM = "device_id" if _pymodbus_version >= (3, 9) else "slave"
except Exception:
    _SLAVE_PARAM = "slave"  # Fallback to older parameter name


class GoodWeController(InverterController):
    """Controller for GoodWe ET/EH/BT/BH series inverters via Modbus TCP.

    Uses Modbus TCP to communicate with the inverter through
    the built-in WiFi/LAN module on port 502.

    Curtailment sets the grid export limit to 0 W. The limiter values found
    beforehand are stored first and put back by restore().
    """

    # Modbus register addresses (hex -> decimal)
    # Export limiting registers
    # Not 47549/47550: those are the switch and power of eco mode group 1.
    REG_EXPORT_LIMIT_ENABLED = 47509   # Export limit enabled (1=on, 0=off)
    REG_EXPORT_LIMIT = 47510           # Export limit (W)

    # Power registers
    REG_PV1_VOLTAGE = 35103            # 0x891F - PV1 voltage (V * 0.1)
    REG_PV1_CURRENT = 35104            # 0x8920 - PV1 current (A * 0.1)
    REG_PV1_POWER = 35105              # 0x8921 - PV1 power (W, 32-bit)
    REG_PV2_VOLTAGE = 35107            # 0x8923 - PV2 voltage (V * 0.1)
    REG_PV2_CURRENT = 35108            # 0x8924 - PV2 current (A * 0.1)
    REG_PV2_POWER = 35109              # 0x8925 - PV2 power (W, 32-bit)

    REG_GRID_POWER = 35125             # 0x8935 - On-grid L1 power (W, signed)
    REG_TOTAL_POWER = 35138            # 0x8942 - Total inverter power (W)

    # Battery registers
    REG_BATTERY_VOLTAGE = 35180        # 0x9094 - Battery voltage (V * 0.1)
    REG_BATTERY_CURRENT = 35181        # 0x9095 - Battery current (A * 0.1, signed)
    REG_BATTERY_POWER = 35182          # 0x9096 - Battery power (W, 32-bit signed)
    REG_BATTERY_SOC = 37007            # 0x9D7F - Battery state of charge (%)

    # Temperature registers
    REG_TEMP_AIR = 35174               # 0x8A5E - Inverter temp air (°C * 0.1)
    REG_TEMP_MODULE = 35175            # 0x8A5F - Inverter temp module (°C * 0.1)

    # Energy registers
    REG_DAILY_PV = 35116               # 0x892C - Daily PV generation (kWh * 0.1)
    REG_TOTAL_PV = 35118               # 0x892E - Total PV generation (kWh * 0.1, 32-bit)
    REG_DAILY_EXPORT = 35142           # 0x8946 - Daily export (kWh * 0.1)
    REG_DAILY_IMPORT = 35144           # 0x8948 - Daily import (kWh * 0.1)

    # Status register
    REG_WORK_MODE = 35187              # Work mode

    # Work mode values
    MODE_WAIT = 0
    MODE_NORMAL = 1
    MODE_OFF_GRID = 2
    MODE_FAULT = 3

    # ES/EM keep the export limit outside this register map (it is only known
    # through GoodWe's AA55 UDP protocol), so 47509/47510 must not be written.
    UNSUPPORTED_LIMIT_MODELS = frozenset({"es", "em"})

    VERIFY_ATTEMPTS = 3
    VERIFY_DELAY_SECONDS = 1.0

    # Timeout for Modbus operations
    TIMEOUT_SECONDS = 10.0
    RESET_CONNECTION_AFTER_REQUEST = True

    def __init__(
        self,
        host: str,
        port: int = 502,
        slave_id: int = 247,  # GoodWe default is 247
        model: Optional[str] = None,
        hass: Any = None,
    ):
        """Initialize GoodWe controller.

        Args:
            host: IP address of GoodWe inverter
            port: Modbus TCP port (default: 502)
            slave_id: Modbus slave ID (default: 247 for GoodWe)
            model: GoodWe model (e.g., 'et', 'eh', 'bt', 'bh')
            hass: Home Assistant instance, used to keep the original limiter
                values across restarts
        """
        super().__init__(host, int(port), int(slave_id), model)
        self._client: Optional[AsyncModbusTcpClient] = None
        self._lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._snapshot: Optional[dict[str, int]] = None
        self._store = None
        if hass is not None:
            from homeassistant.helpers.storage import Store

            self._store = Store(
                hass,
                1,
                "power_sync.goodwe_export_restore."
                f"{self.host.strip().lower()}.{self.port}.{self.slave_id}",
            )

    async def connect(self) -> bool:
        """Connect to the GoodWe inverter via Modbus TCP."""
        async with self._lock:
            try:
                if self._client and self._client.connected:
                    return True

                self._client = AsyncModbusTcpClient(
                    host=self.host,
                    port=self.port,
                    timeout=self.TIMEOUT_SECONDS,
                )

                connected = await self._client.connect()
                if connected:
                    self._connected = True
                    _LOGGER.info(f"Connected to GoodWe inverter at {self.host}:{self.port}")
                else:
                    _LOGGER.error(f"Failed to connect to GoodWe inverter at {self.host}:{self.port}")

                return connected

            except Exception as e:
                _LOGGER.error(f"Error connecting to GoodWe inverter: {e}")
                self._connected = False
                return False

    async def disconnect(self) -> None:
        """Disconnect from the GoodWe inverter."""
        async with self._lock:
            self._close_client()
            _LOGGER.debug(f"Disconnected from GoodWe inverter at {self.host}")

    def _close_client(self) -> None:
        """Close and discard the active Modbus TCP client."""
        client = self._client
        if client:
            try:
                client.close()
            except Exception as err:
                _LOGGER.debug("Error closing GoodWe Modbus TCP client: %s", err)
        self._client = None
        self._connected = False

    async def _connected_client(self) -> Optional[AsyncModbusTcpClient]:
        """Return a connected Modbus TCP client."""
        if self._client and self._client.connected:
            return self._client
        if await self.connect():
            return self._client
        return None

    async def _write_register(self, address: int, value: int) -> bool:
        """Write a value to a Modbus register."""
        try:
            async with self._request_lock:
                client = await self._connected_client()
                if not client:
                    return False
                try:
                    result = await client.write_register(
                        address=address,
                        value=value,
                        **{_SLAVE_PARAM: self.slave_id},
                    )
                finally:
                    if self.RESET_CONNECTION_AFTER_REQUEST:
                        self._close_client()

            if result.isError():
                _LOGGER.error(f"Modbus write error at register {address}: {result}")
                return False

            _LOGGER.debug(f"Successfully wrote {value} to register {address}")
            return True

        except ModbusException as e:
            self._close_client()
            _LOGGER.error(f"Modbus exception writing to register {address}: {e}")
            return False
        except Exception as e:
            self._close_client()
            _LOGGER.error(f"Error writing to register {address}: {e}")
            return False

    async def _read_register(self, address: int, count: int = 1) -> Optional[list]:
        """Read values from Modbus registers."""
        try:
            async with self._request_lock:
                client = await self._connected_client()
                if not client:
                    return None
                try:
                    result = await client.read_holding_registers(
                        address=address,
                        count=count,
                        **{_SLAVE_PARAM: self.slave_id},
                    )
                finally:
                    # Some GoodWe LAN/TCP gateways repeat delayed Modbus TCP
                    # frames on the same stream. Dropping the socket prevents
                    # stale frames from being consumed by the next request.
                    if self.RESET_CONNECTION_AFTER_REQUEST:
                        self._close_client()

            if result.isError():
                _LOGGER.debug(f"Modbus read error at register {address}: {result}")
                return None

            return result.registers

        except ModbusException as e:
            self._close_client()
            _LOGGER.debug(f"Modbus exception reading register {address}: {e}")
            return None
        except Exception as e:
            self._close_client()
            _LOGGER.debug(f"Error reading register {address}: {e}")
            return None

    async def _read_register_block(self, address: int, count: int) -> dict[int, int]:
        """Read a block of registers and return address-indexed values."""
        registers = await self._read_register(address, count)
        if not registers:
            return {}
        return {
            address + offset: value
            for offset, value in enumerate(registers)
        }

    def _block_values(
        self,
        registers: dict[int, int],
        address: int,
        count: int = 1,
    ) -> Optional[list[int]]:
        """Return values from a register block when the full range is present."""
        values: list[int] = []
        for offset in range(count):
            register = address + offset
            if register not in registers:
                return None
            values.append(registers[register])
        return values

    def _to_signed16(self, value: int) -> int:
        """Convert unsigned 16-bit to signed."""
        if value >= 0x8000:
            return value - 0x10000
        return value

    def _to_signed32(self, high: int, low: int) -> int:
        """Convert two unsigned 16-bit registers to signed 32-bit."""
        value = (high << 16) | low
        if value >= 0x80000000:
            return value - 0x100000000
        return value

    def _to_unsigned32(self, high: int, low: int) -> int:
        """Convert two unsigned 16-bit registers to unsigned 32-bit."""
        return (high << 16) | low

    async def _load_snapshot(self) -> None:
        """Load the limiter values saved before PowerSync's own curtailment."""
        if self._store is None:
            return
        stored = await self._store.async_load()
        if not stored:
            self._snapshot = None
            return
        enabled, limit = stored["enabled"], stored["limit"]
        if enabled not in (0, 1) or not 0 <= limit <= 0xFFFF:
            raise ValueError(f"Invalid saved GoodWe export limit: {stored}")
        self._snapshot = {"enabled": enabled, "limit": limit}

    async def _save_snapshot(self, snapshot: Optional[dict[str, int]]) -> None:
        """Persist the original limiter values, or clear them."""
        if self._store is not None:
            await self._store.async_save(snapshot or {})
        self._snapshot = snapshot

    def _left_by_powersync(self, current: tuple[int, int]) -> bool:
        """Return whether a complete or partial PowerSync write explains this."""
        snapshot = self._snapshot
        return (
            snapshot is not None
            and current[0] in (snapshot["enabled"], 1)
            and current[1] in (snapshot["limit"], 0)
        )

    async def _read_export_limit(self) -> Optional[tuple[int, int]]:
        """Return (enabled, limit), or None when it can't be read or trusted."""
        registers = await self._read_register(self.REG_EXPORT_LIMIT_ENABLED, 2)
        if not registers or len(registers) != 2 or registers[0] not in (0, 1):
            _LOGGER.error(
                "GoodWe export limit at %s is not readable (registers %d-%d: %s)",
                self.host,
                self.REG_EXPORT_LIMIT_ENABLED,
                self.REG_EXPORT_LIMIT,
                registers,
            )
            return None
        return registers[0], registers[1]

    async def _apply_export_limit(self, enabled: int, limit: int) -> bool:
        """Write the export limiter and confirm it by reading it back."""
        if not await self._write_register(self.REG_EXPORT_LIMIT, limit):
            return False
        if not await self._write_register(self.REG_EXPORT_LIMIT_ENABLED, enabled):
            return False
        actual = None
        for _ in range(self.VERIFY_ATTEMPTS):
            await asyncio.sleep(self.VERIFY_DELAY_SECONDS)
            actual = await self._read_export_limit()
            # The limit value has no effect, and may be reset, while disabled.
            if actual and actual[0] == enabled and (not enabled or actual[1] == limit):
                return True
        _LOGGER.error(
            "GoodWe export limit at %s was not confirmed: expected %s, read %s",
            self.host,
            (enabled, limit),
            actual,
        )
        return False

    async def curtail(
        self,
        home_load_w: Optional[float] = None,
        rated_capacity_w: Optional[float] = None,
    ) -> bool:
        """Stop grid export by setting the inverter's export limit to 0 W.

        Both arguments are ignored. The register limits power sent to the
        grid, not solar output, so writing the home load there would allow
        that much export.

        Returns:
            True if the 0 W limit is confirmed by readback
        """
        if (self.model or "").lower() in self.UNSUPPORTED_LIMIT_MODELS:
            _LOGGER.error(
                "GoodWe %s series export limiting is not supported over Modbus TCP; "
                "not curtailing %s",
                self.model.upper(),
                self.host,
            )
            return False

        async with self._get_endpoint_request_lock(self.host, self.port, self.slave_id):
            try:
                await self._load_snapshot()
                current = await self._read_export_limit()
                if current is None:
                    return False
                if current == (1, 0):
                    # Already in place: PowerSync's own limit, or the owner's.
                    return True
                if not self._left_by_powersync(current):
                    # A first curtailment, or the owner changed the limit since.
                    # Save before the first write so a crash can't lose it.
                    await self._save_snapshot(
                        {"enabled": current[0], "limit": current[1]}
                    )
                if not await self._apply_export_limit(1, 0):
                    return False
                _LOGGER.info("Curtailed GoodWe inverter at %s (zero export)", self.host)
                return True
            except Exception as e:
                _LOGGER.error(f"Error curtailing GoodWe inverter: {e}")
                return False

    async def restore(self) -> bool:
        """Put back the export limit that was set before curtailment.

        Without a saved limit PowerSync did not curtail, so an installer or
        network export limit is left alone.

        Returns:
            True if nothing was owed or the original limit is confirmed
        """
        async with self._get_endpoint_request_lock(self.host, self.port, self.slave_id):
            try:
                await self._load_snapshot()
                if self._snapshot is None:
                    return True
                enabled, limit = self._snapshot["enabled"], self._snapshot["limit"]
                current = await self._read_export_limit()
                if current is None:
                    return False
                if self._left_by_powersync(current):
                    if not await self._apply_export_limit(enabled, limit):
                        return False
                    _LOGGER.info(
                        "Restored GoodWe export limit at %s (enabled=%d, limit=%dW)",
                        self.host,
                        enabled,
                        limit,
                    )
                else:
                    _LOGGER.info(
                        "GoodWe export limit at %s was changed outside PowerSync "
                        "to %s; leaving it",
                        self.host,
                        current,
                    )
                await self._save_snapshot(None)
                return True
            except Exception as e:
                _LOGGER.error(f"Error restoring GoodWe inverter: {e}")
                return False

    async def _read_all_registers(self) -> dict:
        """Read all available registers and return as attributes dict."""
        attrs = {}

        try:
            pv_block = await self._read_register_block(self.REG_PV1_VOLTAGE, 16)
            grid_block = await self._read_register_block(self.REG_GRID_POWER, 20)
            battery_block = await self._read_register_block(self.REG_TEMP_AIR, 10)
            soc_block = await self._read_register_block(self.REG_BATTERY_SOC, 1)
            export_block = await self._read_register_block(
                self.REG_EXPORT_LIMIT_ENABLED,
                2,
            )

            # Read PV1 data
            pv1_voltage = self._block_values(pv_block, self.REG_PV1_VOLTAGE, 1)
            if pv1_voltage:
                attrs["pv1_voltage"] = round(pv1_voltage[0] * 0.1, 1)

            pv1_current = self._block_values(pv_block, self.REG_PV1_CURRENT, 1)
            if pv1_current:
                attrs["pv1_current"] = round(pv1_current[0] * 0.1, 1)

            pv1_power = self._block_values(pv_block, self.REG_PV1_POWER, 2)
            if pv1_power and len(pv1_power) >= 2:
                attrs["pv1_power"] = self._to_unsigned32(pv1_power[0], pv1_power[1])

            # Read PV2 data
            pv2_voltage = self._block_values(pv_block, self.REG_PV2_VOLTAGE, 1)
            if pv2_voltage:
                attrs["pv2_voltage"] = round(pv2_voltage[0] * 0.1, 1)

            pv2_current = self._block_values(pv_block, self.REG_PV2_CURRENT, 1)
            if pv2_current:
                attrs["pv2_current"] = round(pv2_current[0] * 0.1, 1)

            pv2_power = self._block_values(pv_block, self.REG_PV2_POWER, 2)
            if pv2_power and len(pv2_power) >= 2:
                attrs["pv2_power"] = self._to_unsigned32(pv2_power[0], pv2_power[1])

            # Read battery data
            battery_voltage = self._block_values(battery_block, self.REG_BATTERY_VOLTAGE, 1)
            if battery_voltage:
                attrs["battery_voltage"] = round(battery_voltage[0] * 0.1, 1)

            battery_current = self._block_values(battery_block, self.REG_BATTERY_CURRENT, 1)
            if battery_current:
                attrs["battery_current"] = round(self._to_signed16(battery_current[0]) * 0.1, 1)

            battery_power = self._block_values(battery_block, self.REG_BATTERY_POWER, 2)
            if battery_power and len(battery_power) >= 2:
                attrs["battery_power"] = self._to_signed32(battery_power[0], battery_power[1])

            battery_soc = self._block_values(soc_block, self.REG_BATTERY_SOC, 1)
            if battery_soc:
                attrs["battery_level"] = battery_soc[0]

            # Read grid power
            grid_power = self._block_values(grid_block, self.REG_GRID_POWER, 1)
            if grid_power:
                attrs["grid_power"] = self._to_signed16(grid_power[0])

            # Read temperatures
            temp_air = self._block_values(battery_block, self.REG_TEMP_AIR, 1)
            if temp_air:
                attrs["inverter_temperature"] = round(self._to_signed16(temp_air[0]) * 0.1, 1)

            # Read daily energy
            daily_pv = self._block_values(pv_block, self.REG_DAILY_PV, 1)
            if daily_pv:
                attrs["daily_pv_generation"] = round(daily_pv[0] * 0.1, 2)

            daily_export = self._block_values(grid_block, self.REG_DAILY_EXPORT, 1)
            if daily_export:
                attrs["daily_export"] = round(daily_export[0] * 0.1, 2)

            daily_import = self._block_values(grid_block, self.REG_DAILY_IMPORT, 1)
            if daily_import:
                attrs["daily_import"] = round(daily_import[0] * 0.1, 2)

            # Read export limit status
            export_enabled = self._block_values(
                export_block,
                self.REG_EXPORT_LIMIT_ENABLED,
                1,
            )
            if export_enabled:
                attrs["export_limit_enabled"] = export_enabled[0] == 1

            export_limit = self._block_values(export_block, self.REG_EXPORT_LIMIT, 1)
            if export_limit:
                attrs["export_limit_w"] = export_limit[0]

        except Exception as e:
            _LOGGER.warning(f"Error reading some registers: {e}")

        return attrs

    async def get_status(self) -> InverterState:
        """Get current status of the GoodWe inverter.

        Returns:
            InverterState with current status and register attributes
        """
        try:
            if not await self.connect():
                return InverterState(
                    status=InverterStatus.OFFLINE,
                    is_curtailed=False,
                    error_message="Failed to connect to inverter",
                )

            # Read all available registers
            attrs = await self._read_all_registers()

            # If we couldn't read ANY registers, the inverter is likely sleeping/offline
            if not attrs or len(attrs) == 0:
                _LOGGER.debug("GoodWe: No register data - inverter likely sleeping")
                return InverterState(
                    status=InverterStatus.OFFLINE,
                    is_curtailed=False,
                    error_message="No register data (inverter sleeping)",
                    attributes={"host": self.host, "model": self.model or "ET/EH Series"},
                )

            # Read work mode
            work_mode = await self._read_register(self.REG_WORK_MODE, 1)
            status = InverterStatus.ONLINE
            is_curtailed = False

            if work_mode:
                mode_value = work_mode[0]
                if mode_value == self.MODE_NORMAL:
                    status = InverterStatus.ONLINE
                    attrs["running_state"] = "normal"
                elif mode_value == self.MODE_FAULT:
                    status = InverterStatus.ERROR
                    attrs["running_state"] = "fault"
                elif mode_value == self.MODE_WAIT:
                    status = InverterStatus.ONLINE
                    attrs["running_state"] = "waiting"
                else:
                    attrs["running_state"] = f"mode_{mode_value}"

            # Check if zero export is active
            if attrs.get("export_limit_enabled") and attrs.get("export_limit_w", 10000) == 0:
                is_curtailed = True
                attrs["running_state"] = "load_following"
                if status == InverterStatus.ONLINE:
                    status = InverterStatus.CURTAILED

            # Add model info
            attrs["model"] = self.model or "ET/EH Series"
            attrs["host"] = self.host

            # Calculate total power
            pv1 = attrs.get("pv1_power", 0)
            pv2 = attrs.get("pv2_power", 0)
            power_output = pv1 + pv2 if pv1 or pv2 else None

            self._last_state = InverterState(
                status=status,
                is_curtailed=is_curtailed,
                power_output_w=float(power_output) if power_output else None,
                attributes=attrs,
            )

            return self._last_state

        except Exception as e:
            _LOGGER.error(f"Error getting GoodWe inverter status: {e}")
            return InverterState(
                status=InverterStatus.ERROR,
                is_curtailed=False,
                error_message=str(e),
            )

    async def __aenter__(self):
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.disconnect()
