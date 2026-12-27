"""Home presence of a sleeping Tesla from the site's own Wall Connector.

After a Home Assistant restart a sleeping Tesla has no location until it next
wakes, although the home's Wall Connector still reports which car is plugged
in. The Powerwall site's live status carries the connector's state and that
VIN in one record, so both describe the same moment and the same home.
"""

from __future__ import annotations

import ast
from datetime import timedelta
import json
import math
import re
from typing import Any

from .const import DOMAIN
from .ev_load import is_current_ev_power_observation

# Live status can be a minute old on receipt, and one missed poll is normal.
WALL_CONNECTOR_PRESENCE_MAX_AGE = timedelta(minutes=5)

# Plugged-in state codes, matching the energy coordinator and vehicle status.
_CONNECTED_STATES = (4, 6, 7, 11)
_MIN_CHARGING_WATTS = 50.0
_VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _records(raw: Any) -> list[dict]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            try:
                raw = ast.literal_eval(raw)
            except (ValueError, SyntaxError):
                return []
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def home_wall_connector_reports_vehicle(
    hass: Any, config_entry: Any, vehicle_vin: str | None
) -> bool:
    """Whether a home Wall Connector is connected to exactly this car now.

    A connector can keep the last VIN after the car leaves, so the VIN counts
    only in a current record that also says a car is connected.
    """
    vin = str(vehicle_vin or "").strip().upper()
    if not _VIN_RE.fullmatch(vin):
        return False
    domain_data = (getattr(hass, "data", None) or {}).get(DOMAIN)
    if not isinstance(domain_data, dict):
        return False
    entry_data = domain_data.get(getattr(config_entry, "entry_id", None))
    if not isinstance(entry_data, dict):
        return False
    coordinator = entry_data.get("tesla_coordinator")
    data = getattr(coordinator, "data", None)
    if (
        not isinstance(data, dict)
        or getattr(coordinator, "last_update_success", False) is not True
        or not is_current_ev_power_observation(
            data.get("site_measured_at"), max_age=WALL_CONNECTOR_PRESENCE_MAX_AGE
        )
    ):
        return False
    for record in _records(data.get("wall_connectors_raw")):
        if str(record.get("vin") or record.get("vehicle_vin") or "").strip().upper() != vin:
            continue
        if (
            _number(record.get("wall_connector_state")) in _CONNECTED_STATES
            or (_number(record.get("wall_connector_power")) or 0.0) > _MIN_CHARGING_WATTS
        ):
            return True
    return False
