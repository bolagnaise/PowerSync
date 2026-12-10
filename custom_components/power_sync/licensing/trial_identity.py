"""System identifiers sent with a licence refresh so a free trial is one per system.

Only identifiers the integration already holds are sent: never credentials,
tokens or addresses. PowerSync Cloud stores them as keyed hashes.
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping

from ..const import (
    BATTERY_SYSTEM_ALPHAESS,
    BATTERY_SYSTEM_FOXESS,
    BATTERY_SYSTEM_SIGENERGY,
    BATTERY_SYSTEM_TESLA,
    CONF_ALPHAESS_CLOUD_SERIAL,
    CONF_BATTERY_SYSTEM,
    CONF_ENPHASE_SERIAL,
    CONF_FOXESS_CLOUD_DEVICE_SN,
    CONF_POWERWALL_LOCAL_ENERGY_SITE_ID,
    CONF_SIGENERGY_STATION_ID,
    CONF_TESLA_ENERGY_SITE_ID,
)

MAX_SYSTEMS = 8
MAX_ID_LENGTH = 64

# (provider reported to Cloud, settings keys in preference order). Provider names
# match Cloud's system_provider values where Cloud supports the system.
_SOURCES: dict[str, tuple[str, tuple[str, ...]]] = {
    BATTERY_SYSTEM_TESLA: ("tesla", (CONF_TESLA_ENERGY_SITE_ID, CONF_POWERWALL_LOCAL_ENERGY_SITE_ID)),
    BATTERY_SYSTEM_FOXESS: ("foxess", (CONF_FOXESS_CLOUD_DEVICE_SN,)),
    BATTERY_SYSTEM_SIGENERGY: ("sigenergy", (CONF_SIGENERGY_STATION_ID,)),
    BATTERY_SYSTEM_ALPHAESS: ("alphaess", (CONF_ALPHAESS_CLOUD_SERIAL,)),
}


def _clean(value) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    return text if text and len(text) <= MAX_ID_LENGTH else None


def trial_system_identities(entries: Iterable[Mapping]) -> list[dict[str, str]]:
    """Return [{provider, id}] for every configured system with a known identifier.

    Each item of ``entries`` is a config entry's merged data and options.
    """
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(provider: str, value) -> None:
        ident = _clean(value)
        if ident and (provider, ident.upper()) not in seen and len(found) < MAX_SYSTEMS:
            seen.add((provider, ident.upper()))
            found.append({"provider": provider, "id": ident})

    for settings in entries:
        brand = settings.get(CONF_BATTERY_SYSTEM)
        # Legacy entries carry no brand: use whichever brand's identifier is present.
        sources = [_SOURCES[brand]] if brand in _SOURCES else [] if brand else list(_SOURCES.values())
        for provider, keys in sources:
            value = next((settings.get(key) for key in keys if _clean(settings.get(key))), None)
            if value is not None:
                add(provider, value)
                break
        # An Envoy serial identifies the site whichever battery is configured.
        add("enphase", settings.get(CONF_ENPHASE_SERIAL))
    return found


def hashed_instance_id(instance_id) -> str | None:
    """SHA-256 of Home Assistant's instance ID, so Cloud never sees the raw ID."""
    text = _clean(instance_id)
    return hashlib.sha256(f"powersync-trial-instance:{text}".encode()).hexdigest() if text else None
