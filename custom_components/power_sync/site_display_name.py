"""The user's own name for their site, shown at the top of the mobile app.

The name is cosmetic: it lives in the config entry options and saving it
does not reload the integration. An empty name means the app shows its
default title.
"""

from __future__ import annotations

import unicodedata
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .const import DOMAIN

CONF_SITE_DISPLAY_NAME = "site_display_name"
SITE_DISPLAY_NAME_MAX_LENGTH = 40


def normalize_site_display_name(value: Any) -> str:
    """Return a tidy site name, or raise ValueError for an unusable one.

    Whitespace runs collapse to one space and control characters are
    refused. An empty or blank value clears the name.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Site name must be text.")
    if any(unicodedata.category(ch) == "Cc" and not ch.isspace() for ch in value):
        raise ValueError("Site name can't contain control characters.")
    name = " ".join(value.split())
    if len(name) > SITE_DISPLAY_NAME_MAX_LENGTH:
        raise ValueError(
            f"Site name must be {SITE_DISPLAY_NAME_MAX_LENGTH} characters or fewer."
        )
    return name


def site_display_name(entry: Any) -> str:
    """Return the saved name for an entry, or an empty string."""
    try:
        return normalize_site_display_name(entry.options.get(CONF_SITE_DISPLAY_NAME))
    except ValueError:
        return ""


class SiteDisplayNameView(HomeAssistantView):
    """GET and POST /api/power_sync/site_name."""

    url = "/api/power_sync/site_name"
    name = "api:power_sync:site_name"
    requires_auth = True

    def __init__(self, hass) -> None:
        self._hass = hass

    def _entry(self):
        """The first loaded PowerSync entry, as the app's other endpoints use."""
        loaded = self._hass.data.get(DOMAIN, {})
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id in loaded:
                return entry
        return None

    @staticmethod
    def _body(name: str) -> dict[str, Any]:
        return {
            "success": True,
            "site_name": name,
            "max_length": SITE_DISPLAY_NAME_MAX_LENGTH,
        }

    async def get(self, request):
        entry = self._entry()
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync entry not found"}, status=404
            )
        return web.json_response(self._body(site_display_name(entry)))

    async def post(self, request):
        entry = self._entry()
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync entry not found"}, status=404
            )
        try:
            data = await request.json()
            if not isinstance(data, dict) or "site_name" not in data:
                raise ValueError("Provide site_name.")
            name = normalize_site_display_name(data["site_name"])
        except (TypeError, ValueError) as err:
            return web.json_response({"success": False, "error": str(err)}, status=400)
        options = dict(entry.options)
        if name:
            options[CONF_SITE_DISPLAY_NAME] = name
        else:
            options.pop(CONF_SITE_DISPLAY_NAME, None)
        if options != dict(entry.options):
            # A display name needs no integration reload.
            entry_data = self._hass.data.get(DOMAIN, {}).get(entry.entry_id)
            if isinstance(entry_data, dict):
                entry_data["_skip_reload"] = True
            self._hass.config_entries.async_update_entry(entry, options=options)
        return web.json_response(self._body(name))
