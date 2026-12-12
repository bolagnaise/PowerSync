"""Repairs notice for a gateway that refuses local battery control.

Powerwall firmware 27.2.0 accepts PowerSync's local key for monitoring but
refuses local battery commands ("authorized client: operation 1770 not
granted"). Re-pairing does not help. Tell the user what PowerSync does about it
instead of leaving them to find refusals in the log.
"""
from __future__ import annotations

from ..const import DOMAIN

ISSUE_PREFIX = "powerwall_local_control_refused"


def issue_id(entry_id: str) -> str:
    return f"{ISSUE_PREFIX}_{entry_id}"


def async_raise_refusal_notice(hass, entry_id: str, method: str, firmware: str | None = None) -> None:
    """Show why local control stopped; ``method`` is the Preferred battery control.

    The notice is persistent and records the refusing firmware, so the hold
    survives a restart (``refused_firmware``). On Local V1R it offers to
    switch Preferred battery control to Automatic.
    """
    from homeassistant.helpers import issue_registry as ir

    local = method == "local"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry_id),
        data={"entry_id": entry_id, "firmware": firmware or ""},
        is_fixable=local,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=(f"{ISSUE_PREFIX}_local" if local else ISSUE_PREFIX),
    )


def refused_firmware(hass, entry_id: str) -> str | None:
    """Firmware recorded by a refusal notice from before a restart.

    Returns "" when a notice exists without a firmware version, and None when
    there is no notice.
    """
    from homeassistant.helpers import issue_registry as ir

    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry_id))
    if issue is None:
        return None
    data = getattr(issue, "data", None)
    firmware = data.get("firmware") if isinstance(data, dict) else None
    return firmware if isinstance(firmware, str) else ""


def async_clear_refusal_notice(hass, entry_id: str) -> None:
    from homeassistant.helpers import issue_registry as ir

    ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
