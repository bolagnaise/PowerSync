"""Repairs notices for Tesla BLE bridges that need a firmware update.

PowerSync reads two things from each configured ESPHome Tesla BLE bridge:

* ``sensor.<prefix>_charge_current_request_max``: the car-reported maximum
  current for the connected charger, published by the PowerSync companion
  firmware from v2.12.1870. Without it PowerSync cannot tell the car's real
  limit from the bridge's build-time ``charging_amps_max``.
* ``number.<prefix>_charging_amps`` ``max``: fixed by ``charging_amps_max``
  when the bridge firmware is built. Home Assistant rejects any request above
  it, so a low value caps every BLE charging mode.

This module only reads entity state and registry data. It sends no vehicle or
bridge command.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

_LOGGER = logging.getLogger(__name__)

DOMAIN = "power_sync"
ISSUE_UPDATE = "tesla_ble_bridge_update"
ISSUE_CAPPED = "tesla_ble_bridge_capped"
GUIDE_URL = (
    "https://github.com/bolagnaise/PowerSync/blob/main/docs/tesla-ble.md"
    "#update-your-tesla-ble-bridge"
)


# Entities only the PedroKTFC firmware family publishes. The companion update
# (and its car-limit sensor) exists for that family only; yoziru bridges use a
# different adapter, so a missing sensor there is not a reason to migrate.
PEDRO_FAMILY_SUFFIXES = (
    "number.{prefix}_poll_data_period",
    "button.{prefix}_get_charge_schedules",
    "sensor.{prefix}_charge_power_calculated",
)


@dataclass(frozen=True)
class BridgeHealth:
    prefix: str
    present: bool
    reports_car_limit: bool
    amps_max: float | None
    car_limit: float | None
    pedro_family: bool = False

    @property
    def needs_update(self) -> bool:
        return self.present and self.pedro_family and not self.reports_car_limit

    @property
    def capped(self) -> bool:
        """The bridge's own maximum is below the car-reported limit."""
        return (
            self.present
            and self.amps_max is not None
            and self.car_limit is not None
            and self.amps_max + 0.5 < self.car_limit
        )


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def bridge_health(hass: Any, prefix: str, registry_ids: Iterable[str]) -> BridgeHealth:
    """Assess one bridge from current state and the entity registry ids."""
    ids = set(registry_ids)
    amps_entity = f"number.{prefix}_charging_amps"
    limit_entity = f"sensor.{prefix}_charge_current_request_max"
    present = amps_entity in ids or hass.states.get(amps_entity) is not None
    amps_state = hass.states.get(amps_entity)
    amps_max = _finite(getattr(amps_state, "attributes", {}).get("max")) if amps_state else None
    limit_state = hass.states.get(limit_entity)
    car_limit = _finite(getattr(limit_state, "state", None)) if limit_state else None
    pedro_family = any(
        pattern.format(prefix=prefix) in ids
        or hass.states.get(pattern.format(prefix=prefix)) is not None
        for pattern in PEDRO_FAMILY_SUFFIXES
    )
    return BridgeHealth(
        prefix=prefix,
        present=present,
        reports_car_limit=limit_entity in ids or limit_state is not None,
        amps_max=amps_max,
        car_limit=car_limit,
        pedro_family=pedro_family,
    )


def configured_prefixes(config: Mapping[str, Any], hass: Any = None) -> list[str]:
    """BLE bridge prefixes as the charging paths resolve them.

    A single unmapped bridge may be discovered under a different prefix than
    the configured one (``tesla_ble`` resolving to ``garage_ble``, or an
    installer-image bridge named after its MAC, ``tesla_ble_ab12cd``).
    """
    from .tesla_ble_mapping import configured_ble_prefixes, resolve_ble_prefixes

    provider = str(config.get("ev_provider") or "").strip().lower()
    if provider and provider not in {"tesla_ble", "both"}:
        return []
    if hass is not None:
        try:
            return resolve_ble_prefixes(hass, config)
        except Exception:
            _LOGGER.debug("Tesla BLE prefix discovery unavailable", exc_info=True)
    return configured_ble_prefixes(config)


async def async_check_tesla_ble_bridges(hass: Any, entry: Any) -> list[BridgeHealth]:
    """Create or clear the bridge Repairs notices for one config entry."""
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers import issue_registry as ir

    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    prefixes = configured_prefixes(config, hass)
    registry = er.async_get(hass)
    registry_ids = list(registry.entities.keys()) if hasattr(registry.entities, "keys") else [
        e.entity_id for e in registry.entities.values()
    ]
    results: list[BridgeHealth] = []
    for prefix in prefixes:
        health = bridge_health(hass, prefix, registry_ids)
        results.append(health)
        update_id = f"{ISSUE_UPDATE}_{prefix}"
        capped_id = f"{ISSUE_CAPPED}_{prefix}"
        if health.needs_update:
            ir.async_create_issue(
                hass,
                DOMAIN,
                update_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_UPDATE,
                translation_placeholders={
                    "prefix": prefix,
                    "amps_max": (
                        f"{health.amps_max:.0f}" if health.amps_max is not None else "unknown"
                    ),
                    "guide": GUIDE_URL,
                },
                learn_more_url=GUIDE_URL,
            )
        elif health.present and (health.reports_car_limit or not health.pedro_family):
            # Only clear once the bridge proves it has the new firmware; a
            # missing bridge keeps any earlier notice.
            ir.async_delete_issue(hass, DOMAIN, update_id)
        if health.capped:
            ir.async_create_issue(
                hass,
                DOMAIN,
                capped_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_CAPPED,
                translation_placeholders={
                    "prefix": prefix,
                    "amps_max": f"{health.amps_max:.0f}",
                    "car_limit": f"{health.car_limit:.0f}",
                    "guide": GUIDE_URL,
                },
                learn_more_url=GUIDE_URL,
            )
        elif health.present and health.amps_max is not None and health.car_limit is not None:
            ir.async_delete_issue(hass, DOMAIN, capped_id)
    return results


def known_tesla_vins(hass: Any) -> list[str]:
    """VINs of Tesla vehicles Home Assistant knows from Tesla integrations."""
    from homeassistant.helpers import device_registry as dr

    from .const import TESLA_INTEGRATIONS
    from .registry_compat import iter_device_entries

    vins: list[str] = []
    for device in iter_device_entries(dr.async_get(hass)):
        for identifier in getattr(device, "identifiers", ()) or ():
            if (
                len(identifier) >= 2
                and identifier[0] in TESLA_INTEGRATIONS
                and len(str(identifier[1])) == 17
                and str(identifier[1]).isalnum()
            ):
                vins.append(str(identifier[1]).upper())
    return list(dict.fromkeys(vins))


def runtime_vin_assignments(
    config: Mapping[str, Any], known_vins: Iterable[str], prefixes: Iterable[str]
) -> dict[str, str]:
    """Bridge prefix -> VIN, only where the car is certain.

    An explicit ``VIN=prefix`` mapping names the car. Otherwise only one known
    Tesla and one bridge are unambiguous; several cars are never guessed,
    whatever the charging provider.
    """
    from .tesla_ble_mapping import TeslaBleMappingError, parse_tesla_ble_vehicle_mapping

    prefixes = list(dict.fromkeys(prefixes))
    vins = list(dict.fromkeys(str(v).upper() for v in known_vins))
    try:
        mapping = parse_tesla_ble_vehicle_mapping(config.get("tesla_ble_vehicle_mapping"))
    except TeslaBleMappingError:
        return {}
    if mapping:
        return {prefix: vin for vin, prefix in mapping.items() if prefix in prefixes}
    if len(vins) == 1 and len(prefixes) == 1:
        return {prefixes[0]: vins[0]}
    return {}


async def async_fill_runtime_vins(hass: Any, entry: Any) -> dict[str, str]:
    """Set the VIN on PowerSync installer-image bridges that don't have one.

    Only an explicit VIN=prefix mapping or a single car and bridge is used.
    This writes the bridge's "Tesla VIN" setting, which is configuration on
    the bridge, not a vehicle command.
    """
    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    prefixes = configured_prefixes(config, hass)
    if not prefixes:
        return {}
    pairs = runtime_vin_assignments(config, known_tesla_vins(hass), prefixes)
    written: dict[str, str] = {}
    for prefix, vin in pairs.items():
        entity_id = f"text.{prefix}_tesla_vin"
        state = hass.states.get(entity_id)
        if state is None or str(state.state).strip().lower() not in ("", "unknown"):
            continue
        await hass.services.async_call(
            "text", "set_value", {"entity_id": entity_id, "value": vin}, blocking=True
        )
        written[prefix] = vin
        _LOGGER.info(
            "Set the Tesla VIN (...%s) on BLE bridge %s from Home Assistant", vin[-4:], prefix
        )
    return written


def enable_runtime_link_sensors(hass: Any, entry: Any) -> list[str]:
    """Enable the BLE link sensor on installer-image bridges.

    Those bridges' ``BLE Status`` watches a placeholder address and stays off,
    so PowerSync reads the link from ``BLE disconnected time``, which the
    bridge firmware ships disabled by default. Only a sensor disabled by that
    default is enabled; a sensor the user disabled is left alone.
    """
    from homeassistant.helpers import entity_registry as er

    from .const import TESLA_BLE_SENSOR_BLE_DISCONNECTED_TIME, TESLA_BLE_TEXT_RUNTIME_VIN

    config = {**getattr(entry, "data", {}), **getattr(entry, "options", {})}
    registry = er.async_get(hass)
    enabled: list[str] = []
    for prefix in configured_prefixes(config, hass):
        marker = registry.async_get(TESLA_BLE_TEXT_RUNTIME_VIN.format(prefix=prefix))
        entity_id = TESLA_BLE_SENSOR_BLE_DISCONNECTED_TIME.format(prefix=prefix)
        sensor = registry.async_get(entity_id)
        if (
            marker is None
            or sensor is None
            or sensor.platform != "esphome"
            or marker.device_id is None
            or sensor.device_id != marker.device_id
            or sensor.disabled_by != er.RegistryEntryDisabler.INTEGRATION
        ):
            continue
        registry.async_update_entity(entity_id, disabled_by=None)
        enabled.append(entity_id)
        _LOGGER.info(
            "Enabled %s so PowerSync can read BLE bridge %s's connection to the car",
            entity_id, prefix,
        )
    return enabled


FIRST_CHECK_DELAY_SECONDS = 120
CHECK_INTERVAL_SECONDS = 15 * 60


def start(hass: Any, entry: Any) -> None:
    """Check after setup settles and every 15 minutes until the entry unloads."""
    from datetime import timedelta

    from homeassistant.helpers.event import async_call_later, async_track_time_interval

    async def _run(_now=None) -> None:
        try:
            await async_fill_runtime_vins(hass, entry)
        except Exception:
            _LOGGER.debug("Tesla BLE VIN fill failed", exc_info=True)
        try:
            enable_runtime_link_sensors(hass, entry)
        except Exception:
            _LOGGER.debug("Tesla BLE link sensor enable failed", exc_info=True)
        try:
            await async_check_tesla_ble_bridges(hass, entry)
        except Exception:
            # A diagnostics notice must never disturb charging control.
            _LOGGER.debug("Tesla BLE bridge health check failed", exc_info=True)

    entry.async_on_unload(async_call_later(hass, FIRST_CHECK_DELAY_SECONDS, _run))
    entry.async_on_unload(
        async_track_time_interval(hass, _run, timedelta(seconds=CHECK_INTERVAL_SECONDS))
    )
