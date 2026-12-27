"""PowerSync Update Entity.

Polls the GitHub Releases API to detect new versions and surfaces them
through HA's native Updates panel (Settings → System → Updates). Installing is
handed to the Marketplace or HACS, which only look for new versions every day or
two and so often do not offer the release yet.

No authentication required — uses the public GitHub API.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import aiohttp

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, EntityCategory
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    TrackStates,
    async_track_state_change_filtered,
)
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .auto_update import (
    SERVICE_INSTALL,
    UPDATE_DOMAIN,
    UPDATE_PROVIDER_PLATFORMS,
    find_update_provider,
    read_installed_version,
    update_entity_platform,
)
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

GITHUB_REPO = "bolagnaise/PowerSync"
GITHUB_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
SCAN_INTERVAL = timedelta(hours=1)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the PowerSync update entity."""
    coordinator = PowerSyncUpdateCoordinator(hass)
    await coordinator.async_config_entry_first_refresh()
    installed_version = (
        await hass.async_add_executor_job(read_installed_version) or "0.0.0"
    )
    async_add_entities([PowerSyncUpdateEntity(coordinator, entry, installed_version)])


class PowerSyncUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that polls GitHub Releases API."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="PowerSync Update Check",
            update_interval=SCAN_INTERVAL,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch latest release from GitHub."""
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                GITHUB_API_URL,
                headers={"Accept": "application/vnd.github.v3+json"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 403:
                    _LOGGER.debug("GitHub API rate limited, will retry next cycle")
                    return self.data or {}
                if resp.status != 200:
                    raise UpdateFailed(f"GitHub API returned {resp.status}")
                data = await resp.json()
                tag = data.get("tag_name", "")
                version = tag.lstrip("v")
                return {
                    "latest_version": version,
                    "release_url": data.get("html_url", ""),
                    "release_notes": data.get("body", ""),
                    "published_at": data.get("published_at", ""),
                }
        except aiohttp.ClientError as err:
            raise UpdateFailed(f"GitHub API request failed") from err


class PowerSyncUpdateEntity(CoordinatorEntity, UpdateEntity):
    """Update entity for PowerSync."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_restart_required = True
    _attr_has_entity_name = True
    _attr_name = "Update"

    def __init__(
        self,
        coordinator: PowerSyncUpdateCoordinator,
        entry: ConfigEntry,
        installed_version: str,
    ) -> None:
        """Initialize the update entity."""
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_update"
        self._installed = installed_version
        self._notified_version: str | None = None
        self._can_install = False

    async def async_added_to_hass(self) -> None:
        """Run when entity is added — check for update immediately."""
        await super().async_added_to_hass()
        self._can_install = find_update_provider(self.hass) is not None
        self.async_on_remove(
            async_track_state_change_filtered(
                self.hass,
                TrackStates(False, set(), {UPDATE_DOMAIN}),
                self._async_update_entity_changed,
            ).async_remove
        )
        self._check_and_notify()

    @callback
    def _async_update_entity_changed(self, event: Event) -> None:
        """Follow the Marketplace or HACS loading, going away or downloading."""
        entity_id = event.data[ATTR_ENTITY_ID]
        if (
            entity_id == self.entity_id
            or update_entity_platform(self.hass, entity_id)
            not in UPDATE_PROVIDER_PLATFORMS
        ):
            return
        self.hass.async_create_task(
            self._async_refresh_install_state(), name=f"{DOMAIN}_update_state"
        )

    async def _async_refresh_install_state(self) -> None:
        """Re-read what is on disk and whether it can be updated from here."""
        # Unreadable while a download is replacing the files: keep the last one
        installed = (
            await self.hass.async_add_executor_job(read_installed_version)
            or self._installed
        )
        can_install = find_update_provider(self.hass) is not None
        if (installed, can_install) != (self._installed, self._can_install):
            self._installed = installed
            self._can_install = can_install
            self.async_write_ha_state()

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Have the Marketplace or HACS download the release."""
        target = (version or self.latest_version or "").strip().lstrip("v")
        await self._async_refresh_install_state()
        if target == self._installed:
            return
        provider = find_update_provider(self.hass)
        if provider is None:
            raise HomeAssistantError(
                "PowerSync can only be updated from here when it was installed "
                "through the Home Assistant Marketplace or HACS"
            )
        try:
            await self.hass.services.async_call(
                UPDATE_DOMAIN,
                SERVICE_INSTALL,
                {ATTR_ENTITY_ID: provider.entity_id, "version": f"v{target}"},
                blocking=True,
                # The Marketplace checks who asks has accepted its warning
                context=self._context,
            )
        finally:
            await self._async_refresh_install_state()

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._check_and_notify()
        super()._handle_coordinator_update()

    def _check_and_notify(self) -> None:
        """Create persistent notification if a newer version is available."""
        from .notification_preferences import update_alerts_enabled

        if not self.coordinator.data or not self.hass or not update_alerts_enabled(self.hass):
            return
        latest = self.coordinator.data.get("latest_version")
        if not latest or latest == self._installed or latest == self._notified_version:
            return
        # Only notify for newer versions, not downgrades
        try:
            from packaging.version import Version
            if Version(latest) <= Version(self._installed):
                return
        except Exception:
            try:
                if tuple(int(x) for x in latest.split(".")) <= tuple(int(x) for x in self._installed.split(".")):
                    return
            except ValueError:
                return
        self._notified_version = latest
        release_url = self.coordinator.data.get("release_url", "")
        notes_line = f"\n\n[View release notes]({release_url})" if release_url else ""
        self.hass.async_create_task(
            self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": "PowerSync Update Available",
                    "message": (
                        f"PowerSync **v{latest}** is available "
                        f"(installed: v{self._installed}).{notes_line}"
                    ),
                    "notification_id": f"power_sync_update_{latest}",
                },
            )
        )
        _LOGGER.info("PowerSync update available: v%s → v%s", self._installed, latest)

    @property
    def device_info(self) -> dict[str, Any]:
        """Return device info."""
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": "PowerSync",
            "manufacturer": "PowerSync",
        }

    @property
    def supported_features(self) -> UpdateEntityFeature:
        """Offer installing only while something is there to do it."""
        if not self._can_install:
            return UpdateEntityFeature.RELEASE_NOTES
        return (
            UpdateEntityFeature.INSTALL
            | UpdateEntityFeature.SPECIFIC_VERSION
            | UpdateEntityFeature.RELEASE_NOTES
        )

    @property
    def installed_version(self) -> str | None:
        """Return the version on disk, which may still need a restart to run."""
        return self._installed

    @property
    def latest_version(self) -> str | None:
        """Return the latest available version."""
        if self.coordinator.data:
            return self.coordinator.data.get("latest_version")
        return self._installed

    @property
    def release_url(self) -> str | None:
        """Return the release URL."""
        if self.coordinator.data:
            return self.coordinator.data.get("release_url")
        return None

    async def async_release_notes(self) -> str | None:
        """Return the release notes."""
        if self.coordinator.data:
            return self.coordinator.data.get("release_notes")
        return None
