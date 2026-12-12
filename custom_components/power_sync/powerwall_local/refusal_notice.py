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


def async_raise_refusal_notice(hass, entry_id: str, method: str) -> None:
    """Show why local control stopped; ``method`` is the Preferred battery control."""
    from homeassistant.helpers import issue_registry as ir

    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry_id),
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=(f"{ISSUE_PREFIX}_local" if method == "local" else ISSUE_PREFIX),
    )


def async_clear_refusal_notice(hass, entry_id: str) -> None:
    from homeassistant.helpers import issue_registry as ir

    ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
