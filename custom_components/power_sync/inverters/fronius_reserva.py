"""Fronius GEN24 storage bridge via the fronius_modbus integration.

PowerSync does not open a second Modbus connection here. It controls the
entities exposed by the upstream `fronius_modbus` integration through Home
Assistant services.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime
from typing import Any

from homeassistant.helpers import entity_registry as er

from ..battery_telemetry import oldest_paired_report

_LOGGER = logging.getLogger(__name__)


_READ_ENTITIES: dict[str, tuple[str, ...]] = {
    "battery_level": (
        "state_of_charge",
        "state_of_charge_2",
        "state_of_charge_3",
        "soc",
        "battery_storage_soc",
        "reserva_state_of_charge_2",
        "reserva_state_of_charge_3",
        "reserva_state_of_charge",
    ),
    "battery_charge_power": (
        "storage_charging_power",
        "reserva_storage_charging_power",
    ),
    "battery_discharge_power": (
        "storage_discharging_power",
        "reserva_storage_discharging_power",
    ),
    "grid_power": (
        "meter_200_power",
        "meter_power",
        "meter_1_power",
        "smart_meter_63a_1_meter_1_power",
        "smart_meter_power",
    ),
    "solar_power": (
        "pv_power_2",
        "pv_power",
    ),
    "load_power": (
        "load_2",
        "load",
    ),
    "battery_temperature": (
        "cell_temperature",
        "storage_temperature",
        "reserva_temperature",
        "reserva_cell_temperature",
    ),
    "battery_capacity_wh": (
        "capacity",
        "whrtg",
        "battery_storage_capacity",
        "reserva_capacity_2",
        "reserva_capacity",
        "reserva_designed_capacity",
        "reserva_maximum_capacity",
    ),
    "battery_max_charge_power_w": (
        "maximum_charge_rate",
        "max_charge_rate",
        "max_charge",
        "maxcharte",
        "battery_storage_maximum_charge_rate",
    ),
    "battery_max_discharge_power_w": (
        "maximum_discharge_rate",
        "max_discharge_rate",
        "maxdischarte",
        "battery_storage_maximum_discharge_rate",
    ),
    "backup_reserve_sensor": (
        "soc_minimum",
        "battery_storage_soc_minimum",
        "reserva_soc_minimum",
    ),
    # Fronius "Export Limit Control" soft limit, in watts. The upstream hub
    # only creates this sensor when the fronius_modbus web API is configured,
    # and publishes None whenever the soft limit is switched off, so a numeric
    # reading is an authoritative site export cap rather than an inferred one.
    "export_soft_limit": (
        "export_soft_limit",
        "reserva_export_soft_limit",
    ),
    "storage_control_mode_sensor": (
        "core_storage_control_mode",
        "storage_control_mode",
        "reserva_storage_control_mode_2",
        "reserva_storage_control_mode",
        "control_mode_2",
    ),
}

_WRITE_ENTITIES: dict[str, tuple[str, ...]] = {
    "battery_api_mode": (
        "battery_api_mode",
        "reserva_battery_api_mode",
    ),
    "storage_control_mode": (
        "storage_control_mode",
        "reserva_storage_control_mode_2",
        "reserva_storage_control_mode",
    ),
    "grid_charge_power": (
        "grid_charge_power",
        "reserva_grid_charge_power_2",
        "reserva_grid_charge_power",
    ),
    "grid_discharge_power": (
        "grid_discharge_power",
        "reserva_grid_discharge_power_2",
        "reserva_grid_discharge_power",
    ),
    "pv_charge_limit": (
        "pv_charge_limit",
        "charge_limit",
        "reserva_pv_charge_limit_2",
        "reserva_pv_charge_limit",
    ),
    "discharge_limit": (
        "discharge_limit",
        "reserva_discharge_limit_2",
        "reserva_discharge_limit",
    ),
    "backup_reserve": (
        "soc_minimum",
        "battery_storage_soc_minimum",
        "reserva_soc_minimum",
    ),
}

_MODE_AUTO = "Auto"
_MODE_MANUAL = "Manual"
_MODE_CHARGE_FROM_GRID = "Charge from Grid"
_MODE_DISCHARGE_TO_GRID = "Discharge to Grid"
_MODE_PV_AND_DISCHARGE_LIMIT = "PV Charge and Discharge Limit"
_MODE_BLOCK_CHARGING = "Block Charging"
_MODE_BLOCK_DISCHARGING = "Block Discharging"

_OPTION_WAIT_SECONDS = 12.0
_OPTION_WAIT_STEP_SECONDS = 0.5


class FroniusReservaBatteryController:
    """Bridge controller for Fronius GEN24 storage entities exposed by fronius_modbus."""

    def __init__(
        self,
        hass: Any,
        fronius_entry_id: str,
        battery_capacity_kwh: float = 9.6,
        max_charge_kw: float = 5.0,
        max_discharge_kw: float = 5.0,
    ) -> None:
        self.hass = hass
        self._fronius_entry_id = fronius_entry_id
        self._battery_capacity_kwh = float(battery_capacity_kwh)
        self._max_charge_w = float(max_charge_kw) * 1000.0
        self._max_discharge_w = float(max_discharge_kw) * 1000.0
        self._entity_map: dict[str, str] = {}

    async def connect(self) -> bool:
        """Validate that the required Fronius GEN24 storage entities exist."""
        upstream = self.upstream_integration_status()
        if upstream["loaded"] is False:
            raise ValueError(
                f"fronius_reserva_upstream_not_loaded:{upstream['state']}"
            )
        self._discover_entities()
        required = (
            "battery_level",
            "battery_api_mode",
            "storage_control_mode",
            "grid_charge_power",
            "grid_discharge_power",
            "pv_charge_limit",
            "discharge_limit",
        )
        missing = [key for key in required if key not in self._entity_map]
        if missing:
            missing_ids = [self._expected_entity_hint(key) or key for key in missing]
            raise ValueError(f"fronius_reserva_missing_entities:{','.join(missing_ids)}")

        _LOGGER.info(
            "Fronius GEN24 storage entities validated via config entry %s — mapped: %s",
            self._fronius_entry_id,
            {k: v for k, v in self._entity_map.items()},
        )
        return True

    def upstream_integration_status(self) -> dict[str, Any]:
        """Return the selected fronius_modbus config entry's load state.

        Entity-registry rows can survive an upstream setup failure.  Treat a
        known non-loaded config entry as authoritative so stale entity states
        can never make PowerSync advertise or perform storage control.
        """
        status: dict[str, Any] = {
            "domain": "fronius_modbus",
            "entry_id": self._fronius_entry_id,
            "state": "unknown",
            "loaded": None,
        }
        config_entries = getattr(self.hass, "config_entries", None)
        get_entry = getattr(config_entries, "async_get_entry", None)
        if not callable(get_entry):
            return status

        entry = get_entry(self._fronius_entry_id)
        if entry is None:
            return {**status, "state": "missing", "loaded": False}

        raw_state = getattr(entry, "state", None)
        state = getattr(raw_state, "value", raw_state)
        if state is None:
            return status
        state_text = str(state).lower()
        return {
            **status,
            "state": state_text,
            "loaded": state_text == "loaded",
        }

    def _discover_entities(self) -> None:
        """Discover entity IDs from the upstream config entry, with state fallback."""
        self._entity_map = {}

        registry = er.async_get(self.hass)
        entries = er.async_entries_for_config_entry(registry, self._fronius_entry_id)
        registry_get = getattr(registry, "async_get", None)
        selected_entity_ids = [entry.entity_id for entry in entries if entry.entity_id]
        selected_entity_ids_set = set(selected_entity_ids)
        legacy_entity_ids: list[str] = []
        for state in self.hass.states.async_all():
            entity_id = state.entity_id
            if not entity_id.startswith(("sensor.", "number.", "select.")):
                continue
            if entity_id in selected_entity_ids_set:
                continue

            registry_entry = (
                registry_get(entity_id) if callable(registry_get) else None
            )
            config_entry_id = getattr(registry_entry, "config_entry_id", None)
            if config_entry_id == self._fronius_entry_id:
                selected_entity_ids.append(entity_id)
                selected_entity_ids_set.add(entity_id)
            elif config_entry_id is None:
                # Keep compatibility with old/unregistered entity IDs, but do
                # not let a different config entry's entity cross the bridge.
                legacy_entity_ids.append(entity_id)

        for key, suffixes in _READ_ENTITIES.items():
            entity_id = self._resolve_entity_id(
                selected_entity_ids, "sensor", suffixes
            ) or self._resolve_entity_id(legacy_entity_ids, "sensor", suffixes)
            if entity_id:
                self._entity_map[key] = entity_id

        for key, suffixes in _WRITE_ENTITIES.items():
            domain = "select" if key in ("battery_api_mode", "storage_control_mode") else "number"
            entity_id = self._resolve_entity_id(
                selected_entity_ids, domain, suffixes
            ) or self._resolve_entity_id(legacy_entity_ids, domain, suffixes)
            if entity_id:
                self._entity_map[key] = entity_id

    def _resolve_entity_id(
        self,
        entity_ids: list[str],
        domain: str,
        suffixes: tuple[str, ...],
    ) -> str | None:
        domain_prefix = f"{domain}."
        for suffix in suffixes:
            exact = f"{domain}.{suffix}"
            if exact in entity_ids and self.hass.states.get(exact) is not None:
                return exact

            tail = f"_{suffix}"
            matches = [
                entity_id for entity_id in entity_ids
                if entity_id.startswith(domain_prefix)
                and (entity_id.endswith(tail) or entity_id.endswith(suffix))
            ]
            if not matches:
                continue

            matches = sorted(matches, key=lambda entity_id: (len(entity_id), entity_id))
            for entity_id in matches:
                if self.hass.states.get(entity_id) is not None:
                    return entity_id
            return matches[0]
        return None

    def _expected_entity_hint(self, key: str) -> str | None:
        suffixes = _READ_ENTITIES.get(key) or _WRITE_ENTITIES.get(key)
        if not suffixes:
            return None
        domain = "sensor"
        if key in _WRITE_ENTITIES:
            domain = "select" if key in ("battery_api_mode", "storage_control_mode") else "number"
        return f"{domain}.{suffixes[0]}"

    def get_status(self) -> dict[str, Any]:
        """Read current Fronius storage state and return PowerSync-canonical fields."""
        if not self._entity_map:
            self._discover_entities()

        raw_charge_w = self._read_float("battery_charge_power")
        raw_discharge_w = self._read_float("battery_discharge_power")
        raw_grid_w = self._read_float("grid_power")
        raw_solar_w = self._read_float("solar_power")
        raw_load_w = self._read_float("load_power")
        site_power_has_signal = any(
            value is not None and abs(value) > 1.0
            for value in (
                raw_charge_w,
                raw_discharge_w,
                raw_grid_w,
                raw_solar_w,
                raw_load_w,
            )
        )

        charge_w = raw_charge_w or 0.0
        discharge_w = raw_discharge_w or 0.0
        battery_kw = (discharge_w - charge_w) / 1000.0
        grid_kw = (raw_grid_w or 0.0) / 1000.0
        solar_kw = max(0.0, (raw_solar_w or 0.0) / 1000.0)
        load_kw = max(0.0, (raw_load_w or 0.0) / 1000.0)

        if load_kw <= 0:
            balanced_load_kw = solar_kw + grid_kw + battery_kw
            if balanced_load_kw > 0:
                load_kw = balanced_load_kw

        reserve = self._read_float("backup_reserve") or self._read_float("backup_reserve_sensor")
        capacity_wh = self._read_float("battery_capacity_wh")
        max_charge_w = self._read_float("battery_max_charge_power_w") or self._max_charge_w
        max_discharge_w = self._read_float("battery_max_discharge_power_w") or self._max_discharge_w
        mode = self._read_state("storage_control_mode") or self._read_state("storage_control_mode_sensor")
        export_limit_w = self._read_float("export_soft_limit")
        if export_limit_w is not None and export_limit_w < 0:
            export_limit_w = None

        return {
            "telemetry_ready": self.telemetry_ready(),
            "upstream_integration": self.upstream_integration_status(),
            "telemetry_observed_at": self._telemetry_observed_at(),
            "battery_level": self._read_float("battery_level"),
            "battery_power": battery_kw,
            "grid_power": grid_kw,
            "solar_power": solar_kw,
            # Preserve the distinction between a real zero and HA entities
            # that are unavailable or still initialized to an all-zero
            # snapshot during integration reload. A genuine zero-solar sample
            # remains valid when load, grid, or battery telemetry has signal.
            "solar_power_valid": (
                raw_solar_w is not None
                and (abs(raw_solar_w) > 1.0 or site_power_has_signal)
            ),
            "load_power": load_kw,
            "battery_temperature": self._read_float("battery_temperature"),
            "battery_capacity_kwh": (
                capacity_wh / 1000.0
                if capacity_wh is not None and capacity_wh > 0
                else self._battery_capacity_kwh
            ),
            "battery_max_charge_power_w": max_charge_w,
            "battery_max_discharge_power_w": max_discharge_w,
            "backup_reserve": reserve,
            "min_soc": reserve,
            "mode": mode,
            "export_limit_w": export_limit_w,
            "export_limit_kw": (
                export_limit_w / 1000.0 if export_limit_w is not None else None
            ),
        }

    def _read_observed_at(self, key: str) -> datetime | None:
        """Return when the selected HA entity last reported its value.

        ``last_reported`` advances when an upstream integration republishes a
        state, including an unchanged value, and is therefore the best
        available compatibility signal for a current source observation.  On
        older Home Assistant versions that do not expose it, fall back to
        ``last_updated``; modern states with an unavailable report timestamp
        remain unknown instead of being restamped by the PowerSync refresh.
        """
        entity_id = self._entity_map.get(key)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if not state:
            return None

        reported_at = getattr(state, "last_reported", None)
        if isinstance(reported_at, datetime):
            return reported_at
        if hasattr(state, "last_reported"):
            return None

        updated_at = getattr(state, "last_updated", None)
        return updated_at if isinstance(updated_at, datetime) else None

    def _telemetry_observed_at(self) -> dict[str, datetime | None]:
        """Preserve source observation times for site power and battery SOC."""
        source_keys = {
            "battery_level": ("battery_level",),
            "load_power": ("load_power",),
            "grid_power": ("grid_power",),
            "solar_power": ("solar_power",),
            "battery_power": (
                "battery_charge_power",
                "battery_discharge_power",
            ),
        }
        observed_at: dict[str, datetime | None] = {}
        for output_key, keys in source_keys.items():
            selected_keys = [key for key in keys if key in self._entity_map]
            if not selected_keys:
                continue
            timestamps = [
                self._read_observed_at(key) if self._read_float(key) is not None else None
                for key in selected_keys
            ]
            observed_at[output_key] = oldest_paired_report(timestamps)
        return observed_at

    def telemetry_ready(self) -> bool:
        """Return whether the upstream Fronius telemetry is usable for control."""
        if self.upstream_integration_status()["loaded"] is False:
            return False
        if not self._entity_map:
            self._discover_entities()
        optional_site_keys = (
            "battery_charge_power",
            "battery_discharge_power",
            "grid_power",
            "solar_power",
        )
        return (
            self._read_float("battery_level") is not None
            and all(
                self._read_float(key) is not None
                for key in optional_site_keys
                if key in self._entity_map
            )
        )

    async def force_charge(self, duration_minutes: int, power_w: int) -> bool:
        """Force charge from grid at the requested wattage."""
        if not self._ensure_command_entities(
            ("battery_api_mode", "storage_control_mode", "grid_charge_power"),
            available_required=("battery_api_mode", "storage_control_mode"),
        ):
            return False
        target_w = self._target_power_w(power_w, self._max_charge_w)
        try:
            await self._set_select("battery_api_mode", _MODE_MANUAL)
            await self._set_select("storage_control_mode", _MODE_CHARGE_FROM_GRID)
            if not await self._wait_entity_available("grid_charge_power"):
                return False
            await self._set_number("grid_charge_power", target_w)
        except Exception:
            _LOGGER.exception("Fronius GEN24 storage force_charge failed")
            await self.restore_normal()
            return False
        _LOGGER.info(
            "Fronius GEN24 storage force_charge: %.0f W for %d min",
            target_w,
            duration_minutes,
        )
        return True

    async def force_discharge(self, duration_minutes: int, power_w: int) -> bool:
        """Force discharge/export to grid at the requested wattage."""
        if not self._ensure_command_entities(
            ("battery_api_mode", "storage_control_mode", "grid_discharge_power"),
            available_required=("battery_api_mode", "storage_control_mode"),
        ):
            return False
        target_w = self._target_power_w(power_w, self._max_discharge_w)
        try:
            await self._set_select("battery_api_mode", _MODE_MANUAL)
            await self._set_select("storage_control_mode", _MODE_DISCHARGE_TO_GRID)
            if not await self._wait_entity_available("grid_discharge_power"):
                return False
            await self._set_number("grid_discharge_power", target_w)
        except Exception:
            _LOGGER.exception("Fronius GEN24 storage force_discharge failed")
            await self.restore_normal()
            return False
        _LOGGER.info(
            "Fronius GEN24 storage force_discharge: %.0f W for %d min",
            target_w,
            duration_minutes,
        )
        return True

    async def set_idle(self) -> bool:
        """Hold battery SOC by zeroing PV-charge and discharge limits."""
        if not self._ensure_command_entities(
            ("battery_api_mode", "storage_control_mode", "pv_charge_limit", "discharge_limit"),
            available_required=("battery_api_mode", "storage_control_mode"),
        ):
            return False
        try:
            await self._set_select("battery_api_mode", _MODE_MANUAL)
            await self._set_select("storage_control_mode", _MODE_PV_AND_DISCHARGE_LIMIT)
            pv_available, discharge_available = await asyncio.gather(
                self._wait_entity_available("pv_charge_limit"),
                self._wait_entity_available("discharge_limit"),
            )
            if not pv_available or not discharge_available:
                return False
            await self._set_number("pv_charge_limit", 0)
            await self._set_number("discharge_limit", 0)
        except Exception:
            _LOGGER.exception("Fronius GEN24 storage set_idle failed")
            await self.restore_normal()
            return False
        _LOGGER.info("Fronius GEN24 storage idle: PV charge and discharge limits set to 0 W")
        return True

    async def block_charging(self) -> bool:
        """Block battery charging."""
        if not self._ensure_command_entities(
            ("storage_control_mode",),
            available_required=("storage_control_mode",),
        ):
            return False
        await self._set_select("storage_control_mode", _MODE_BLOCK_CHARGING)
        return True

    async def block_discharging(self) -> bool:
        """Block battery discharging."""
        if not self._ensure_command_entities(
            ("battery_api_mode", "storage_control_mode"),
            available_required=("battery_api_mode", "storage_control_mode"),
        ):
            return False
        await self._set_select("battery_api_mode", _MODE_MANUAL)
        await self._set_select("storage_control_mode", _MODE_BLOCK_DISCHARGING)
        return True

    async def restore_normal(self) -> bool:
        """Restore Fronius GEN24 storage to automatic control."""
        if not self._ensure_command_entities(
            ("storage_control_mode",),
            available_required=("storage_control_mode",),
        ):
            return False
        await self._set_select("storage_control_mode", _MODE_AUTO)
        _LOGGER.info("Fronius GEN24 storage restored to Auto storage control")
        return True

    async def set_backup_reserve(self, percent: int) -> bool:
        """Set Fronius storage minimum SOC."""
        if not self._ensure_command_entities(("backup_reserve",)):
            return False
        if not self._entity_map.get("backup_reserve"):
            _LOGGER.warning("Fronius GEN24 storage backup reserve entity not found")
            return False
        clamped = max(5, min(100, int(percent)))
        await self._set_number("backup_reserve", clamped)
        _LOGGER.info("Fronius GEN24 storage SoC minimum set to %d%%", clamped)
        return True

    async def get_backup_reserve(self) -> int | None:
        """Read current Fronius storage minimum SOC."""
        await self._ensure_connected()
        reserve = self._read_float("backup_reserve") or self._read_float("backup_reserve_sensor")
        return int(reserve) if reserve is not None else None

    async def disconnect(self) -> None:
        """No persistent connection to close."""
        return None

    async def _ensure_connected(self) -> None:
        if not self._entity_map:
            await self.connect()

    def _ensure_command_entities(
        self,
        required: tuple[str, ...],
        *,
        available_required: tuple[str, ...] = (),
    ) -> bool:
        """Refresh a partial entity map and validate command-critical entities."""
        upstream = self.upstream_integration_status()
        if upstream["loaded"] is False:
            _LOGGER.warning(
                "Fronius GEN24 storage command unavailable; upstream %s "
                "config entry is %s",
                upstream["domain"],
                upstream["state"],
            )
            return False
        if not self._entity_map or any(key not in self._entity_map for key in required):
            self._discover_entities()

        missing = [key for key in required if key not in self._entity_map]
        if missing:
            _LOGGER.warning(
                "Fronius GEN24 storage command unavailable; missing entities: %s",
                ", ".join(self._expected_entity_hint(key) or key for key in missing),
            )
            return False

        unavailable = [key for key in available_required if not self._entity_state_available(key)]
        if unavailable:
            self._discover_entities()
            unavailable = [key for key in available_required if not self._entity_state_available(key)]
        if unavailable:
            _LOGGER.warning(
                "Fronius GEN24 storage command unavailable; entities not available: %s",
                ", ".join(self._entity_map.get(key) or self._expected_entity_hint(key) or key for key in unavailable),
            )
            return False

        return True

    @staticmethod
    def _target_power_w(requested_w: int | float, fallback_w: float) -> int:
        value = float(requested_w or 0)
        if value <= 0:
            value = fallback_w
        return int(max(0, round(value)))

    def _read_state(self, key: str) -> str | None:
        entity_id = self._entity_map.get(key)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if not state or state.state in ("unavailable", "unknown", ""):
            return None
        return str(state.state)

    def _read_float(self, key: str) -> float | None:
        state = self._read_state(key)
        if state is None:
            return None
        try:
            value = float(state)
            return value if math.isfinite(value) else None
        except (TypeError, ValueError):
            return None

    def _entity_state_available(self, key: str) -> bool:
        entity_id = self._entity_map.get(key)
        if not entity_id:
            return False
        state = self.hass.states.get(entity_id)
        if not state:
            return False
        value = str(state.state).lower().strip()
        return value not in ("unavailable", "unknown", "")

    async def _wait_entity_available(self, key: str) -> bool:
        elapsed = 0.0
        while elapsed <= _OPTION_WAIT_SECONDS:
            if self._entity_state_available(key):
                return True
            await asyncio.sleep(_OPTION_WAIT_STEP_SECONDS)
            elapsed += _OPTION_WAIT_STEP_SECONDS
        _LOGGER.warning(
            "Fronius GEN24 storage: entity %s is still unavailable after mode switch; attempting write anyway",
            self._entity_map.get(key, key),
        )
        return True

    async def _set_select(self, key: str, option: str) -> None:
        entity_id = self._entity_map.get(key)
        if not entity_id:
            raise ValueError(f"fronius_reserva_missing_entity:{self._expected_entity_hint(key) or key}")
        option = self._resolve_select_option(entity_id, option)
        _LOGGER.debug("Fronius GEN24 storage: selecting %s = %s", entity_id, option)
        await self.hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity_id, "option": option},
            blocking=True,
        )

    @staticmethod
    def _option_token(value: object) -> str:
        return "_".join(str(value).strip().lower().replace("-", " ").split())

    def _resolve_select_option(self, entity_id: str, option: str) -> str:
        """Map a mode label onto the option the select entity actually offers.

        fronius_modbus 1.4.0 turned its select options into translation keys
        (``discharge_to_grid``, ``manual``) while older releases used labels
        (``Discharge to Grid``, ``Manual``). Home Assistant rejects an option
        that is not in the entity's list, so match by normalized spelling.
        """
        state = self.hass.states.get(entity_id)
        options = (getattr(state, "attributes", None) or {}).get("options") if state else None
        if not isinstance(options, (list, tuple)) or not options:
            return option
        if option in options:
            return option
        wanted = self._option_token(option)
        for candidate in options:
            if self._option_token(candidate) == wanted:
                return str(candidate)
        return option

    async def _set_number(self, key: str, value: int | float) -> None:
        entity_id = self._entity_map.get(key)
        if not entity_id:
            raise ValueError(f"fronius_reserva_missing_entity:{self._expected_entity_hint(key) or key}")
        _LOGGER.debug("Fronius GEN24 storage: setting %s = %s", entity_id, value)
        await self.hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": value},
            blocking=True,
        )
