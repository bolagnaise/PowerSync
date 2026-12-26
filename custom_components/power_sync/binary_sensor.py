"""Binary sensor platform for PowerSync integration — Tesla Energy Site status."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorDeviceClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN,
    CONF_TESLA_ENERGY_SITE_ID,
    CONF_POWERWALL_LOCAL_PAIRED,
    family_device_info,
    powerwall_device_info,
    SENSOR_FAMILY_BATTERY,
    SENSOR_FAMILY_CONTROLS,
    SENSOR_FAMILY_GRID_HOME,
    TESLA_CAPABILITY_WAIT_SECONDS,
)
from .tesla_alerts import powerwall_alert_attributes, split_powerwall_alerts

_LOGGER = logging.getLogger(__name__)


def _grid_status_is_off_grid(value: Any) -> bool | None:
    """Classify only terminal grid states; preserve transitions as unknown."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in {"active", "systemgridconnected"}:
        return False
    if normalized in {
        "inactive",
        "islanded",
        "off-grid",
        "systemislandedactive",
    }:
        return True
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up PowerSync binary sensors."""
    if native_amber := hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("amber_smartshift_coordinator"):
        from .amber_smartshift.entities import AmberConnectionSensor
        async_add_entities([AmberConnectionSensor(native_amber, entry)])
        return
    sigenergy = hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("sigenergy_coordinator")
    if sigenergy is not None:
        async_add_entities([SigenergyIslandedBinarySensor(sigenergy, entry)])
        return
    tesla_site_id = entry.options.get(
        CONF_TESLA_ENERGY_SITE_ID,
        entry.data.get(CONF_TESLA_ENERGY_SITE_ID, ""),
    )
    if not tesla_site_id:
        return

    # Manual export override is always available for Tesla sites.
    async_add_entities([ManualExportOverrideBinarySensor(hass, entry)])

    # Local pairing state — always exposed so the dashboard can gate the
    # Local Control section on it, and the mobile app can subscribe.
    async_add_entities([PowerwallLocalPairedBinarySensor(hass, entry)])
    async_add_entities([PowerwallLocalIslandedBinarySensor(hass, entry)])
    # Surface "paired but no LAN IP" as a diagnostic — mobile app uses this
    # to show a banner directing the user to set the gateway IP, since
    # without it the local-only features (snapshot, curtailment, fast writes)
    # silently won't work even though pairing succeeded.
    async_add_entities([PowerwallLocalIPMissingBinarySensor(hass, entry)])

    # Critical Alert sensor only makes sense once the gateway is paired
    # (its data source is the local TEDAPI snapshot).
    if entry.data.get(CONF_POWERWALL_LOCAL_PAIRED):
        async_add_entities([PowerwallCriticalAlertBinarySensor(hass, entry)])
        # The export limit comes from the gateway's local config.json.
        async_add_entities([ExportLimitClampedBinarySensor(hass, entry)])

    # Universally-available Tesla site sensors (no capability probe needed).
    async_add_entities([
        GridServicesActiveBinarySensor(hass, entry),
        CalibrationActiveBinarySensor(hass, entry),
        PermissionToOperateBinarySensor(hass, entry),
    ])

    async def _add_capability_gated_binary_sensors() -> None:
        entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        waited = 0.0
        while "tesla_capabilities" not in entry_data and waited < TESLA_CAPABILITY_WAIT_SECONDS:
            await asyncio.sleep(2.0)
            waited += 2.0
            entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        caps = entry_data.get("tesla_capabilities", {})
        if caps.get("storm_mode"):
            async_add_entities([StormWatchActiveBinarySensor(hass, entry)])

    hass.async_create_task(
        _add_capability_gated_binary_sensors(),
        name=f"{DOMAIN}_capability_gated_binary_sensors",
    )


class SigenergyIslandedBinarySensor(BinarySensorEntity):
    """Report the entry's plant on/off-grid state from its existing Modbus poll."""

    _attr_has_entity_name = True
    _attr_name = "Sigenergy Off-Grid"
    _attr_icon = "mdi:transmission-tower-off"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        self._coordinator = coordinator
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_sigenergy_islanded"
        self._attr_suggested_object_id = "power_sync_sigenergy_islanded"

    @property
    def device_info(self):
        return family_device_info(self._entry.entry_id, SENSOR_FAMILY_GRID_HOME)

    @property
    def available(self) -> bool:
        return self._coordinator.last_update_success

    @property
    def is_on(self) -> bool | None:
        if not self.available:
            return None
        return _grid_status_is_off_grid((self._coordinator.data or {}).get("grid_status"))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self._coordinator.async_add_listener(self.async_write_ha_state)
        )


class _TeslaBinarySensorBase(BinarySensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_suggested_object_id = f"power_sync_{key}"
        self._attr_name = name
        self._attr_icon = icon

    @property
    def device_info(self):
        return family_device_info(self._entry.entry_id, SENSOR_FAMILY_BATTERY)

    def _tesla_coord(self):
        return (
            self.hass.data.get(DOMAIN, {})
            .get(self._entry.entry_id, {})
            .get("tesla_coordinator")
        )


class _PowerwallLocalBinarySensorBase(_TeslaBinarySensorBase):
    """Binary sensor refreshed from the local Powerwall coordinator."""

    def _local_coord(self):
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id, {})
        runtime = entry_data.get("powerwall_local") or {}
        return runtime.get("coordinator")

    async def async_added_to_hass(self) -> None:
        """Refresh immediately whenever a fresh local snapshot lands."""
        await super().async_added_to_hass()
        coordinator = self._local_coord()
        if coordinator is not None:
            self.async_on_remove(
                coordinator.async_add_listener(self.async_write_ha_state)
            )


class StormWatchActiveBinarySensor(_TeslaBinarySensorBase):
    """True while Tesla reports a storm is actively being predicted/prepared for."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="tesla_storm_watch_active",
            name="Storm Watch Active",
            icon="mdi:weather-lightning-rainy",
        )

    @property
    def is_on(self) -> bool | None:
        coord = self._tesla_coord()
        if coord is None:
            return None
        site_info = getattr(coord, "_site_info_cache", None) or {}
        if "storm_mode_active" in site_info:
            return bool(site_info["storm_mode_active"])
        components = site_info.get("components", {}) or {}
        if "storm_mode_active" in components:
            return bool(components["storm_mode_active"])
        return None


class ManualExportOverrideBinarySensor(_TeslaBinarySensorBase):
    """True when the user has taken manual control of grid export rules,
    bypassing automatic optimiser control."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="tesla_manual_export_override",
            name="Manual Export Override",
            icon="mdi:hand-back-right",
        )

    @property
    def device_info(self):
        return family_device_info(self._entry.entry_id, SENSOR_FAMILY_CONTROLS)

    @property
    def is_on(self) -> bool | None:
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id, {})
        return bool(entry_data.get("manual_export_override", False))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id, {})
        return {
            "manual_export_rule": entry_data.get("manual_export_rule"),
        }


class PowerwallCriticalAlertBinarySensor(_PowerwallLocalBinarySensorBase):
    """True when at least one actionable Powerwall alert is active.

    Tesla mixes persistent informational records with actual faults in the
    local TEDAPI ``alerts`` list. Known non-error records and explicitly
    informational severities are retained as attributes but do not turn this
    problem sensor on. Unknown alerts remain actionable.
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="pw_critical_alert",
            name="Powerwall Alert Active",
            icon="mdi:alert-octagon",
        )

    @property
    def device_info(self):
        return powerwall_device_info(
            self._entry.entry_id,
            hass=getattr(self, "hass", None),
        )

    @property
    def is_on(self) -> bool | None:
        coord = self._local_coord()
        if coord is None:
            return None
        if getattr(coord, "last_update_success", True) is False:
            return None
        snap = coord.data
        if snap is None or snap.alerts is None:
            return None
        actionable, _informational = split_powerwall_alerts(snap.alerts)
        return bool(actionable)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        coord = self._local_coord()
        if coord is not None and getattr(coord, "last_update_success", True) is False:
            return {}
        snap = getattr(coord, "data", None)
        if snap is None or not snap.alerts:
            return {}
        return powerwall_alert_attributes(snap.alerts)


class PowerwallLocalPairedBinarySensor(_TeslaBinarySensorBase):
    """True when the Powerwall gateway has a verified local-control key.

    Driven purely from ``entry.data`` so the state is available immediately
    on entry load (no polling required). The strategy dashboard uses this
    entity to gate the Local Control section.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="powerwall_local_paired",
            name="Powerwall Local Paired",
            icon="mdi:key-variant",
        )

    @property
    def device_info(self):
        return family_device_info(self._entry.entry_id, SENSOR_FAMILY_GRID_HOME)

    @property
    def is_on(self) -> bool | None:
        return bool(self._entry.data.get(CONF_POWERWALL_LOCAL_PAIRED, False))


class GridServicesActiveBinarySensor(_TeslaBinarySensorBase):
    """True while Tesla is dispatching the Powerwall for VPP / grid services."""

    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="tesla_grid_services_active",
            name="Grid Services Active",
            icon="mdi:transmission-tower-export",
        )

    @property
    def device_info(self):
        return powerwall_device_info(
            self._entry.entry_id,
            hass=getattr(self, "hass", None),
        )

    @property
    def is_on(self) -> bool | None:
        coord = self._tesla_coord()
        if coord is None or coord.data is None:
            return None
        return bool(coord.data.get("grid_services_active", False))


class ExportLimitClampedBinarySensor(_TeslaBinarySensorBase):
    """True while export at the gateway's site export limit is withholding solar.

    Tesla publishes no curtailment flag. This is inferred from power flows:
    export at the native limit (or blocked by the export rule), Powerwall full
    and not discharging, solar producing. It needs the paired local gateway for the limit itself.
    """

    _attr_device_class = BinarySensorDeviceClass.RUNNING

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="export_limit_clamped",
            name="Export Limit Clamped",
            icon="mdi:solar-power-variant-outline",
        )

    @property
    def device_info(self):
        return family_device_info(self._entry.entry_id, SENSOR_FAMILY_GRID_HOME)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        coordinator = self._tesla_coord()
        if coordinator is not None:
            self.async_on_remove(
                coordinator.async_add_listener(self.async_write_ha_state)
            )

    @property
    def available(self) -> bool:
        coord = self._tesla_coord()
        data = getattr(coord, "data", None)
        return isinstance(data, dict) and data.get("native_export_limit_kw") is not None

    @property
    def is_on(self) -> bool | None:
        coord = self._tesla_coord()
        data = getattr(coord, "data", None)
        if not isinstance(data, dict):
            return None
        return data.get("export_limit_clamped") is True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        coord = self._tesla_coord()
        data = getattr(coord, "data", None) or {}
        return {"native_export_limit_kw": data.get("native_export_limit_kw")}


class CalibrationActiveBinarySensor(_PowerwallLocalBinarySensorBase):
    """True when PowerSync has detected a Powerwall calibration cycle.

    The optimiser flips ``calibration_suspected`` after repeated mode-toggle
    failures (Powerwall ignoring commands while it self-calibrates). Surfacing
    this lets the dashboard show why automatic control is paused.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="tesla_calibration_active",
            name="Calibration Active",
            icon="mdi:battery-sync",
        )

    @property
    def device_info(self):
        return powerwall_device_info(
            self._entry.entry_id,
            hass=getattr(self, "hass", None),
        )

    async def async_added_to_hass(self) -> None:
        """Track both explicit local alerts and cloud mode-stick inference."""
        from homeassistant.helpers.dispatcher import async_dispatcher_connect

        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{DOMAIN}_calibration_state_{self._entry.entry_id}",
                self.async_write_ha_state,
            )
        )

    @property
    def is_on(self) -> bool | None:
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id, {})
        return bool(entry_data.get("calibration_suspected", False))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id, {})
        detected_at = entry_data.get("calibration_detected_at")
        return {
            "detected_at": detected_at,
            "source": entry_data.get("calibration_source"),
            "sources": entry_data.get("calibration_sources", []),
        }


class PermissionToOperateBinarySensor(_TeslaBinarySensorBase):
    """True when the Powerwall is commissioned for grid export by the utility."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="tesla_permission_to_operate",
            name="Permission to Operate",
            icon="mdi:check-decagram",
        )

    @property
    def device_info(self):
        return powerwall_device_info(
            self._entry.entry_id,
            hass=getattr(self, "hass", None),
        )

    @property
    def is_on(self) -> bool | None:
        coord = self._tesla_coord()
        if coord is None:
            return None
        site_info = getattr(coord, "_site_info_cache", None) or {}
        # Tesla exposes the commissioning state under several keys depending
        # on region / firmware. Check the common ones; default to None so the
        # entity reads "unknown" rather than misleadingly "not commissioned".
        for key in ("permission_to_export", "permission_to_operate", "pto"):
            if key in site_info:
                return bool(site_info[key])
            components = site_info.get("components") or {}
            if key in components:
                return bool(components[key])
        return None


class PowerwallLocalIPMissingBinarySensor(_TeslaBinarySensorBase):
    """True when the entry is paired but no local gateway IP is configured.

    This signals "you finished cloud-side pairing but local-only features
    (per-PW snapshot, automated curtailment, fast operation-mode toggles)
    won't work until you set ``CONF_POWERWALL_LOCAL_IP``". Off-grid still
    works in this state because it goes through the cloud signed
    ``device_command`` path.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="powerwall_local_ip_missing",
            name="Powerwall Gateway IP Missing",
            icon="mdi:lan-disconnect",
        )

    @property
    def is_on(self) -> bool | None:
        from .const import CONF_POWERWALL_LOCAL_IP
        from .powerwall_host import normalize_powerwall_gateway_host

        paired = bool(self._entry.data.get(CONF_POWERWALL_LOCAL_PAIRED, False))
        if not paired:
            # Not paired at all — this banner doesn't apply. Returning False
            # (not None) so it shows as "OK" rather than "unknown" in the
            # device's diagnostic panel.
            return False
        try:
            host = normalize_powerwall_gateway_host(
                self._entry.data.get(CONF_POWERWALL_LOCAL_IP)
            )
        except ValueError:
            host = ""
        return not host


class PowerwallLocalIslandedBinarySensor(_PowerwallLocalBinarySensorBase):
    """True when the Powerwall reports it is running off-grid (islanded).

    Reads the latest snapshot from ``PowerwallLocalCoordinator``. None when
    the coordinator hasn't produced a sample yet (eg before first refresh or
    when the gateway is unreachable).
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, entry,
            key="powerwall_local_islanded",
            name="Powerwall Off-Grid",
            icon="mdi:transmission-tower-off",
        )

    @property
    def device_info(self):
        return family_device_info(self._entry.entry_id, SENSOR_FAMILY_GRID_HOME)

    @property
    def is_on(self) -> bool | None:
        # Try local coordinator snapshot first
        coord = self._local_coord()
        if (
            coord is not None
            and getattr(coord, "last_update_success", True) is not False
        ):
            snap = coord.data
            if snap is not None:
                return _grid_status_is_off_grid(getattr(snap, "grid_status", None))

        # Fall back to cloud grid_status sensor
        state = self.hass.states.get("sensor.power_sync_grid_status")
        return _grid_status_is_off_grid(getattr(state, "state", None))
