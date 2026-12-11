"""Repairs notice for Home Assistant cores with known security flaws.

Home Assistant 2026.12.2 replaced orjson, whose unpatched flaws allow code
execution when serializing and key rewriting when parsing, with meteorjson.
PowerSync parses its HTTP view bodies through Home Assistant's JSON helpers,
so on older cores those requests share the exposure. PowerSync cannot patch
Core, so it tells the owner to update.
"""

from __future__ import annotations

import re

DOMAIN = "power_sync"
ISSUE_ID = "home_assistant_orjson_update"
MINIMUM_SAFE_VERSION = (2026, 12, 2)
LEARN_MORE_URL = "https://github.com/home-assistant/core/releases/tag/2026.12.2"

_VERSION = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?")


def parse_core_version(version: str) -> tuple[int, int, int] | None:
    """Return (year, month, patch), or None when the string isn't a Core version.

    Pre-releases such as 2026.12.0b3 compare as their base release, so a
    beta of an affected release is still reported.
    """
    match = _VERSION.match(version or "")
    if not match:
        return None
    year, month, patch = match.groups()
    return int(year), int(month), int(patch or 0)


def needs_update(version: str) -> bool:
    """True only for a recognised Core version older than the fixed release."""
    parsed = parse_core_version(version)
    return parsed is not None and parsed < MINIMUM_SAFE_VERSION


def async_check_core_security(hass, version: str | None = None) -> bool:
    """Raise or clear the Repairs notice. Returns True when it is raised."""
    from homeassistant.helpers import issue_registry as ir

    if version is None:
        from homeassistant.const import __version__ as version
    if needs_update(version):
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_ID,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.CRITICAL,
            learn_more_url=LEARN_MORE_URL,
            translation_key=ISSUE_ID,
            translation_placeholders={"version": version},
        )
        return True
    ir.async_delete_issue(hass, DOMAIN, ISSUE_ID)
    return False
