"""Compatibility helpers for Home Assistant registry API transitions."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import inspect
import re
from typing import Any


def iter_device_entries(device_registry: Any) -> Iterable[Any]:
    """Iterate device entries on supported Home Assistant registry versions.

    Home Assistant 2024.8 exposes ``devices`` as a mapping, while newer
    releases expose an iterable view and deprecate mapping methods on it.
    """
    devices = getattr(device_registry, "devices", ())
    if isinstance(devices, Mapping):
        return devices.values()
    return devices


def is_vehicle_location_tracker(entity: Any) -> bool:
    """Whether a vehicle's registry entity is its geographic location tracker.

    Home Assistant names entities without a device prefix in some setups
    (``device_tracker.location``), and users can rename them, so the provider's
    own ``<vin>-location`` unique ID counts as well as the entity ID.
    """
    domain, _, object_id = str(entity.entity_id).lower().partition(".")
    if domain != "device_tracker":
        return False
    if "_location" in object_id or re.fullmatch(r"location(?:_\d+)?", object_id):
        return True
    unique_id = str(getattr(entity, "unique_id", None) or "").lower()
    return unique_id.endswith("-location")


def device_parent_info(
    hass: Any | None,
    parent_id: str,
    parent_identifier: tuple[str, str],
) -> dict[str, Any]:
    """Return the supported Home Assistant child-device link field.

    ``via_device`` is accepted by the minimum supported HA release, while
    newer releases expose the resolved ``via_device_id`` field.  Inspect the
    live registry contract so the metadata passed to entity registration never
    contains an argument that the installed HA version rejects.
    """
    if hass is not None:
        try:
            from homeassistant.helpers import device_registry as dr

            registry = dr.async_get(hass)
            parameters = inspect.signature(
                registry.async_get_or_create
            ).parameters
        except (ImportError, AttributeError, OSError, TypeError, ValueError):
            parameters = {}
        if "via_device_id" in parameters:
            return {"via_device_id": parent_id}

    return {"via_device": parent_identifier}


def amber_source_active(entry: Any) -> bool:
    """Whether the entry still takes prices from Amber.

    Entries without a stored provider predate the setting and are Amber.
    """
    def _get(key: str, default: Any) -> Any:
        options = getattr(entry, "options", None) or {}
        data = getattr(entry, "data", None) or {}
        return options.get(key, data.get(key, default))

    provider = _get("electricity_provider", "amber")
    if provider == "amber":
        return True
    return provider == "flow_power" and _get("flow_power_price_source", "amber") == "amber"


def remove_inactive_entry_rows(
    entity_registry: Any,
    *,
    platform: str,
    entry_id: str,
    entity_domain: str,
    keys: Iterable[str],
) -> list[str]:
    """Remove this entry's registry rows whose unique-ID key is in ``keys``.

    Only rows owned by ``platform`` and ``entry_id`` in ``entity_domain`` are
    touched, and the unique ID must be ``<entry_id>_<key>`` or
    ``<platform>_<entry_id>_<key>`` exactly.
    """
    wanted = set(keys)
    prefixes = (f"{entry_id}_", f"{platform}_{entry_id}_")
    removed: list[str] = []
    for entity in list(entity_registry.entities.values()):
        if (
            getattr(entity, "platform", None) != platform
            or getattr(entity, "config_entry_id", None) != entry_id
            or not str(entity.entity_id).startswith(f"{entity_domain}.")
        ):
            continue
        unique_id = str(getattr(entity, "unique_id", "") or "")
        key = next(
            (unique_id[len(p):] for p in prefixes if unique_id.startswith(p)),
            None,
        )
        if key in wanted:
            entity_registry.async_remove(entity.entity_id)
            removed.append(entity.entity_id)
    return removed


# Entities created only by the native Amber Smart Shift battery connection.
# ``battery_mode`` and the force charge/discharge switches are shared with
# other battery systems, so they are deliberately not listed.
AMBER_SMARTSHIFT_ENTITY_KEYS: dict[str, tuple[str, ...]] = {
    "sensor": (
        "amber_override",
        "amber_control_owner",
        "amber_command_status",
        "amber_power_state",
        "amber_last_battery_poll",
        "amber_battery_capacity",
        "amber_interval_import_cost",
        "amber_interval_export_earnings",
        "amber_interval_net_earnings",
    ),
    "switch": ("amber_smartshift",),
    "binary_sensor": ("amber_battery_connection",),
}


def remove_inactive_amber_smartshift_rows(
    entity_registry: Any, *, platform: str, entry_id: str
) -> list[str]:
    """Remove Smart Shift rows after the entry moves to another battery system.

    The dashboard shows Amber battery controls in place of the normal ones
    while these entities exist, even when they are unavailable.
    """
    removed: list[str] = []
    for entity_domain, keys in AMBER_SMARTSHIFT_ENTITY_KEYS.items():
        removed.extend(
            remove_inactive_entry_rows(
                entity_registry,
                platform=platform,
                entry_id=entry_id,
                entity_domain=entity_domain,
                keys=keys,
            )
        )
    return removed
