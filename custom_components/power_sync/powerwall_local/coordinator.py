"""DataUpdateCoordinator for Powerwall local monitoring.

Runs alongside the existing ``TeslaEnergyCoordinator`` (cloud) and provides a
low-latency local snapshot every ``POWERWALL_LOCAL_POLL_INTERVAL`` seconds
when the gateway is paired. When unreachable the coordinator does not raise —
it leaves ``snapshot`` at ``None`` so consumers know to fall back to cloud data.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from ..const import (
    CONF_POWERWALL_LOCAL_PAIRED,
    DOMAIN,
    POWERWALL_LOCAL_POLL_INTERVAL,
    TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS,
)
from ..tesla_calibration import (
    CALIBRATION_SOURCE_LOCAL_ALERT,
    CALIBRATION_SOURCE_MODE_STICK,
    CALIBRATION_CYCLE_FULL_SOC,
    CALIBRATION_CYCLE_LOW_SOC,
    CALIBRATION_EXPORT_REFUSED_KEY,
    CALIBRATION_EXPORT_REFUSED_LATCH_KEY,
    CALIBRATION_EXPORT_REFUSED_SINCE_KEY,
    CALIBRATION_IGNORED_CHARGE_MAX_SOC,
    CALIBRATION_IGNORED_CHARGE_MAX_W,
    CALIBRATION_IGNORED_CHARGE_MIN_TARGET_W,
    CALIBRATION_REFUSED_DISCHARGE_MAX_W,
    CALIBRATION_REFUSED_DISCHARGE_MIN_IMPORT_W,
    CALIBRATION_REFUSED_DISCHARGE_MIN_SOC,
    CALIBRATION_REFUSED_DISCHARGE_RESERVE_MARGIN,
    CALIBRATION_REQUEST_ACK_KEY,
    CALIBRATION_TAKEOVER_CONFIRM_SECONDS,
    CALIBRATION_TAKEOVER_LATCH_KEY,
    CALIBRATION_TAKEOVER_MAX_SECONDS,
    CALIBRATION_TAKEOVER_MIN_DISCHARGE_W,
    CALIBRATION_TAKEOVER_SINCE_KEY,
    calibration_sources,
    clear_calibration_export_refusal,
    dispatch_calibration_state,
    powerwall_calibration_alert_active,
    powerwall_calibration_alert_names,
    powerwall_calibration_request_only,
    set_calibration_source,
)
from .client import PowerwallLocalClient, PowerwallSnapshot, PowerwallVersion
from .exceptions import (
    PowerwallLocalError,
    PowerwallSignatureError,
    PowerwallUnreachableError,
)

_LOGGER = logging.getLogger(__name__)

# Hard ceiling on a single snapshot fetch. The transport's per-request
# ClientTimeout is 8s, but that relies on event-loop timer callbacks — when the
# loop is briefly blocked (weak hardware / startup load) those timers fire late
# and a dead-gateway connect can run to the OS TCP timeout (~100s). That long
# block during the first refresh exceeds HA's bootstrap window and crash-loops
# setup, so wrap every fetch in an explicit ceiling well under the per-request
# budget's worst case but far below the runaway.
POWERWALL_LOCAL_SNAPSHOT_TIMEOUT = 15.0
POWERWALL_LOCAL_DIAGNOSTICS_INTERVAL = 300.0
POWERWALL_LOCAL_DIAGNOSTICS_TIMEOUT = 15.0
# Components run in the background, off the meter path. The read includes RSA
# signing in a worker thread plus the gateway's answer; 1.5 s timed out on
# ordinary gateways and HA hosts, so the string scan went stale and the Fleet
# fallback kept running.
POWERWALL_COMPONENTS_TIMEOUT = 5.0
POWERWALL_COMPONENTS_RETRY_INTERVAL = 30
# A meter scan this slow means the gateway is struggling; skip the extra
# component read. A normal signed DCQ + config read can take over 2 s, so the
# 2 s poll interval is too tight a limit (it starved PW3 string scans).
POWERWALL_COMPONENTS_SLOW_SCAN_SECONDS = 5.0
# Component readings feed diagnostics only. Reading them on every 2s meter poll
# added a third signed V1R request per poll, so refresh them on a slower cadence.
POWERWALL_COMPONENTS_INTERVAL = 30.0
POWERWALL_LOCAL_STRING_MAX_AGE = 2 * POWERWALL_COMPONENTS_INTERVAL
# Back off the meter poll while the gateway times out or returns incomplete
# data, so a struggling gateway is not read harder. Dispatch renewals take
# their own fresh snapshot and are not affected by this cadence.
POWERWALL_LOCAL_BACKOFF_MAX_INTERVAL = 10.0
POWERWALL_CALIBRATION_CLEAR_POLLS = 3
_BACKUP_RESERVE_WRITE_LOCAL_KEY = "powerwall_local_backup_reserve_write_local_pct"
_BACKUP_RESERVE_WRITE_USER_KEY = "powerwall_local_backup_reserve_write_user_pct"
_CLOUD_FALLBACK_PENDING_KEY = "powerwall_local_cloud_fallback_pending"


class PowerwallLocalCoordinator(DataUpdateCoordinator[PowerwallSnapshot | None]):
    """Polls the Powerwall gateway directly for live telemetry."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: PowerwallLocalClient,
        *,
        entry: ConfigEntry,
    ) -> None:
        # Modern HA DataUpdateCoordinator requires config_entry in __init__
        # otherwise async_config_entry_first_refresh() raises
        # "only supported for coordinators with a config entry". Passing
        # it as a keyword works on HA 2024.11+ without breaking older
        # releases (they ignore unknown kwargs).
        try:
            super().__init__(
                hass,
                _LOGGER,
                name=f"powerwall_local_{entry.entry_id}",
                update_interval=timedelta(seconds=POWERWALL_LOCAL_POLL_INTERVAL),
                config_entry=entry,
            )
        except TypeError:
            # HA < 2024.11 — no config_entry kwarg on the base class.
            super().__init__(
                hass,
                _LOGGER,
                name=f"powerwall_local_{entry.entry_id}",
                update_interval=timedelta(seconds=POWERWALL_LOCAL_POLL_INTERVAL),
            )
        self._client = client
        self._entry_id = entry.entry_id
        self._consecutive_failures = 0
        self._last_success_ts: float | None = None
        self._last_success_monotonic: float | None = None
        # Flips True when the gateway rejects our RSA signature — ie the
        # user revoked the key from the Tesla app or did a factory reset.
        # Surfaces via the app banner and a re-pair push notification.
        self._needs_repair = False
        self._v1r_diagnostics: dict[str, Any] = {
            "available": False,
            "last_attempt_ts": None,
            "last_success_ts": None,
            "error": None,
            "system_info": None,
            "networking": None,
            "internet": None,
        }
        self._v1r_diagnostics_last_attempt_monotonic: float | None = None
        self._v1r_diagnostics_task: asyncio.Task[None] | None = None
        self._v1r_components_task: asyncio.Task[None] | None = None
        self._v1r_components_retry_at = 0.0
        self._v1r_components_next_at = 0.0
        self._v1r_components: dict[str, Any] | None = None
        self._poll_backoff_level = 0
        self._calibration_notification_tasks: set[asyncio.Task[None]] = set()

        # DataUpdateCoordinator pauses its periodic schedule when it has zero
        # listeners (HA 2023.x+ optimisation). Entity listeners attach in
        # ``async_added_to_hass`` which races with our coordinator setup —
        # if sensors win the race, ``_local_coordinator()`` returns None and
        # the listener is never added, leaving the coordinator silent forever
        # after its one-shot first refresh. Anchor a keep-alive no-op listener
        # at construction so the schedule stays armed regardless of who else
        # subscribes downstream.
        self._keepalive_unsub = self.async_add_listener(self._keepalive_noop)

    @staticmethod
    def _keepalive_noop() -> None:
        """No-op listener that exists solely to keep the periodic poll armed."""
        return

    @property
    def needs_repair(self) -> bool:
        return self._needs_repair

    @property
    def client(self) -> PowerwallLocalClient:
        return self._client

    @property
    def last_success_ts(self) -> float | None:
        return self._last_success_ts

    @property
    def last_success_monotonic(self) -> float | None:
        return self._last_success_monotonic

    @property
    def reachable(self) -> bool:
        if self._consecutive_failures != 0:
            return False
        last_success = self._last_success_monotonic
        return (
            last_success is not None
            and time.monotonic() - last_success
            <= TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS
        )

    def replace_client(self, client: PowerwallLocalClient) -> None:
        """Swap in a new client (eg after re-pair) without resetting the coordinator."""
        task = getattr(self, "_v1r_components_task", None)
        if task is not None:
            task.cancel()
        self._v1r_components_retry_at = 0.0
        self._v1r_components_next_at = 0.0
        self._v1r_components = None
        # A re-paired gateway starts from the normal cadence and must show a
        # complete reading again before incomplete reads slow its poll.
        self._seen_complete_snapshot = False
        self._poll_backoff_level = 0
        if getattr(self, "update_interval", None) is not None:
            self.update_interval = timedelta(seconds=POWERWALL_LOCAL_POLL_INTERVAL)
        self._client = client
        self._consecutive_failures = 0

    async def _async_update_data(self) -> PowerwallSnapshot | None:
        client = self._client
        if not client.local_access_enabled:
            return None

        # Common API diagnostics must keep retrying on their own cadence even
        # when DCQ telemetry remains unavailable after startup.
        self._schedule_v1r_diagnostics_if_due()
        try:
            snap = await asyncio.wait_for(
                client.get_snapshot(),
                timeout=POWERWALL_LOCAL_SNAPSHOT_TIMEOUT,
            )
        except (asyncio.TimeoutError, TimeoutError) as err:
            self._consecutive_failures += 1
            self._set_poll_backoff(True)
            if self._consecutive_failures <= 3:
                _LOGGER.debug(
                    "Powerwall local snapshot timed out after %.0fs (attempt %s)",
                    POWERWALL_LOCAL_SNAPSHOT_TIMEOUT,
                    self._consecutive_failures,
                )
            raise UpdateFailed(
                "Powerwall unreachable: snapshot timed out after "
                f"{POWERWALL_LOCAL_SNAPSHOT_TIMEOUT:.0f}s"
            ) from err
        except PowerwallSignatureError as err:
            # Gateway no longer recognises our RSA key — usually means the
            # user revoked it from the Tesla app, or the gateway was
            # factory-reset. Flip the paired flag off so the re-pair banner
            # shows in the mobile app, fire a push notification once, and
            # stop trying to poll.
            if not self._needs_repair:
                self._needs_repair = True
                await self._handle_key_rejected(err)
            raise UpdateFailed(f"Powerwall key rejected: {err}") from err
        except PowerwallUnreachableError as err:
            self._consecutive_failures += 1
            self._set_poll_backoff(True)
            if self._consecutive_failures <= 3:
                _LOGGER.debug(
                    "Powerwall local unreachable (attempt %s): %s",
                    self._consecutive_failures,
                    err,
                )
            raise UpdateFailed(f"Powerwall unreachable: {err}") from err
        except PowerwallLocalError as err:
            self._consecutive_failures += 1
            self._set_poll_backoff(True)
            raise UpdateFailed(f"Powerwall local error: {err}") from err

        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        cloud_fallback_pending = isinstance(entry_data, dict) and entry_data.pop(
            _CLOUD_FALLBACK_PENDING_KEY, False
        )
        if not cloud_fallback_pending:
            self._last_success_ts = time.time()
            self._last_success_monotonic = time.monotonic()
        self._consecutive_failures = 0
        # Incomplete reads only count once this gateway has shown it reports
        # every meter, so a site that never does is not slowed permanently.
        if self._snapshot_complete(snap):
            self._seen_complete_snapshot = True
            self._set_poll_backoff(False)
        else:
            self._set_poll_backoff(getattr(self, "_seen_complete_snapshot", False))
        self._discard_unverified_backup_reserve(snap)
        await self._sync_calibration_alert(snap)
        # A poll can have started before a settings write. Apply newer signed
        # readback only to those settings; never refresh meter/SOC evidence.
        records = entry_data.get("powerwall_setting_observations", {})
        observed_at = getattr(snap, "observed_monotonic", 0) or 0
        for attribute, record in list(records.items()):
            if record["source"] == "local" and observed_at < record["at"]:
                setattr(snap, attribute, record["value"])
            elif (record["source"] == "local" and getattr(snap, attribute, None) is None
                  and time.monotonic() - record["at"] < TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS):
                # Keep independent confirmation at its original age. A newer
                # DCQ without config must not acquire that older setting.
                continue
            elif record["source"] != "local" and (
                observed_at < record["at"] or (
                    getattr(snap, attribute, None) != record["value"]
                    and time.monotonic() - record["at"] < TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS
                )
            ):
                setattr(snap, attribute, None)
            else:
                records.pop(attribute, None)
        if self._client is client:
            self._update_v1r_components(snap)
            snap.v1r_components = getattr(self, "_v1r_components", None)
            snap.solar_strings = entry_data.get("solar_string_diagnostics")
        return snap

    @staticmethod
    def _snapshot_complete(snap: PowerwallSnapshot) -> bool:
        values = (snap.soc, snap.battery_w, snap.grid_w, snap.load_w, snap.solar_w)
        return all(type(v) in (int, float) and math.isfinite(v) for v in values)

    def _set_poll_backoff(self, degraded: bool) -> None:
        """Slow the meter poll while reads fail or are incomplete; reset on a good read."""
        if getattr(self, "update_interval", None) is None:
            # Polling was stopped (unpair/unload); never re-arm it here.
            return
        level = getattr(self, "_poll_backoff_level", 0)
        level = min(level + 1, 3) if degraded else 0
        self._poll_backoff_level = level
        self.update_interval = timedelta(seconds=min(
            POWERWALL_LOCAL_POLL_INTERVAL * 2 ** level,
            POWERWALL_LOCAL_BACKOFF_MAX_INTERVAL,
        ))

    def _update_v1r_components(self, snap: PowerwallSnapshot) -> None:
        """Collect read-only component telemetry alongside successful meter polls."""
        if getattr(self, "_v1r_components_stopped", False):
            return
        version = getattr(self._client, "version", None)
        if version not in (PowerwallVersion.PW2, PowerwallVersion.PW3):
            return
        dcq = snap.raw.get("dcq")
        scanned_at = datetime.now(timezone.utc).isoformat()
        task = getattr(self, "_v1r_components_task", None)
        if task is not None and not task.done():
            return
        now = time.monotonic()
        if (
            version == PowerwallVersion.PW2
            or now < getattr(self, "_v1r_components_retry_at", 0.0)
            or (snap.observed_monotonic is not None
                and now - snap.observed_monotonic >= POWERWALL_COMPONENTS_SLOW_SCAN_SECONDS)
        ):
            self._publish_legacy_solar_strings(
                dcq, scanned_at, mark_empty=version == PowerwallVersion.PW2,
            )
            return
        if now < getattr(self, "_v1r_components_next_at", 0.0):
            # Keep the last component readings until the next slow refresh.
            return
        self._v1r_components_next_at = now + POWERWALL_COMPONENTS_INTERVAL
        self._v1r_components_task = self.hass.async_create_task(
            self._async_refresh_v1r_components(self._client, dcq, scanned_at),
            f"powerwall_v1r_components_{self._entry_id}",
        )

    async def _async_refresh_v1r_components(
        self, client: PowerwallLocalClient, dcq: dict[str, Any] | None, dcq_scanned_at: str,
    ) -> None:
        """Publish the latest component response without gating meter freshness."""
        try:
            payload = await asyncio.wait_for(
                client.get_pw3_components(), timeout=POWERWALL_COMPONENTS_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Powerwall V1R components unavailable: %s", err)
            payload = None
        if self._client is not client or getattr(self, "_v1r_components_stopped", False):
            return
        if not isinstance(payload, dict):
            payload = {}
        components = payload.get("components")
        components = {
            key: components[key]
            for key in ("pch", "pws", "bms", "hvp", "baggr")
            if isinstance(components, dict) and isinstance(components.get(key), list)
        }
        has_components = any(components.values())
        if not has_components:
            self._v1r_components_retry_at = time.monotonic() + POWERWALL_COMPONENTS_RETRY_INTERVAL
        pw3_can = payload.get("pw3Can")
        scanned_at = datetime.now(timezone.utc).isoformat()
        self._v1r_components = {
            "last_scan": scanned_at,
            "components": components,
            "pw3_can": pw3_can,
        } if has_components or pw3_can else None
        from .fleet_api_bms import normalize_pw3_components_strings

        readings = normalize_pw3_components_strings({"components": components})
        if readings is not None:
            self._publish_solar_strings(readings, scanned_at)
        elif not self._publish_legacy_solar_strings(dcq, dcq_scanned_at) and has_components:
            # The gateway answered: no active strings (PV_Standby at night, or
            # no DC solar). Report that locally, as the Fleet fallback would,
            # so the fallback does not keep re-reading it.
            self._publish_no_solar_strings(scanned_at)

    def _publish_legacy_solar_strings(
        self, dcq: dict[str, Any] | None, scanned_at: str, *, mark_empty: bool = False,
    ) -> bool:
        """Publish PVAC strings from a DCQ; return True when strings were published.

        ``mark_empty`` (PW2): a DCQ with no PVAC strings is still a fresh local
        answer, so stamp the scan without replacing the last readings. That
        stops the Fleet fallback for Powerwall 2 sites without Powerwall+ DC
        solar and rides out a PVAC block missing from one poll.
        """
        from .fleet_api_bms import normalize_legacy_pvac_strings

        if not isinstance(dcq, dict):
            return False
        readings = normalize_legacy_pvac_strings(dcq)
        if readings is not None:
            self._publish_solar_strings(readings, scanned_at)
            return True
        entry_data = self._owned_entry_data() if mark_empty else None
        if entry_data is not None:
            entry_data["powerwall_local_solar_scan"] = time.monotonic()
        return False

    def _owned_entry_data(self) -> dict[str, Any] | None:
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id)
        if entry_data is None or (entry_data.get("powerwall_local") or {}).get("coordinator") is not self:
            return None
        return entry_data

    def _publish_no_solar_strings(self, scanned_at: str) -> None:
        entry_data = self._owned_entry_data()
        if entry_data is None:
            return
        entry_data["powerwall_local_solar_scan"] = time.monotonic()
        current = entry_data.get("solar_string_diagnostics")
        if (
            isinstance(current, dict)
            and current.get("available") is False
            and current.get("transport_source") == "ha_local_tedapi"
        ):
            return
        diagnostics = {
            "success": True,
            "available": False,
            "brand": "tesla",
            "source": None,
            "transport_source": "ha_local_tedapi",
            "strings": [],
            "groups": [],
            "last_scan": scanned_at,
        }
        entry_data["solar_string_diagnostics"] = diagnostics
        async_dispatcher_send(
            self.hass, f"{DOMAIN}_solar_strings_update_{self._entry_id}", diagnostics,
        )

    def _publish_solar_strings(self, readings: dict[str, Any], scanned_at: str) -> None:
        entry_data = self._owned_entry_data()
        if entry_data is None:
            return
        diagnostics = {
            **readings,
            "success": True,
            "available": True,
            "brand": "tesla",
            "transport_source": "ha_local_tedapi",
            "last_scan": scanned_at,
        }
        entry_data["powerwall_local_solar_scan"] = time.monotonic()
        entry_data["solar_string_diagnostics"] = diagnostics
        async_dispatcher_send(
            self.hass, f"{DOMAIN}_solar_strings_update_{self._entry_id}", diagnostics,
        )

    async def _sync_calibration_alert(self, snap: PowerwallSnapshot) -> None:
        """Make Tesla's explicit local calibration alert authoritative."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        if not isinstance(entry_data, dict):
            return

        if snap.alerts is None:
            # A successful telemetry poll can still omit its alert payload.
            # Only explicit alert readbacks may confirm calibration ended;
            # an unknown poll also breaks the consecutive-clear sequence.
            entry_data["_calibration_alert_clear_polls"] = 0
            return

        alert_active = powerwall_calibration_alert_active(snap.alerts)
        # Controlled calibration plans against the raw request, independent
        # of whether Tesla has taken over or the owner acknowledged it.
        entry_data["calibration_request_raised"] = (
            "calibrationrequested" in powerwall_calibration_alert_names(snap.alerts)
        )
        if not alert_active:
            # A valid poll without any calibration alert ends a reset
            # acknowledgement; the next CalibrationRequested pauses again.
            entry_data.pop(CALIBRATION_REQUEST_ACK_KEY, None)
        elif entry_data.get(CALIBRATION_REQUEST_ACK_KEY):
            if powerwall_calibration_request_only(snap.alerts):
                # The owner reset the guard while only CalibrationRequested
                # was raised.  Some gateways keep that request raised for days
                # while still following commands, so honour the reset until
                # the alert clears instead of re-pausing on the next poll.
                alert_active = False
            else:
                # BatteryCalibration is explicit active calibration and is
                # never acknowledged away.
                entry_data.pop(CALIBRATION_REQUEST_ACK_KEY, None)
        source_was_active = (
            CALIBRATION_SOURCE_LOCAL_ALERT in calibration_sources(entry_data)
        )

        if alert_active and powerwall_calibration_request_only(snap.alerts):
            latch = entry_data.get(CALIBRATION_TAKEOVER_LATCH_KEY)
            if source_was_active and isinstance(latch, dict):
                if self._calibration_takeover_finished(latch, snap):
                    self._end_calibration_takeover(entry_data)
                    return
            elif self._calibration_takeover_observed(entry_data, snap):
                entry_data[CALIBRATION_TAKEOVER_LATCH_KEY] = {
                    "since": time.time(),
                    "min_soc": snap.soc if isinstance(snap.soc, (int, float)) else None,
                }
                _LOGGER.warning(
                    "Tesla is discharging the Powerwall against PowerSync's active "
                    "charge/hold while CalibrationRequested is raised — treating it "
                    "as a calibration takeover"
                )
            else:
                # A request alone does not mean Tesla has taken over; some
                # gateways keep it raised for days while following commands.
                alert_active = False
            self._track_calibration_export_refusal(entry_data, snap)
        else:
            entry_data.pop(CALIBRATION_TAKEOVER_SINCE_KEY, None)
            if not alert_active:
                entry_data.pop(CALIBRATION_TAKEOVER_LATCH_KEY, None)
                if clear_calibration_export_refusal(entry_data):
                    _LOGGER.info(
                        "Powerwall calibration request cleared — forced battery "
                        "export is allowed again"
                    )
                    self._request_calibration_reoptimization(entry_data)

        if alert_active:
            entry_data["_calibration_alert_clear_polls"] = 0
            transition = set_calibration_source(
                entry_data,
                CALIBRATION_SOURCE_LOCAL_ALERT,
                True,
                now=datetime.now(timezone.utc),
            )
            if CALIBRATION_SOURCE_MODE_STICK in calibration_sources(entry_data):
                # The explicit gateway alert supersedes the older inference.
                # Folding it into the local source ensures the state can clear
                # when Tesla clears the alert, even though the probing recovery
                # timer is cancelled below.
                set_calibration_source(
                    entry_data,
                    CALIBRATION_SOURCE_MODE_STICK,
                    False,
                )

            # Once Tesla states calibration explicitly, do not keep probing the
            # locked operation mode every 30 minutes.  Fresh local alerts are a
            # safer and more precise completion signal than an actuator write.
            calibration_check_unsub = entry_data.get("_calibration_check_unsub")
            if calibration_check_unsub:
                calibration_check_unsub()
                entry_data["_calibration_check_unsub"] = None

            if transition.started:
                dispatch_calibration_state(self.hass, self._entry_id)
                _LOGGER.warning(
                    "Powerwall calibration detected from local Tesla calibration "
                    "alert — pausing automatic battery charge/export control"
                )
                self._schedule_calibration_transition_notification(started=True)
            return

        if not source_was_active:
            entry_data["_calibration_alert_clear_polls"] = 0
            return

        clear_polls = int(entry_data.get("_calibration_alert_clear_polls") or 0) + 1
        entry_data["_calibration_alert_clear_polls"] = clear_polls
        if clear_polls < POWERWALL_CALIBRATION_CLEAR_POLLS:
            return

        entry_data["_calibration_alert_clear_polls"] = 0
        transition = set_calibration_source(
            entry_data,
            CALIBRATION_SOURCE_LOCAL_ALERT,
            False,
        )
        if transition.completed:
            dispatch_calibration_state(self.hass, self._entry_id)
            _LOGGER.info(
                "Powerwall calibration alert cleared for %d consecutive "
                "polls — resuming normal battery control",
                POWERWALL_CALIBRATION_CLEAR_POLLS,
            )
            self._schedule_calibration_transition_notification(started=False)

    def _calibration_takeover_observed(
        self, entry_data: dict[str, Any], snap: PowerwallSnapshot
    ) -> bool:
        """Return True once Tesla has overridden our charge/hold for a while.

        Tesla either discharges against an active force charge or Hold SoC,
        or holds the battery idle ("resting") against a force charge that the
        gateway would otherwise follow.
        """
        force_charge = entry_data.get("force_charge_state")
        charging_forced = isinstance(force_charge, dict) and bool(force_charge.get("active"))
        commanded = charging_forced or (
            isinstance(entry_data.get("hold_soc_state"), dict)
            and bool(entry_data["hold_soc_state"].get("active"))
        )
        battery_w = snap.battery_w
        soc = snap.soc
        measured = (
            snap.grid_status == "SystemGridConnected"
            and isinstance(battery_w, (int, float))
            and not isinstance(battery_w, bool)
        )
        discharging_against = (
            commanded and measured and battery_w > CALIBRATION_TAKEOVER_MIN_DISCHARGE_W
        )
        ignored_charge = (
            charging_forced
            and measured
            and snap.grid_charging_enabled is True
            and isinstance(soc, (int, float))
            and not isinstance(soc, bool)
            and soc < CALIBRATION_IGNORED_CHARGE_MAX_SOC
            and battery_w > -CALIBRATION_IGNORED_CHARGE_MAX_W
            and not self._force_charge_target_limited(force_charge)
        )
        contradicted = discharging_against or ignored_charge
        if not contradicted:
            entry_data.pop(CALIBRATION_TAKEOVER_SINCE_KEY, None)
            return False
        now = time.monotonic()
        since = entry_data.setdefault(CALIBRATION_TAKEOVER_SINCE_KEY, now)
        return now - since >= CALIBRATION_TAKEOVER_CONFIRM_SECONDS

    def _track_calibration_export_refusal(
        self, entry_data: dict[str, Any], snap: PowerwallSnapshot
    ) -> None:
        """Latch export-only protection when Tesla refuses a force discharge.

        Runs only while CalibrationRequested is the sole calibration alert.
        The gateway may still follow charge commands, so this never pauses
        charging; it only stops PowerSync forcing or planning battery export.
        """
        latch = entry_data.get(CALIBRATION_EXPORT_REFUSED_LATCH_KEY)
        if isinstance(latch, dict):
            if self._calibration_takeover_finished(latch, snap):
                clear_calibration_export_refusal(entry_data)
                _LOGGER.info(
                    "Powerwall calibration cycle finished while CalibrationRequested "
                    "remains raised — forced battery export is allowed again"
                )
                self._request_calibration_reoptimization(entry_data)
            return
        refused = snap.grid_status == "SystemGridConnected" and self._force_discharge_refused(
            entry_data.get("force_discharge_state"), snap
        )
        if not refused:
            entry_data.pop(CALIBRATION_EXPORT_REFUSED_SINCE_KEY, None)
            return
        now = time.monotonic()
        since = entry_data.setdefault(CALIBRATION_EXPORT_REFUSED_SINCE_KEY, now)
        if now - since < CALIBRATION_TAKEOVER_CONFIRM_SECONDS:
            return
        entry_data.pop(CALIBRATION_EXPORT_REFUSED_SINCE_KEY, None)
        entry_data[CALIBRATION_EXPORT_REFUSED_LATCH_KEY] = {
            "since": time.time(),
            "min_soc": snap.soc if isinstance(snap.soc, (int, float)) else None,
        }
        entry_data[CALIBRATION_EXPORT_REFUSED_KEY] = True
        _LOGGER.warning(
            "Tesla is holding the Powerwall and importing from the grid against "
            "PowerSync's force discharge while CalibrationRequested is raised — "
            "stopping forced battery export until the calibration finishes"
        )
        self._request_calibration_reoptimization(entry_data)
        self._schedule_export_refusal_notification()

    def _schedule_export_refusal_notification(self) -> None:
        """Tell the owner once, without delaying the snapshot loop."""
        services = getattr(self.hass, "services", None)
        create_task = getattr(self.hass, "async_create_task", None)
        if services is None or not callable(create_task):
            return

        async def _notify() -> None:
            try:
                await services.async_call(
                    "persistent_notification",
                    "create",
                    {
                        "title": "Powerwall export paused for calibration",
                        "message": (
                            "Tesla has requested a Powerwall calibration and is "
                            "refusing forced export: during a PowerSync force "
                            "discharge the battery held its charge and the house "
                            "imported from the grid. PowerSync will not force or "
                            "plan battery export until the calibration request "
                            "clears or a full drain-and-refill cycle completes. "
                            "Charging and normal self-consumption continue. Use "
                            "Refresh Calibration to retry export sooner."
                        ),
                        "notification_id": (
                            f"power_sync_calibration_export_{self._entry_id}"
                        ),
                    },
                    blocking=False,
                )
            except Exception:  # noqa: BLE001 - notification is best effort
                _LOGGER.debug("Calibration export notification failed", exc_info=True)

        try:
            create_task(_notify())
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Calibration export notification scheduling failed", exc_info=True)

    @staticmethod
    def _force_discharge_refused(force_discharge: Any, snap: PowerwallSnapshot) -> bool:
        """Return True when the battery holds and the house imports during a force discharge.

        A working force discharge covers the house before exporting, so a
        charged battery that stays idle while the grid supplies the load is
        refusing the command.  Small explicit discharge targets, low SOC and
        a battery at its reserve can legitimately look the same, so they are
        never evidence.
        """
        if not (isinstance(force_discharge, dict) and force_discharge.get("active")):
            return False
        target = force_discharge.get("power_w")
        if (
            isinstance(target, (int, float))
            and not isinstance(target, bool)
            and 0 < target < CALIBRATION_IGNORED_CHARGE_MIN_TARGET_W
        ):
            return False
        battery_w, grid_w, soc = snap.battery_w, snap.grid_w, snap.soc
        if not all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in (battery_w, grid_w, soc)
        ):
            return False
        reserve = snap.backup_reserve_percent
        if not isinstance(reserve, (int, float)) or isinstance(reserve, bool):
            reserve = 0
        return (
            soc >= CALIBRATION_REFUSED_DISCHARGE_MIN_SOC
            and soc >= reserve + CALIBRATION_REFUSED_DISCHARGE_RESERVE_MARGIN
            and battery_w < CALIBRATION_REFUSED_DISCHARGE_MAX_W
            and grid_w > CALIBRATION_REFUSED_DISCHARGE_MIN_IMPORT_W
        )

    def _request_calibration_reoptimization(self, entry_data: dict[str, Any]) -> None:
        """Ask the optimiser to replan now that Tesla has taken the battery."""
        optimizer = entry_data.get("optimization_coordinator")
        schedule = getattr(optimizer, "_schedule_settings_reoptimization", None)
        if callable(schedule):
            try:
                schedule()
            except Exception:  # noqa: BLE001 - the regular cycle still replans
                _LOGGER.debug("Calibration re-optimisation request failed", exc_info=True)

    @staticmethod
    def _force_charge_target_limited(force_charge: dict[str, Any]) -> bool:
        """Return True when a deliberately small charge target can look idle."""
        for key in ("power_w", "grid_import_target_w"):
            value = force_charge.get(key)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and 0 < value < CALIBRATION_IGNORED_CHARGE_MIN_TARGET_W
            ):
                return True
        target = force_charge.get("grid_import_target_w")
        return isinstance(target, (int, float)) and not isinstance(target, bool) and target <= 0

    @staticmethod
    def _calibration_takeover_finished(latch: dict[str, Any], snap: PowerwallSnapshot) -> bool:
        """Bound a requested-only pause by a full cycle or Tesla's 72-hour limit."""
        soc = snap.soc
        if isinstance(soc, (int, float)) and not isinstance(soc, bool):
            low = latch.get("min_soc")
            if not isinstance(low, (int, float)) or soc < low:
                latch["min_soc"] = low = soc
            if low <= CALIBRATION_CYCLE_LOW_SOC and soc >= CALIBRATION_CYCLE_FULL_SOC:
                return True
        since = latch.get("since")
        return (
            isinstance(since, (int, float))
            and time.time() - since >= CALIBRATION_TAKEOVER_MAX_SECONDS
        )

    def _end_calibration_takeover(self, entry_data: dict[str, Any]) -> None:
        """Resume control after a requested-only takeover finished."""
        entry_data.pop(CALIBRATION_TAKEOVER_LATCH_KEY, None)
        entry_data.pop(CALIBRATION_TAKEOVER_SINCE_KEY, None)
        entry_data["_calibration_alert_clear_polls"] = 0
        transition = set_calibration_source(
            entry_data,
            CALIBRATION_SOURCE_LOCAL_ALERT,
            False,
        )
        if transition.completed:
            dispatch_calibration_state(self.hass, self._entry_id)
            _LOGGER.info(
                "Powerwall calibration takeover finished while CalibrationRequested "
                "remains raised — resuming normal battery control"
            )
            self._schedule_calibration_transition_notification(started=False)

    def _schedule_calibration_transition_notification(self, *, started: bool) -> None:
        """Deliver notifications without delaying the two-second snapshot loop."""
        coroutine = self._notify_calibration_transition(started=started)
        create_task = getattr(self.hass, "async_create_task", None)
        if callable(create_task):
            try:
                task = create_task(
                    coroutine,
                    f"powerwall_calibration_notification_{self._entry_id}",
                )
            except TypeError:
                task = create_task(coroutine)
        else:
            task = asyncio.create_task(coroutine)
        tasks = getattr(self, "_calibration_notification_tasks", None)
        if tasks is None:
            tasks = set()
            self._calibration_notification_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _notify_calibration_transition(self, *, started: bool) -> None:
        """Send one HA notification and one mobile push per transition."""
        notification_id = f"power_sync_powerwall_calibration_{self._entry_id}"
        if started:
            title = "Powerwall Calibration"
            message = (
                "Tesla is calibrating your Powerwall. During calibration the gateway "
                "discharges the battery on its own, then recharges it, and ignores "
                "charge and export commands. PowerSync has paused automatic battery "
                "charge and export control until Tesla's calibration alert clears.\n\n"
                "If Solar Surplus EV charging is on, PowerSync can charge your EV from "
                "the calibration discharge whenever exporting is not worth more than "
                "your Solar Surplus export limit. To move the calibration, use Delay "
                "Powerwall Calibration in the Tesla app."
            )
            push_message = (
                "Tesla is calibrating your Powerwall: it discharges the battery, then "
                "recharges it. PowerSync has paused battery control until it finishes."
            )
            try:
                await self.hass.services.async_call(
                    "persistent_notification",
                    "create",
                    {
                        "title": title,
                        "message": message,
                        "notification_id": notification_id,
                    },
                    blocking=False,
                )
            except Exception as err:
                _LOGGER.debug("Calibration persistent notification failed: %s", err)
        else:
            title = "Powerwall Calibration Complete"
            message = (
                "Tesla's battery calibration alert has cleared. PowerSync is "
                "resuming normal automatic battery control."
            )
            push_message = message
            try:
                await self.hass.services.async_call(
                    "persistent_notification",
                    "dismiss",
                    {"notification_id": notification_id},
                    blocking=False,
                )
            except Exception as err:
                _LOGGER.debug("Calibration notification dismissal failed: %s", err)

        try:
            from ..automations.actions import _send_expo_push

            await _send_expo_push(self.hass, title, push_message, notification_type=("battery_calibration_started" if started else "battery_calibration_completed"))
        except Exception as err:
            _LOGGER.debug("Calibration mobile push failed: %s", err)

    def _schedule_v1r_diagnostics_if_due(self) -> None:
        """Refresh slow Common API diagnostics without delaying live telemetry."""
        if not callable(getattr(self._client, "get_v1r_diagnostics", None)):
            return
        now = time.monotonic()
        last_attempt = getattr(
            self, "_v1r_diagnostics_last_attempt_monotonic", None
        )
        task = getattr(self, "_v1r_diagnostics_task", None)
        if task is not None and not task.done():
            return
        if (
            last_attempt is not None
            and now - last_attempt < POWERWALL_LOCAL_DIAGNOSTICS_INTERVAL
        ):
            return
        self._v1r_diagnostics_last_attempt_monotonic = now
        self._v1r_diagnostics_task = self.hass.async_create_task(
            self._async_refresh_v1r_diagnostics(),
            f"powerwall_v1r_diagnostics_{self._entry_id}",
        )

    async def _async_refresh_v1r_diagnostics(self) -> None:
        """Fetch and publish the credential-free Common API diagnostic set."""
        attempted_at = time.time()
        previous = getattr(self, "_v1r_diagnostics", {})
        try:
            diagnostics = await asyncio.wait_for(
                self._client.get_v1r_diagnostics(),
                timeout=POWERWALL_LOCAL_DIAGNOSTICS_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self._v1r_diagnostics = {
                "available": False,
                "last_attempt_ts": attempted_at,
                "last_success_ts": previous.get("last_success_ts"),
                "error": str(err),
                "errors": {"diagnostics": str(err)},
                "system_info": None,
                "networking": None,
                "internet": None,
            }
            _LOGGER.debug("Powerwall v1r diagnostics unavailable: %s", err)
        else:
            available = any(diagnostics.get(key) is not None for key in (
                "system_info",
                "networking",
                "internet",
            ))
            errors = diagnostics.get("errors") or {}
            error = "; ".join(
                f"{key}: {value}" for key, value in errors.items()
            )
            if not error and not available:
                error = "No supported Common API response"
            self._v1r_diagnostics = {
                **diagnostics,
                "available": available,
                "last_attempt_ts": attempted_at,
                "last_success_ts": attempted_at if available else previous.get(
                    "last_success_ts"
                ),
                "error": error or None,
            }
        self.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Cancel any in-flight background diagnostics during entry unload."""
        self._v1r_components_stopped = True
        keepalive_unsub = getattr(self, "_keepalive_unsub", None)
        self._keepalive_unsub = None
        if callable(keepalive_unsub):
            try:
                keepalive_unsub()
            except KeyError:
                # HA entry cleanup may already have removed this listener.
                # Repeated shutdown must still cancel our background tasks.
                pass
        notification_tasks = list(
            getattr(self, "_calibration_notification_tasks", set())
        )
        for notification_task in notification_tasks:
            notification_task.cancel()
        if notification_tasks:
            await asyncio.gather(*notification_tasks, return_exceptions=True)
        self._calibration_notification_tasks = set()
        tasks = [
            task for task in (
                getattr(self, "_v1r_diagnostics_task", None),
                getattr(self, "_v1r_components_task", None),
            ) if task is not None and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _discard_unverified_backup_reserve(self, snap: PowerwallSnapshot) -> None:
        """Retire inferred offsets and pending targets from older versions.

        Local and cloud samples have no shared setting revision. Even recent
        samples can straddle an external change, and matching our own raw write
        is circular evidence. Keep raw config for diagnostics, not reserve policy.
        """
        snap.backup_reserve_percent = None
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
        if isinstance(entry_data, dict):
            for key in (
                "powerwall_local_low_soe_reserve_pct",
                _BACKUP_RESERVE_WRITE_LOCAL_KEY,
                _BACKUP_RESERVE_WRITE_USER_KEY,
            ):
                entry_data.pop(key, None)

    async def _handle_key_rejected(self, err: Exception) -> None:
        """Mark the entry as unpaired and prompt the user to re-pair.

        Runs once per rejection event. Updates ``entry.data`` so the
        binary_sensor.powerwall_local_paired flips off, which in turn hides
        the Local Control dashboard card and surfaces the re-pair banner
        in the Battery Setup screen. Fires a push notification so the
        user knows why their local control just stopped working.
        """
        _LOGGER.warning(
            "Powerwall gateway rejected our RSA key — marking entry as needs-repair: %s",
            err,
        )
        # Walk the config entries to find the one we belong to. We cached
        # entry_id at construction so this lookup is O(1).
        for entry in self.hass.config_entries.async_entries():
            if entry.entry_id != self._entry_id:
                continue
            new_data = {**entry.data}
            new_data[CONF_POWERWALL_LOCAL_PAIRED] = False
            self.hass.config_entries.async_update_entry(entry, data=new_data)
            break
        try:
            from ..automations.actions import _send_expo_push

            await _send_expo_push(
                self.hass,
                "🔒 Powerwall Re-pair Required",
                "Your Powerwall gateway no longer recognises PowerSync's "
                "local control key. Open Battery Setup and tap Pair Gateway "
                "to restore direct LAN control.",
                notification_type="powerwall_repair_required",
            )
        except Exception as push_err:
            _LOGGER.debug("Re-pair push notification failed: %s", push_err)

    def snapshot_as_api(self) -> dict[str, Any]:
        """Shape the snapshot into an app-friendly dict."""
        snap = self.data
        if snap is None:
            return {
                "available": False,
                "reachable": self.reachable,
                "snapshot_available": False,
                "last_success_ts": self._last_success_ts,
                "needs_repair": self._needs_repair,
                "v1r_diagnostics": getattr(self, "_v1r_diagnostics", None),
            }
        ev_power_w, ev_complete = self._observed_ev_power_w()
        load_w = snap.load_w
        if load_w is not None and ev_complete:
            load_w = max(0.0, load_w - ev_power_w)
        elif not ev_complete:
            load_w = None

        local_reachable = self.reachable
        return {
            "available": local_reachable,
            "reachable": local_reachable,
            "snapshot_available": True,
            "last_success_ts": self._last_success_ts,
            "needs_repair": self._needs_repair,
            "soc_percent": snap.soc,
            "solar_w": snap.solar_w,
            "battery_w": snap.battery_w,
            "grid_w": snap.grid_w,
            "load_w": load_w,
            "raw_load_w": snap.load_w,
            "ev_power_w": ev_power_w,
            "home_load_basis": "excludes_ev",
            "home_load_normalization_quality": (
                "complete" if ev_complete else "incomplete"
            ),
            "grid_status": snap.grid_status,
            "operation_mode": snap.operation_mode,
            "backup_reserve_percent": snap.backup_reserve_percent,
            "grid_charging_enabled": snap.grid_charging_enabled,
            "grid_export_rule": snap.grid_export_rule,
            "system_island_state": snap.system_island_state,
            "pw_count": snap.pw_count,
            "total_pack_full_wh": snap.total_pack_full_wh,
            "total_pack_remaining_wh": snap.total_pack_remaining_wh,
            "battery_blocks": [
                dict(block) for block in (snap.battery_blocks or [])
            ],
            "alerts": [dict(alert) for alert in (snap.alerts or [])],
            "gateway_host": self._client.host,
            "gateway_din": self._client.din,
            "version": self._client.version.value,
            "v1r_diagnostics": getattr(self, "_v1r_diagnostics", None),
            "v1r_components": getattr(snap, "v1r_components", None),
            "solar_strings": getattr(snap, "solar_strings", None),
        }

    def _observed_ev_power_w(self) -> tuple[float, bool]:
        """Return the provider-neutral cached site EV total in watts."""
        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry_id, {})
            snapshot = entry_data.get("observed_ev_load_snapshot")
            if snapshot is not None:
                tesla_data = getattr(
                    entry_data.get("tesla_coordinator"), "data", None
                ) or {}
                physical_fallbacks = tesla_data.get(
                    "ev_power_fallback_by_physical_key"
                )
                if physical_fallbacks:
                    from ..ev_load import reconcile_ev_load_snapshot

                    snapshot = reconcile_ev_load_snapshot(
                        snapshot,
                        at=datetime.now(timezone.utc),
                        fallback_power_kw=tesla_data.get("ev_power", 0.0),
                        fallback_by_physical_key=physical_fallbacks,
                        fallback_observed_at=tesla_data.get("last_update"),
                    )
                quality = getattr(snapshot, "quality", None)
                quality_value = getattr(quality, "value", quality)
                return (
                    float(getattr(snapshot, "power_kw", 0.0) or 0.0) * 1000.0,
                    quality_value == "complete",
                )
            for coord_key in (
                "tesla_coordinator",
                "sigenergy_coordinator",
                "sungrow_coordinator",
                "foxess_coordinator",
            ):
                data = getattr(entry_data.get(coord_key), "data", None)
                if not data:
                    continue
                ev_power_kw = data.get("ev_power")
                if ev_power_kw is None:
                    ev_power_kw = data.get("ev_power_kw")
                if ev_power_kw is not None:
                    return float(ev_power_kw or 0.0) * 1000.0, True
        except (TypeError, ValueError, AttributeError):
            return 0.0, False
        return 0.0, True
