"""Repairs fix flows for PowerSync."""
from __future__ import annotations

from typing import Any

from homeassistant import data_entry_flow
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant

from .powerwall_local.refusal_notice import ISSUE_PREFIX


class SwitchToAutomaticFlow(RepairsFlow):
    """Local V1R is refused by the gateway: switch Preferred battery control to Automatic."""

    def __init__(self, entry_id: str | None) -> None:
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> data_entry_flow.FlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> data_entry_flow.FlowResult:
        if user_input is None:
            return self.async_show_form(step_id="confirm")
        entry = (self.hass.config_entries.async_get_entry(self._entry_id)
                 if self._entry_id else None)
        if entry is None:
            return self.async_abort(reason="entry_missing")
        from homeassistant.exceptions import HomeAssistantError
        from .powerwall_local.control_method import set_control_method
        try:
            await set_control_method(self.hass, entry, "auto")
        except HomeAssistantError:
            return self.async_abort(reason="switch_failed")
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the fix flow for a fixable PowerSync issue."""
    if issue_id.startswith(ISSUE_PREFIX):
        entry_id = data.get("entry_id") if isinstance(data, dict) else None
        return SwitchToAutomaticFlow(entry_id if isinstance(entry_id, str) else None)
    raise ValueError(f"No fix flow for issue {issue_id}")
