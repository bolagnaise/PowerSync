"""HTTP views exposing Powerwall local pairing + control to the mobile app.

Endpoints:
    POST /api/power_sync/powerwall/pair/start    - begin pairing attempt
    GET  /api/power_sync/powerwall/pair/status   - poll current pairing status
    POST /api/power_sync/powerwall/pair/cancel   - abort in-flight pairing
    POST /api/power_sync/powerwall/pair/unpair   - clear stored key + state
    POST /api/power_sync/powerwall/off_grid      - go off-grid / reconnect
    GET  /api/power_sync/powerwall/local_status  - live local snapshot

Every view requires the mobile app's long-lived HA bearer token
(``requires_auth = True``). The pair/start endpoint also accepts the
gateway IP + customer password + WiFi credentials from the app, mirrors
them into the config entry so they persist device-independently, and
kicks off ``PowerwallPairingManager``.
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from .. import tesla_electric
from ..powerwall_control_http import async_get_clientsession
from ..powerwall_control import coordinator_for

from ..const import (
    CONF_TESLA_API_PROVIDER,
    TESLA_PROVIDER_TESLEMETRY,
    CONF_POWERWALL_LOCAL_DIN,
    CONF_POWERWALL_LOCAL_ENERGY_SITE_ID,
    CONF_POWERWALL_LOCAL_IP,
    CONF_POWERWALL_LOCAL_PAIRED,
    CONF_POWERWALL_LOCAL_PAIRED_AT,
    CONF_POWERWALL_LOCAL_PRIVATE_KEY,
    CONF_POWERWALL_LOCAL_PUBLIC_KEY,
    CONF_POWERWALL_LOCAL_VERSION,
    CONF_POWERWALL_OFF_GRID_MIN_SOC,
    CONF_POWERWALL_OFFGRID_AS_CURTAILMENT,
    CONF_POWERWALL_OFFGRID_CURTAILMENT_MAX_SECONDS,
    CONF_POWERWALL_OFFGRID_CURTAILMENT_MIN_SOC,
    DEFAULT_POWERWALL_OFF_GRID_MIN_SOC,
    DEFAULT_POWERWALL_OFFGRID_AS_CURTAILMENT,
    DEFAULT_POWERWALL_OFFGRID_CURTAILMENT_MAX_SECONDS,
    DEFAULT_POWERWALL_OFFGRID_CURTAILMENT_MIN_SOC,
    DOMAIN,
    TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS,
    POWERWALL_PAIRING_WINDOW_SECONDS,
)
from .battery_dispatch import manual_power_limits_kw
from .calibration_delay import validate_delay_hours
from .client import PowerwallLocalClient, PowerwallVersion
from .coordinator import PowerwallLocalCoordinator
from .curtailment_fallback import get_fallback as _get_curtailment_fallback
from .exceptions import PowerwallLocalError, PowerwallPairingError, PowerwallUnreachableError
from ..powerwall_host import local_battery_dispatch_configured, normalize_powerwall_gateway_host
from .gateway_lookup import find_gateway_address
from .pairing import PowerwallPairingManager
from .route_lock import BatteryRouteLock
from .transport import get_insecure_ssl_context

if TYPE_CHECKING:
    pass

_LOGGER = logging.getLogger(__name__)

_RUNTIME_KEY = "powerwall_local"


def _normalized_gateway_host(entry: ConfigEntry) -> str:
    """Return a valid configured gateway host, or empty for legacy bad data."""
    try:
        return normalize_powerwall_gateway_host(
            entry.data.get(CONF_POWERWALL_LOCAL_IP)
        )
    except ValueError:
        return ""


def _has_gateway_ip(entry: ConfigEntry) -> bool:
    """True when a real gateway LAN address is configured for local TEDAPI."""
    return bool(_normalized_gateway_host(entry))


def _desired_gateway_host(entry: ConfigEntry) -> str:
    """Configured gateway host, or loopback for cloud-only signing."""
    return (
        _normalized_gateway_host(entry) or "127.0.0.1"
    )


def _client_matches_entry(entry: ConfigEntry, client: PowerwallLocalClient) -> bool:
    """True when a cached client matches the current gateway settings."""
    return (
        client.host == _desired_gateway_host(entry)
        and client.local_access_enabled == _has_gateway_ip(entry)
        and getattr(client, "_control_matches_entry", lambda: True)()
    )


def _control_site_id(entry: ConfigEntry):
    config = {**entry.data, **getattr(entry, "options", {})}
    return config.get("tesla_energy_site_id") or config.get(CONF_POWERWALL_LOCAL_ENERGY_SITE_ID)


def _bind_site_control(hass: HomeAssistant, entry: ConfigEntry, client: PowerwallLocalClient):
    """Bind the single production client factory to its physical site/pairing."""
    from ..powerwall_control import canonical_site_id, coordinator_for, foreign_site_owner
    from ..powerwall_control_http import controlled_session
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    paired = (entry.data.get(CONF_POWERWALL_LOCAL_DIN), entry.data.get(CONF_POWERWALL_LOCAL_PRIVATE_KEY),
              entry.data.get(CONF_POWERWALL_LOCAL_VERSION, "pw3"), _desired_gateway_host(entry))

    def pairing_matches():
        return paired == (entry.data.get(CONF_POWERWALL_LOCAL_DIN), entry.data.get(CONF_POWERWALL_LOCAL_PRIVATE_KEY),
                          entry.data.get(CONF_POWERWALL_LOCAL_VERSION, "pw3"), _desired_gateway_host(entry))

    def current():
        return (runtime is not None and hass.data.get(DOMAIN, {}).get(entry.entry_id) is runtime
                and bool(entry.data.get(CONF_POWERWALL_LOCAL_PAIRED)) and pairing_matches())

    identity = lambda: _control_site_id(entry)
    try:
        site = coordinator_for(hass, site_id=identity())
    except ValueError:
        site = None

    def current_identity():
        try:
            return site is not None and canonical_site_id(identity()) == site.site_id and current()
        except ValueError:
            return False

    client._control_matches_entry = current_identity
    client._control_session = lambda raw, **kwargs: controlled_session(
        hass, raw, is_current=current_identity, identity=identity, entry_id=entry.entry_id, **kwargs)
    client._transport._site_control = site
    client._transport._control_current = lambda: (current_identity()
        and foreign_site_owner(hass, entry.entry_id, site.site_id) is None)
    client._transport._control_identity = identity
    client._transport._control_entry_id = entry.entry_id
    return client


def _cloud_dispatch_status(runtime: dict[str, Any]) -> dict[str, Any]:
    """Battery dispatch route for the app; Remote Service Access off is a fix for the owner."""
    from .cloud_dispatch import relay_for

    relay = relay_for(runtime)
    return {
        "battery_dispatch_route": "cloud" if relay is not None and relay.active() else "local",
        # Stays true until the Powerwall accepts a command again.
        "remote_service_access_off": bool(relay is not None and relay.remote_access_refused),
    }


def _attach_cloud_dispatch_relay(hass: HomeAssistant, entry: ConfigEntry, client: PowerwallLocalClient,
                                 runtime: dict[str, Any] | None) -> None:
    """Let optimiser subscribers dispatch through Tesla's cloud when local is refused."""
    from .cloud_dispatch import RUNTIME_KEY, CloudDispatchRelay, remote_service_state_from_dcq

    def entitled() -> bool:
        token, base, site_id = _get_fleet_api_context(hass, entry)
        if not (token and base and site_id):
            return False
        from ..licensing.views import licensing_status
        # A valid subscription or trial, whatever the enforcement mode.
        return licensing_status(hass, entry.entry_id).get("would_allow") is True

    async def send(signed: bytes, *, before_send=None) -> tuple[int | None, str]:
        # Read the token each time: Tesla tokens refresh while HA runs.
        token, base, site_id = _get_fleet_api_context(hass, entry)
        if not (token and base and site_id):
            raise PowerwallUnreachableError("Tesla cloud credentials are unavailable")
        return await client.post_cloud_routable_message(
            signed, fleet_base=base, fleet_token=token, site_id=site_id, before_send=before_send)

    def remote_service_state():
        # The local poll already reads Remote Service Access (DCQ supportMode),
        # so a window the owner opened in the Tesla app is never closed by us.
        coordinator = (hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get(_RUNTIME_KEY) or {}).get("coordinator")
        snapshot = getattr(coordinator, "data", None)
        raw = getattr(snapshot, "raw", None)
        return remote_service_state_from_dcq(raw.get("dcq")) if isinstance(raw, dict) else None

    relay = CloudDispatchRelay(entitled=entitled, send=send, remote_service_state=remote_service_state)
    client._transport.cloud_relay = relay
    if isinstance(runtime, dict):
        runtime[RUNTIME_KEY] = relay


def _get_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """Return the first PowerSync config entry (we only support one)."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        return entry
    return None


def _runtime(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Get the per-entry runtime dict, creating it if needed."""
    bucket = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    return bucket.setdefault(
        _RUNTIME_KEY,
        {"client": None, "coordinator": None, "pairing_manager": None},
    )


@asynccontextmanager
async def _pairing_configuration_change(hass: HomeAssistant, entry: ConfigEntry):
    """Keep the original pairing reachable until its native cleanup finishes."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    site_id = _control_site_id(entry)
    lock = (runtime or {}).get("powerwall_battery_dispatch_route_lock")
    if lock is None:
        # A first pairing may discover the site. Native control cannot start
        # without a site; configured sites use the same lock as native setup.
        lock = coordinator_for(hass, entry, site_id).route_lock if site_id else BatteryRouteLock()
    async with lock:
        try:
            journal = await Store(hass, 1, f"{DOMAIN}.native_max_charge.{entry.entry_id}").async_load()
        except Exception as err:
            raise PowerwallPairingError("Powerwall recovery could not be checked; pairing settings were kept") from err
        current = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        native = (current or {}).get("powerwall_native_max_charge")
        if (current is not runtime or _control_site_id(entry) != site_id
                or journal is not None or (native is not None and native.pending)
                or any((current or {}).get(key) for key in
                       ("native_max_startup_pending", "native_max_recovery_unavailable"))):
            raise PowerwallPairingError(
                "Powerwall recovery is still pending; keep the current pairing and gateway address "
                "until Restore Normal completes")
        yield


def _local_access_status(
    entry: ConfigEntry,
    coordinator: PowerwallLocalCoordinator | None = None,
) -> dict[str, Any]:
    """Return app-facing local LAN availability without probing the gateway."""
    paired = bool(entry.data.get(CONF_POWERWALL_LOCAL_PAIRED))
    gateway_ip = _normalized_gateway_host(entry)
    configured = bool(gateway_ip)

    mode = "unpaired"
    local_available = False
    local_reachable = False
    needs_repair = False

    if paired and not configured:
        mode = "cloud_only"
    elif paired and coordinator is None:
        mode = "local_pending"
    elif paired:
        needs_repair = bool(getattr(coordinator, "needs_repair", False))
        has_snapshot = getattr(coordinator, "data", None) is not None
        local_reachable = bool(getattr(coordinator, "reachable", False))
        local_available = has_snapshot and local_reachable and not needs_repair
        if needs_repair:
            mode = "needs_repair"
        elif local_available:
            mode = "local_available"
        else:
            mode = "local_unavailable"

    limits = {"charge_input_max_kw": 0.0, "grid_export_max_kw": 0.0}
    # False means the 0 kW limits above are unknown (no fresh gateway reading),
    # not that the site has no room. Apps use this to explain the refusal.
    limits_current = False
    last_success = getattr(coordinator, "last_success_monotonic", None)
    if local_available and last_success is not None and 0 <= time.monotonic() - last_success <= TESLA_LOCAL_CONTROL_MAX_AGE_SECONDS:
        try:
            limits = manual_power_limits_kw(coordinator.data, {**entry.data, **entry.options},
                getattr(getattr(coordinator, "client", None), "dispatch_discharge_limit_w", None),
                getattr(getattr(coordinator, "client", None), "dispatch_charge_limit_w", None))
            limits_current = True
        except (TypeError, ValueError):
            pass

    return {
        **(limits if local_battery_dispatch_configured(entry.data) else {}),
        "local_limits_current": limits_current,
        "cloud_paired": paired,
        "gateway_ip": gateway_ip or None,
        "local_access_configured": configured,
        "local_available": local_available,
        "power_control_supported": local_battery_dispatch_configured(entry.data),
        "battery_action_contract_version": 3 if local_battery_dispatch_configured(entry.data) else None,
        "dispatch_max_discharge_w": getattr(getattr(coordinator, "client", None), "dispatch_discharge_limit_w", None),
        "dispatch_max_charge_w": getattr(getattr(coordinator, "client", None), "dispatch_charge_limit_w", None),
        "local_reachable": local_reachable,
        "needs_repair": needs_repair,
        "mode": mode,
    }


async def _warm_powerwall_local_coordinator(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Best-effort local coordinator warm-up after cloud pairing succeeds."""
    try:
        await ensure_coordinator(hass, entry)
    except Exception as err:
        _LOGGER.debug("Powerwall local coordinator warm-up failed: %s", err)


def _schedule_local_coordinator_warmup(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> None:
    """Start local LAN polling without blocking the pairing success path.

    Uses a background task (not async_create_task) so HA's bootstrap never
    waits on the first refresh: if the gateway is unreachable, a slow first
    poll must not be able to stall startup and crash-loop the config entry.
    """
    hass.async_create_background_task(
        _warm_powerwall_local_coordinator(hass, entry),
        "powersync_powerwall_local_warmup",
    )


def _get_fleet_api_context(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[str | None, str | None, int | None]:
    """Look up the Tesla API token, API base URL, and energy site id.

    Returns (token, base_url, site_id) — any element may be None.
    """
    # Lazy import to avoid circular dependencies at module load.
    from .. import get_tesla_api_token
    from ..const import CONF_TESLA_ENERGY_SITE_ID, CONF_FLEET_API_BASE_URL, get_tesla_api_base_url

    token, provider = get_tesla_api_token(hass, entry)
    base = get_tesla_api_base_url(provider, entry.data.get(CONF_FLEET_API_BASE_URL))
    site_id = entry.data.get(CONF_TESLA_ENERGY_SITE_ID)
    try:
        site_id = int(site_id) if site_id is not None else None
    except (TypeError, ValueError):
        site_id = None
    return token, base, site_id


async def _build_client(
    hass: HomeAssistant, entry: ConfigEntry
) -> PowerwallLocalClient | None:
    """Construct a PowerwallLocalClient from entry.data after a successful pair.

    A local IP is required for direct LAN features (snapshot polling,
    config.json writes for curtailment / operation-mode / grid-charging),
    but NOT for off-grid / reconnect — those go through Fleet API
    ``device_command`` with a signed routable_message and only need the
    gateway's DIN + the paired RSA key. To keep off-grid working for
    users who paired without setting a gateway IP, fall back to a
    loopback host for transport construction. LAN calls are gated elsewhere
    while the cloud signing path stays usable.
    """
    raw_host_value = entry.data.get(CONF_POWERWALL_LOCAL_IP)
    try:
        host = normalize_powerwall_gateway_host(raw_host_value)
    except ValueError:
        host = ""
        new_data = dict(entry.data)
        new_data.pop(CONF_POWERWALL_LOCAL_IP, None)
        hass.config_entries.async_update_entry(entry, data=new_data)
        _LOGGER.warning(
            "Removed invalid saved Powerwall gateway address; local access is disabled"
        )
    else:
        raw_host = raw_host_value.strip() if isinstance(raw_host_value, str) else ""
        if raw_host and host != raw_host:
            new_data = dict(entry.data)
            new_data[CONF_POWERWALL_LOCAL_IP] = host
            hass.config_entries.async_update_entry(entry, data=new_data)
            _LOGGER.info(
                "Normalized saved Powerwall gateway address to %r",
                host,
            )
    version_str = entry.data.get(CONF_POWERWALL_LOCAL_VERSION, "pw3")
    private_key_pem = entry.data.get(CONF_POWERWALL_LOCAL_PRIVATE_KEY)
    din = entry.data.get(CONF_POWERWALL_LOCAL_DIN)

    # RSA key + DIN are now required — without them every snapshot,
    # config write, and signed command would fail.
    if not din or not private_key_pem:
        return None

    if not host:
        # Off-grid via cloud device_command works without a LAN IP, so
        # construct the client with a loopback placeholder rather than
        # bailing. The user can still set a real IP later via Gateway
        # Connection to enable local-only features.
        _LOGGER.info(
            "Powerwall paired without local IP — building cloud-only client. "
            "Local features (snapshot, curtailment, fast writes) will be "
            "unavailable until a gateway IP is set."
        )
        host = "127.0.0.1"
    local_access_enabled = _has_gateway_ip(entry)

    try:
        version = PowerwallVersion(version_str)
    except ValueError:
        version = PowerwallVersion.PW3

    if isinstance(private_key_pem, str):
        key_bytes = private_key_pem.encode()
    else:
        key_bytes = private_key_pem

    # Fleet API context for the device_command cloud path (off-grid/reconnect).
    fleet_token, fleet_base, fleet_site_id = _get_fleet_api_context(hass, entry)

    # Hermes signaling used to be started here as a best-effort helper for
    # cloud device_command delivery. Normal Fleet telemetry and the current
    # signed device_command path do not require it, and starting it with
    # standard Fleet tokens produces noisy missing-scope warnings for otherwise
    # healthy installs. Leave the signaling module available for diagnostics,
    # but do not attach a background WebSocket to every paired entry.

    client = PowerwallLocalClient(
        host,
        version=version,
        private_key_pem=key_bytes,
        din=din,
        fleet_api_base=fleet_base,
        fleet_api_token=fleet_token,
        energy_site_id=fleet_site_id,
        local_access_enabled=local_access_enabled,
    )
    client = _bind_site_control(hass, entry, client)
    _attach_cloud_dispatch_relay(hass, entry, client, hass.data.get(DOMAIN, {}).get(entry.entry_id))
    return client


async def ensure_client(
    hass: HomeAssistant, entry: ConfigEntry
) -> PowerwallLocalClient | None:
    """Build or return the paired Powerwall client.

    This exists even for cloud-only signed commands when the user has not
    configured a LAN gateway IP. Local polling and local writes are gated
    separately by ``ensure_coordinator`` and dispatch.py.
    """
    if not entry.data.get(CONF_POWERWALL_LOCAL_PAIRED):
        return None

    runtime = _runtime(hass, entry)
    existing = runtime.get("client")
    if isinstance(existing, PowerwallLocalClient) and _client_matches_entry(
        entry, existing
    ):
        return existing

    # PowerwallLocalClient constructs the signed TEDAPI transport immediately.
    # Warm the shared SSL context off the event loop first so cloud-only paired
    # entries (no LAN IP yet) do not trip Home Assistant's blocking-call check.
    await get_insecure_ssl_context(hass)

    client = await _build_client(hass, entry)
    if client is None:
        return None
    runtime["client"] = client
    return client


async def ensure_coordinator(
    hass: HomeAssistant, entry: ConfigEntry
) -> PowerwallLocalCoordinator | None:
    """Build or return the local monitoring coordinator if the entry is paired.

    Safe to call from ``async_setup_entry`` — returns None if pairing hasn't
    completed yet.
    """
    if not entry.data.get(CONF_POWERWALL_LOCAL_PAIRED):
        return None

    runtime = _runtime(hass, entry)
    if not _has_gateway_ip(entry):
        existing = runtime.get("coordinator")
        if existing is not None:
            try:
                existing.update_interval = None
            except Exception:
                pass
            shutdown = getattr(existing, "async_shutdown", None)
            if callable(shutdown):
                await shutdown()
            runtime["coordinator"] = None
        await ensure_client(hass, entry)
        return None

    existing = runtime.get("coordinator")
    if existing is not None:
        client = getattr(existing, "client", None)
        if isinstance(client, PowerwallLocalClient) and _client_matches_entry(
            entry, client
        ):
            return existing
        try:
            existing.update_interval = None
        except Exception:
            pass
        shutdown = getattr(existing, "async_shutdown", None)
        if callable(shutdown):
            await shutdown()
        runtime["coordinator"] = None

    client = await ensure_client(hass, entry)
    if client is None:
        return None

    coordinator = PowerwallLocalCoordinator(hass, client, entry=entry)
    runtime["coordinator"] = coordinator
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:
        _LOGGER.warning("Initial Powerwall local refresh failed: %s", err)
    # Common API identity/network paths are independent of the DCQ snapshot.
    # Attempt them even when the initial live-status query fails.
    coordinator._schedule_v1r_diagnostics_if_due()

    return coordinator


class PowerwallPairStartView(HomeAssistantView):
    """POST: kick off a pairing attempt."""

    url = "/api/power_sync/powerwall/pair/start"
    name = "api:power_sync:powerwall:pair:start"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"}, status=503
            )

        try:
            async with _pairing_configuration_change(self._hass, entry):
                return await self._post(request, entry)
        except PowerwallPairingError as err:
            return web.json_response({"success": False, "error": str(err)}, status=409)

    async def _post(self, request: web.Request, entry: ConfigEntry) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            payload = {}

        # Pairing is entirely cloud-based (Fleet API key registration + physical
        # toggle verification). No gateway IP is needed for the handshake itself.
        # If the app provides one, store it for local LAN access; otherwise
        # preserve any IP already in the config entry.
        try:
            gateway_ip = normalize_powerwall_gateway_host(
                payload.get("gateway_ip") or payload.get("ip")
            )
        except ValueError:
            return web.json_response(
                {"success": False, "error": "Invalid Powerwall gateway address"},
                status=400,
            )
        version_str = (payload.get("version") or "pw3").lower()

        try:
            version = PowerwallVersion(version_str)
        except ValueError:
            version = PowerwallVersion.PW3

        # Mirror app-supplied creds into the entry so HA holds authoritative
        # config. Only overwrite gateway IP if one was explicitly provided —
        # don't clear an IP the user set via Gateway Connection. Older app
        # versions send `customer_password`, `wifi_ssid`, `wifi_password`;
        # those are silently ignored — the integration uses RSA signing
        # exclusively.
        new_data = {
            **entry.data,
            CONF_POWERWALL_LOCAL_VERSION: version.value,
        }
        if gateway_ip:
            new_data[CONF_POWERWALL_LOCAL_IP] = gateway_ip
        self._hass.config_entries.async_update_entry(entry, data=new_data)

        token, base, site_id = _get_fleet_api_context(self._hass, entry)
        if not token or not base:
            return web.json_response(
                {
                    "success": False,
                    "error": "Tesla API not configured — finish PowerSync setup first",
                },
                status=503,
            )

        runtime = _runtime(self._hass, entry)
        old_mgr: PowerwallPairingManager | None = runtime.get("pairing_manager")
        if old_mgr is not None and old_mgr.is_running:
            await old_mgr.cancel()

        from ..powerwall_control_http import controlled_session
        session = controlled_session(self._hass, async_get_clientsession(self._hass), entry_id=entry.entry_id)
        provider = entry.data.get(CONF_TESLA_API_PROVIDER, TESLA_PROVIDER_TESLEMETRY)

        async def _on_success(result):
            found_ip = None
            if provider == TESLA_PROVIDER_TESLEMETRY and not _has_gateway_ip(entry):
                found_ip = await find_gateway_address(
                    async_get_clientsession(self._hass), api_base=base, token=token,
                    site_id=result.energy_site_id)
            # Native control may have acquired a restore owner while the
            # asynchronous pairing handshake waited for its physical toggle.
            async with _pairing_configuration_change(self._hass, entry):
                if (_runtime(self._hass, entry) is not runtime
                        or runtime.get("pairing_manager") is not mgr):
                    raise PowerwallPairingError("Powerwall pairing attempt was superseded")
                updated = {
                    **entry.data,
                    CONF_POWERWALL_LOCAL_PAIRED: True,
                    CONF_POWERWALL_LOCAL_PAIRED_AT: time.time(),
                    CONF_POWERWALL_LOCAL_PRIVATE_KEY: result.private_key_pem.decode(),
                    CONF_POWERWALL_LOCAL_PUBLIC_KEY: result.public_key_der.hex(),
                    CONF_POWERWALL_LOCAL_DIN: result.din,
                    CONF_POWERWALL_LOCAL_ENERGY_SITE_ID: result.energy_site_id,
                }
                # The owner may have entered an address while the lookup ran.
                if found_ip and not _has_gateway_ip(entry):
                    updated[CONF_POWERWALL_LOCAL_IP] = found_ip
                    _LOGGER.info("Found the Powerwall gateway on the home network at %s", found_ip)
                self._hass.config_entries.async_update_entry(entry, data=updated)
                _schedule_local_coordinator_warmup(self._hass, entry)

        mgr = PowerwallPairingManager(
            session,
            base,
            token,
            provider=provider,
            energy_site_id=site_id,
            window_seconds=POWERWALL_PAIRING_WINDOW_SECONDS,
            on_success=_on_success,
        )
        runtime["pairing_manager"] = mgr

        try:
            status = await mgr.start()
        except PowerwallPairingError as err:
            _LOGGER.exception("Pairing start failed")
            return web.json_response(
                {"success": False, "error": "Pairing failed"}, status=409
            )

        return web.json_response({"success": True, "status": status.to_dict()})

class PowerwallPairStatusView(HomeAssistantView):
    """GET: poll the current pairing status."""

    url = "/api/power_sync/powerwall/pair/status"
    name = "api:power_sync:powerwall:pair:status"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"}, status=503
            )
        runtime = _runtime(self._hass, entry)
        mgr: PowerwallPairingManager | None = runtime.get("pairing_manager")
        coordinator = runtime.get("coordinator")
        paired = bool(entry.data.get(CONF_POWERWALL_LOCAL_PAIRED))
        local_status = _local_access_status(entry, coordinator)
        if mgr is None:
            status = {
                "state": "verified" if paired else "idle",
                "message": "",
                "remaining_seconds": None,
                **local_status,
            }
            return web.json_response(
                {
                    "success": True,
                    "paired": paired,
                    **local_status,
                    "status": status,
                }
            )
        status = mgr.status().to_dict()
        status.update(local_status)
        return web.json_response(
            {
                "success": True,
                "paired": paired,
                **local_status,
                "status": status,
            }
        )


class PowerwallPairCancelView(HomeAssistantView):
    """POST: cancel an in-flight pairing attempt."""

    url = "/api/power_sync/powerwall/pair/cancel"
    name = "api:power_sync:powerwall:pair:cancel"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"}, status=503
            )
        mgr: PowerwallPairingManager | None = _runtime(self._hass, entry).get(
            "pairing_manager"
        )
        if mgr is None:
            return web.json_response({"success": True, "status": None})
        status = await mgr.cancel()
        return web.json_response({"success": True, "status": status.to_dict()})


class PowerwallPairUnpairView(HomeAssistantView):
    """POST: clear stored key material + local state."""

    url = "/api/power_sync/powerwall/pair/unpair"
    name = "api:power_sync:powerwall:pair:unpair"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"}, status=503
            )
        try:
            async with _pairing_configuration_change(self._hass, entry):
                return await self._post(request, entry)
        except PowerwallPairingError as err:
            return web.json_response({"success": False, "error": str(err)}, status=409)

    async def _post(self, request: web.Request, entry: ConfigEntry) -> web.Response:
        runtime = _runtime(self._hass, entry)
        mgr: PowerwallPairingManager | None = runtime.get("pairing_manager")
        if mgr is not None and mgr.is_running:
            await mgr.cancel()

        new_data = {**entry.data}
        for key in (
            CONF_POWERWALL_LOCAL_PAIRED,
            CONF_POWERWALL_LOCAL_PRIVATE_KEY,
            CONF_POWERWALL_LOCAL_PUBLIC_KEY,
            CONF_POWERWALL_LOCAL_DIN,
            CONF_POWERWALL_LOCAL_ENERGY_SITE_ID,
            CONF_POWERWALL_LOCAL_PAIRED_AT,
        ):
            new_data.pop(key, None)
        self._hass.config_entries.async_update_entry(entry, data=new_data)

        runtime["client"] = None
        coordinator = runtime.get("coordinator")
        if coordinator is not None:
            coordinator.update_interval = None
            shutdown = getattr(coordinator, "async_shutdown", None)
            if callable(shutdown):
                await shutdown()
        runtime["coordinator"] = None
        runtime["pairing_manager"] = None
        return web.json_response({"success": True})


class PowerwallSetGatewayIpView(HomeAssistantView):
    """POST: update the gateway LAN IP without re-pairing.

    Use case: a user pairs without supplying the gateway IP (cloud-only
    pairing), then later wants to enable LAN-dependent features (snapshot
    polling, automated curtailment, fast operation-mode toggles). This
    endpoint writes the new IP into entry.data and tears down the cached
    client + coordinator so the next ``ensure_coordinator`` call rebuilds
    against the new host.

    Body: ``{"gateway_ip": "192.168.1.50"}``. Empty gateway IP clears
    local LAN access and reverts the install to cloud-only mode. Older
    app builds may also send ``customer_password`` — that field is silently
    ignored; the integration uses RSA signing exclusively.
    """

    url = "/api/power_sync/powerwall/set_gateway_ip"
    name = "api:power_sync:powerwall:set_gateway_ip"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"}, status=503
            )

        try:
            async with _pairing_configuration_change(self._hass, entry):
                return await self._post(request, entry)
        except PowerwallPairingError as err:
            return web.json_response({"success": False, "error": str(err)}, status=409)

    async def _post(self, request: web.Request, entry: ConfigEntry) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            payload = {}

        gateway_ip_raw = payload.get("gateway_ip") or payload.get("ip") or ""
        if not isinstance(gateway_ip_raw, str):
            return web.json_response(
                {"success": False, "error": "gateway_ip must be a string"}, status=400
            )
        try:
            gateway_ip = normalize_powerwall_gateway_host(gateway_ip_raw)
        except ValueError:
            return web.json_response(
                {"success": False, "error": "Invalid Powerwall gateway address"},
                status=400,
            )

        new_data = {**entry.data}
        if gateway_ip:
            new_data[CONF_POWERWALL_LOCAL_IP] = gateway_ip
        else:
            # Clearing the IP reverts to cloud-only operation. Pop the key
            # entirely so the diagnostic binary_sensor flips correctly
            # rather than treating "" as a valid IP.
            new_data.pop(CONF_POWERWALL_LOCAL_IP, None)
        self._hass.config_entries.async_update_entry(entry, data=new_data)

        # Drop the cached client + coordinator so the next ensure_coordinator
        # call rebuilds against the new host. Don't await the rebuild here —
        # the next data fetch (snapshot poll, off-grid call, etc.) triggers
        # it lazily and the response stays snappy.
        runtime = _runtime(self._hass, entry)
        runtime["client"] = None
        existing_coord = runtime.get("coordinator")
        if existing_coord is not None:
            try:
                existing_coord.update_interval = None
            except Exception:
                pass
            shutdown = getattr(existing_coord, "async_shutdown", None)
            if callable(shutdown):
                await shutdown()
        runtime["coordinator"] = None

        _LOGGER.info(
            "Gateway IP updated to %r — local client will rebuild on next access",
            gateway_ip or "(cleared)",
        )
        if gateway_ip and entry.data.get(CONF_POWERWALL_LOCAL_PAIRED):
            _schedule_local_coordinator_warmup(self._hass, entry)
        return web.json_response({
            "success": True,
            "gateway_ip": gateway_ip or None,
        })


class PowerwallOffGridView(HomeAssistantView):
    """POST: go off-grid or reconnect to grid."""

    url = "/api/power_sync/powerwall/off_grid"
    name = "api:power_sync:powerwall:off_grid"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"}, status=503
            )
        if not entry.data.get(CONF_POWERWALL_LOCAL_PAIRED):
            return web.json_response(
                {"success": False, "error": "Powerwall not paired for local control"},
                status=409,
            )

        try:
            payload = await request.json()
        except Exception:
            payload = {}
        action = str(payload.get("action", "")).lower()
        if action not in ("go_off_grid", "off_grid", "reconnect", "on_grid"):
            return web.json_response(
                {
                    "success": False,
                    "error": "action must be 'go_off_grid' or 'reconnect'",
                },
                status=400,
            )
        if action in ("go_off_grid", "off_grid") and tesla_electric.is_active(
            entry.data, entry.options
        ):
            return web.json_response(
                {
                    "success": False,
                    "error": tesla_electric.MONITORING_ONLY_MESSAGE,
                    "reason": "monitoring_only_plan",
                },
                status=409,
            )

        coordinator = await ensure_coordinator(self._hass, entry)
        client = coordinator.client if coordinator is not None else await ensure_client(
            self._hass, entry
        )
        if client is None:
            return web.json_response(
                {"success": False, "error": "Powerwall local client unavailable"},
                status=503,
            )

        if action in ("go_off_grid", "off_grid"):
            min_soc = int(
                entry.data.get(
                    CONF_POWERWALL_OFF_GRID_MIN_SOC,
                    DEFAULT_POWERWALL_OFF_GRID_MIN_SOC,
                )
            )
            snap = coordinator.data if coordinator is not None else None
            if snap is not None and snap.soc is not None and snap.soc < min_soc:
                return web.json_response(
                    {
                        "success": False,
                        "error": f"SOC {snap.soc:.0f}% is below safety floor {min_soc}%",
                        "reason": "low_soc",
                    },
                    status=409,
                )
            try:
                ok = await client.go_off_grid()
            except PowerwallLocalError as err:
                _LOGGER.exception("Go off-grid failed")
                return web.json_response(
                    {"success": False, "error": "Off-grid command failed"}, status=502
                )
        else:
            try:
                ok = await client.reconnect_grid()
            except PowerwallLocalError as err:
                _LOGGER.exception("Reconnect grid failed")
                return web.json_response(
                    {"success": False, "error": "Reconnect command failed"}, status=502
                )

        # Refresh local snapshot only when local polling is available.
        if coordinator is not None:
            await coordinator.async_request_refresh()
        return web.json_response(
            {
                "success": ok,
                "action": action,
                "snapshot": coordinator.snapshot_as_api()
                if coordinator is not None
                else {"available": False},
            }
        )


class PowerwallDebugProbeView(HomeAssistantView):
    """POST: raw gateway probe for debugging — returns full HTTP response."""

    url = "/api/power_sync/powerwall/debug_probe"
    name = "api:power_sync:powerwall:debug_probe"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        import aiohttp
        import ssl

        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response({"error": "not configured"}, status=503)

        setup_runtime = self._hass.data.get(DOMAIN, {}).get(entry.entry_id)

        try:
            host = normalize_powerwall_gateway_host(
                entry.data.get(CONF_POWERWALL_LOCAL_IP)
            )
        except ValueError:
            return web.json_response(
                {"error": "invalid gateway IP configuration"}, status=400
            )
        if not host:
            return web.json_response({"error": "no gateway IP"}, status=400)

        try:
            payload = await request.json()
        except Exception:
            payload = {}
        method = str(payload.get("method", "GET")).upper()
        path = str(payload.get("path", "/api/system_status/grid_status"))
        body = payload.get("body")
        username = str(payload.get("username", "customer"))
        # Debug probe is a hand-driven utility — caller supplies the login
        # password explicitly. The integration itself never stores one.
        login_password = str(payload.get("login_password", ""))

        # Create insecure SSL context for self-signed gateway cert
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        timeout = aiohttp.ClientTimeout(total=10.0)
        connector = aiohttp.TCPConnector(ssl=ctx, limit=2)

        results = []
        async with aiohttp.ClientSession(
            connector=connector, timeout=timeout
        ) as sess:
            # Login
            login_url = f"https://{host}/api/login/Basic"
            login_body = {
                "username": username,
                "password": login_password,
                "email": f"{username}@{username}.domain",
                "clientInfo": {"timezone": "UTC"},
            }
            async with sess.post(login_url, json=login_body) as lr:
                login_text = await lr.text()
                results.append({"step": "login", "status": lr.status, "body": login_text[:500]})
                if lr.status != 200:
                    return web.json_response({"results": results})
                import json as _json
                token = _json.loads(login_text).get("token")

            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            url = f"https://{host}{path}"
            if method == "GET":
                async with sess.get(url, headers=headers) as r:
                    text = await r.text()
                    results.append({"step": "request", "method": method, "path": path, "status": r.status, "body": text[:1000]})
            else:
                from ..powerwall_control import coordinator_for, foreign_site_owner
                site = coordinator_for(self._hass, entry=entry)
                async with site.write_context("local_debug_probe", identity=lambda: _control_site_id(entry),
                        entry_id=entry.entry_id,
                        is_current=lambda: (self._hass.data.get(DOMAIN, {}).get(entry.entry_id) is setup_runtime
                            and foreign_site_owner(self._hass, entry.entry_id, site.site_id) is None)):
                    async with sess.post(url, json=body, headers=headers) as r:
                        text = await r.text()
                        results.append({"step": "request", "method": method, "path": path, "status": r.status, "body": text[:1000]})

        return web.json_response({"results": results})


class PowerwallCloudProbeView(HomeAssistantView):
    """POST: probe Tesla cloud API endpoints for off-grid debugging."""

    url = "/api/power_sync/powerwall/cloud_probe"
    name = "api:power_sync:powerwall:cloud_probe"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        import aiohttp

        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response({"error": "not configured"}, status=503)

        setup_runtime = self._hass.data.get(DOMAIN, {}).get(entry.entry_id)

        token, base, site_id = _get_fleet_api_context(self._hass, entry)
        if not token or not base or not site_id:
            return web.json_response(
                {"error": "no Tesla API context", "token": bool(token), "base": base, "site_id": site_id},
                status=503,
            )

        try:
            payload = await request.json()
        except Exception:
            payload = {}
        # path relative to /api/1/energy_sites/{site_id}/
        path_suffix = str(payload.get("path", "island_mode"))
        method = str(payload.get("method", "POST")).upper()
        body = payload.get("body")
        # Allow overriding the base URL to hit owner-api directly
        override_base = payload.get("base_url")
        effective_base = override_base or base

        url = f"{effective_base}/api/1/energy_sites/{site_id}/{path_suffix}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        from ..powerwall_control_http import controlled_session
        session = controlled_session(self._hass, async_get_clientsession(self._hass),
                                     identity=lambda: _control_site_id(entry),
                                     entry_id=entry.entry_id,
                                     is_current=lambda: self._hass.data.get(DOMAIN, {}).get(entry.entry_id) is setup_runtime)
        try:
            if method == "GET":
                async with session.get(url, headers=headers) as resp:
                    text = await resp.text()
                    return web.json_response({
                        "url": url, "method": method, "status": resp.status,
                        "body": text[:2000],
                    })
            else:
                async with session.post(url, json=body, headers=headers) as resp:
                    text = await resp.text()
                    return web.json_response({
                        "url": url, "method": method, "status": resp.status,
                        "request_body": body, "body": text[:2000],
                    })
        except aiohttp.ClientError as err:
            _LOGGER.exception("Proxy request failed")
            return web.json_response({"error": "Proxy request failed"}, status=502)


class PowerwallLocalStatusView(HomeAssistantView):
    """GET: live snapshot from the local coordinator."""

    url = "/api/power_sync/powerwall/local_status"
    name = "api:power_sync:powerwall:local_status"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"}, status=503
            )
        paired = bool(entry.data.get(CONF_POWERWALL_LOCAL_PAIRED))
        if not paired:
            return web.json_response(
                {
                    "success": True,
                    "paired": False,
                    "available": False,
                    "reachable": False,
                    **_local_access_status(entry),
                }
            )
        coordinator = await ensure_coordinator(self._hass, entry)
        local_status = {**_local_access_status(entry, coordinator),
                        **_cloud_dispatch_status(_runtime(self._hass, entry))}
        if coordinator is None:
            return web.json_response(
                {
                    "success": True,
                    "paired": True,
                    "available": False,
                    "reachable": False,
                    **local_status,
                }
            )
        return web.json_response(
            {
                "success": True,
                "paired": True,
                **local_status,
                **coordinator.snapshot_as_api(),
            }
        )


class PowerwallGatewayInfoView(HomeAssistantView):
    """GET gateway metadata derived from Tesla Fleet API ``site_info``.

    Tesla's ``/api/1/energy_sites/{id}/site_info`` response contains a DIN
    in ``id`` formatted ``{part_number}--{serial_number}``. PowerSync uses
    RSA signing exclusively for gateway control, so the customer password
    is no longer relevant — the response is informational (gateway serial
    + DIN) for the mobile app's pairing UI.

    Response shape::

        {
            "success": true,
            "gateway_serial": "TG12345678904G",
            "part_number": "STSTSM",
            "site_name": "Home",
            "din": "STSTSM--TG12345678904G"
        }

    All fields may be null if site_info is unavailable or the DIN doesn't
    parse — the wizard should treat that as informational, not an error.
    """

    url = "/api/power_sync/powerwall/gateway_info"
    name = "api:power_sync:powerwall:gateway_info"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"},
                status=503,
            )

        # Walk hass.data for the running Tesla coordinator so we can read
        # its cached site_info without making a fresh Fleet API call. The
        # coordinator refreshes site_info every 6 hours, so the cache is
        # almost always populated — and when it isn't we fall back to a
        # direct fetch below.
        bucket = self._hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        tesla_coord = bucket.get("tesla_coordinator")
        site_info: dict[str, Any] | None = None
        if tesla_coord is not None:
            cached = getattr(tesla_coord, "_site_info_cache", None)
            if isinstance(cached, dict) and cached:
                site_info = cached

        if site_info is None:
            # Cache miss — fetch directly. We reuse the existing token
            # helper so all three provider paths (PowerSync proxy,
            # Teslemetry, Fleet API) work identically here.
            try:
                from .. import get_tesla_api_token
                from ..const import CONF_TESLA_ENERGY_SITE_ID, CONF_FLEET_API_BASE_URL, get_tesla_api_base_url
                from homeassistant.helpers.aiohttp_client import async_get_clientsession

                token, provider = get_tesla_api_token(self._hass, entry)
                base = get_tesla_api_base_url(provider, entry.data.get(CONF_FLEET_API_BASE_URL))
                site_id = entry.data.get(CONF_TESLA_ENERGY_SITE_ID)
                if not token or not base or not site_id:
                    return web.json_response(
                        {
                            "success": False,
                            "error": "Tesla API not configured",
                        },
                        status=503,
                    )
                session = async_get_clientsession(self._hass)
                url = f"{base}/api/1/energy_sites/{site_id}/site_info"
                headers = {"Authorization": f"Bearer {token}"}
                async with session.get(url, headers=headers) as resp:
                    if resp.status != 200:
                        return web.json_response(
                            {
                                "success": False,
                                "error": f"Fleet API site_info failed ({resp.status})",
                            },
                            status=502,
                        )
                    data = await resp.json()
                    site_info = data.get("response", {}) if isinstance(data, dict) else {}
            except Exception as err:
                _LOGGER.exception("gateway_info fetch error")
                return web.json_response(
                    {"success": False, "error": "Gateway info fetch failed"},
                    status=502,
                )

        din = site_info.get("id") if isinstance(site_info, dict) else None
        site_name = (
            site_info.get("site_name")
            if isinstance(site_info, dict)
            else None
        )

        gateway_serial: str | None = None
        part_number: str | None = None
        if isinstance(din, str) and din:
            parts = din.split("--")
            if len(parts) >= 2:
                # Some DIN formats have >2 parts; the serial is always the
                # last non-empty segment. This matches pypowerwall's parser
                # and handles both ``STSTSM--TG123`` and edge cases like
                # ``TESLA--STSTSM--TG123``.
                tail = [p for p in parts if p]
                if tail:
                    gateway_serial = tail[-1]
                    if len(tail) >= 2:
                        part_number = tail[-2]
            else:
                gateway_serial = din

        return web.json_response(
            {
                "success": True,
                "gateway_serial": gateway_serial,
                "part_number": part_number,
                "site_name": site_name,
                "din": din,
            }
        )


class PowerwallDiscoverView(HomeAssistantView):
    """GET a list of candidate Powerwall gateway IPs from Home Assistant's mDNS.

    Tesla gateways advertise themselves as ``_teslapowerwall._tcp`` on the
    local network. HA has a built-in zeroconf browser that maintains a live
    cache of service advertisements — we query that cache (no network
    traffic of our own) and return the candidates to the mobile app so the
    pairing wizard can offer a "Detect Gateway" button instead of forcing
    the user to dig through their router's DHCP client list.

    Results are best-effort: an empty list just means the browser hasn't
    seen the gateway advertise yet. Many routers drop mDNS between
    subnets, so a user with a guest / IoT VLAN may need to enter the IP
    manually anyway.
    """

    url = "/api/power_sync/powerwall/discover"
    name = "api:power_sync:powerwall:discover"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        candidates: list[dict[str, Any]] = []
        try:
            # Lazy import so the module still loads on HA installs that
            # somehow have zeroconf disabled.
            from homeassistant.components.zeroconf import async_get_instance

            # HA's async_get_instance() returns an HaZeroconf instance
            # (subclass of zeroconf.Zeroconf) directly — there is no
            # .zeroconf attribute on it. Earlier HA versions wrapped it
            # in an AsyncZeroconf, which is where the old .zeroconf
            # accessor came from; using it on the modern API raises
            # AttributeError.
            zc = await async_get_instance(self._hass)
            # Tesla gateways advertise under several service types across
            # firmware generations — check the common ones. Use the
            # AsyncServiceBrowser cache via async_get_service_info which
            # is the supported path on HaZeroconf.
            service_types = [
                "_teslapowerwall._tcp.local.",
                "_teslanterstudio._tcp.local.",
            ]
            from zeroconf import ServiceBrowser

            for service_type in service_types:
                # entries_with_name is the lowest-level cache read — it
                # returns any DNS record whose name matches. We pull
                # service names out of the cached PTR records then
                # resolve each one into a ServiceInfo with a short
                # timeout to avoid blocking when the record is gone.
                try:
                    cache_entries = list(zc.cache.entries_with_name(service_type))
                except Exception:
                    cache_entries = []
                service_names: set[str] = set()
                for entry in cache_entries:
                    try:
                        alias = getattr(entry, "alias", None)
                        if alias:
                            service_names.add(alias)
                    except Exception:
                        continue

                for name in service_names:
                    try:
                        service_info = zc.get_service_info(
                            service_type, name, timeout=500
                        )
                        if service_info is None:
                            continue
                        addresses: list[str] = []
                        try:
                            addresses = service_info.parsed_addresses() or []
                        except Exception:
                            pass
                        for addr in addresses:
                            candidates.append(
                                {
                                    "ip": addr,
                                    "name": name,
                                    "port": service_info.port,
                                    "service_type": service_type,
                                }
                            )
                    except Exception:
                        # Don't let one bad record break the whole browse.
                        continue
        except Exception as err:
            _LOGGER.debug("Gateway mDNS discover failed: %s", err)

        # Dedupe by IP — multiple service types can advertise the same host.
        seen_ips: set[str] = set()
        deduped = []
        for c in candidates:
            if c["ip"] in seen_ips:
                continue
            seen_ips.add(c["ip"])
            deduped.append(c)

        return web.json_response(
            {"success": True, "candidates": deduped}
        )


class PowerwallSafetyConfigView(HomeAssistantView):
    """GET/POST the manual off-grid SOC floor.

    Separate from ``curtailment_fallback`` because the manual floor applies
    to the always-available ``power_sync.powerwall_go_off_grid`` service
    and the Battery Setup "Go Off-Grid" button — not the opt-in curtailment
    fallback path. Keeping them on different endpoints makes the mental
    model clearer: one knob for "how low can I let the battery get when I
    deliberately go off-grid", one knob for "how low can I let it get when
    PowerSync automatically goes off-grid to block excess export".
    """

    url = "/api/power_sync/powerwall/safety_config"
    name = "api:power_sync:powerwall:safety_config"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"},
                status=503,
            )
        min_soc = int(
            entry.options.get(
                CONF_POWERWALL_OFF_GRID_MIN_SOC,
                entry.data.get(
                    CONF_POWERWALL_OFF_GRID_MIN_SOC,
                    DEFAULT_POWERWALL_OFF_GRID_MIN_SOC,
                ),
            )
        )
        return web.json_response(
            {
                "success": True,
                "off_grid_min_soc": min_soc,
            }
        )

    async def post(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"},
                status=503,
            )
        try:
            body = await request.json()
        except Exception:
            body = {}
        if "off_grid_min_soc" not in body:
            return web.json_response(
                {"success": False, "error": "off_grid_min_soc required"},
                status=400,
            )
        try:
            v = int(body["off_grid_min_soc"])
        except (TypeError, ValueError):
            return web.json_response(
                {"success": False, "error": "off_grid_min_soc must be an integer"},
                status=400,
            )
        # Hard clamp to the safe range — 0% would let the user fully drain
        # the battery, 90% would make the feature useless.
        clamped = max(5, min(90, v))
        new_options = dict(entry.options)
        new_options[CONF_POWERWALL_OFF_GRID_MIN_SOC] = clamped
        self._hass.config_entries.async_update_entry(entry, options=new_options)
        return web.json_response(
            {"success": True, "off_grid_min_soc": clamped}
        )


class PowerwallCurtailmentFallbackView(HomeAssistantView):
    """GET/POST the Powerwall off-grid curtailment fallback config + status.

    GET returns the current options and the live fallback state so the app
    can show "Currently off-grid due to curtailment" with a session duration
    counter.

    POST updates any of ``enabled``, ``min_soc``, ``max_seconds`` in
    entry.options. The per-entry PowerwallCurtailmentFallback singleton
    re-reads options on every gate check, so there is no need to reset it.
    """

    url = "/api/power_sync/powerwall/curtailment_fallback"
    name = "api:power_sync:powerwall:curtailment_fallback"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"},
                status=503,
            )
        enabled = bool(
            entry.options.get(
                CONF_POWERWALL_OFFGRID_AS_CURTAILMENT,
                entry.data.get(
                    CONF_POWERWALL_OFFGRID_AS_CURTAILMENT,
                    DEFAULT_POWERWALL_OFFGRID_AS_CURTAILMENT,
                ),
            )
        )
        min_soc = int(
            entry.options.get(
                CONF_POWERWALL_OFFGRID_CURTAILMENT_MIN_SOC,
                entry.data.get(
                    CONF_POWERWALL_OFFGRID_CURTAILMENT_MIN_SOC,
                    DEFAULT_POWERWALL_OFFGRID_CURTAILMENT_MIN_SOC,
                ),
            )
        )
        max_seconds = int(
            entry.options.get(
                CONF_POWERWALL_OFFGRID_CURTAILMENT_MAX_SECONDS,
                entry.data.get(
                    CONF_POWERWALL_OFFGRID_CURTAILMENT_MAX_SECONDS,
                    DEFAULT_POWERWALL_OFFGRID_CURTAILMENT_MAX_SECONDS,
                ),
            )
        )
        fallback = _get_curtailment_fallback(self._hass, entry)
        return web.json_response(
            {
                "success": True,
                "config": {
                    "enabled": enabled,
                    "min_soc": min_soc,
                    "max_seconds": max_seconds,
                },
                "status": fallback.status().to_dict(),
            }
        )

    async def post(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response(
                {"success": False, "error": "PowerSync not configured"},
                status=503,
            )
        try:
            body = await request.json()
        except Exception:
            body = {}
        new_options = dict(entry.options)
        if "enabled" in body:
            new_options[CONF_POWERWALL_OFFGRID_AS_CURTAILMENT] = bool(body["enabled"])
        if "min_soc" in body:
            try:
                v = int(body["min_soc"])
            except (TypeError, ValueError):
                return web.json_response(
                    {"success": False, "error": "min_soc must be an integer"},
                    status=400,
                )
            new_options[CONF_POWERWALL_OFFGRID_CURTAILMENT_MIN_SOC] = max(
                0, min(100, v)
            )
        if "max_seconds" in body:
            try:
                v = int(body["max_seconds"])
            except (TypeError, ValueError):
                return web.json_response(
                    {"success": False, "error": "max_seconds must be an integer"},
                    status=400,
                )
            # Clamp 10 minutes … 24 hours.
            new_options[CONF_POWERWALL_OFFGRID_CURTAILMENT_MAX_SECONDS] = max(
                600, min(86400, v)
            )
        self._hass.config_entries.async_update_entry(entry, options=new_options)
        return await self.get(request)


def _advanced_control_entry(hass, entry_id):
    entries = hass.config_entries.async_entries(DOMAIN)
    if entry_id is None and len(entries) == 1:
        return entries[0]
    if not isinstance(entry_id, str):
        raise ValueError("Specify entry_id for this PowerSync control")
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise ValueError("PowerSync entry is unavailable")
    return entry


class PowerwallBatteryOutputView(HomeAssistantView):
    """Explicit versioned API; never falls back to legacy force discharge."""
    url = "/api/power_sync/powerwall/battery_dispatch"
    name = "api:power_sync:powerwall:battery_dispatch"
    requires_auth = True

    def __init__(self, hass):
        self._hass = hass

    def _entry_control(self, entry):
        control = self._hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("battery_output_control")
        if control is None:
            raise ValueError("Battery output control is unavailable")
        return control

    def _control(self, entry_id):
        return self._entry_control(_advanced_control_entry(self._hass, entry_id))

    async def get(self, request):
        try:
            entry = _advanced_control_entry(self._hass, request.query.get("entry_id"))
            result = await self._entry_control(entry).read()
            return web.json_response({"success": True, **result, "entry_id": entry.entry_id})
        except (ValueError, HomeAssistantError) as error:
            return web.json_response({"success": False, "error": str(error)}, status=409)

    async def post(self, request):
        from .battery_output import BatteryOutputError
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid battery output request")
            control = self._control(data.get("entry_id"))
            user = request.get("hass_user")
            context = Context(user_id=user.id if user else None)
            result = await control.dispatch(data, context)
            return web.json_response(result)
        except (ValueError, HomeAssistantError) as error:
            code = getattr(error, "code", "battery_output_failed")
            # The dashboard shows this text too; log it so a refusal is never silent.
            _LOGGER.warning("Battery target refused (%s): %s", code, error)
            status = 409 if "conflict" in code or "takeover" in code else 400
            return web.json_response({"success": False, "error": code, "message": str(error)}, status=status)


class PowerwallBatteryOutputStopView(PowerwallBatteryOutputView):
    url = "/api/power_sync/powerwall/battery_dispatch/stop"
    name = "api:power_sync:powerwall:battery_dispatch:stop"

    async def post(self, request):
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid battery stop request")
            control = self._control(data.get("entry_id"))
            user = request.get("hass_user")
            return web.json_response(await control.end(data, Context(user_id=user.id if user else None)))
        except (ValueError, HomeAssistantError) as error:
            return web.json_response({"success": False, "error": getattr(error, "code", "battery_output_stop_failed"),
                                      "message": str(error)}, status=409)


class PowerwallNativeSiteLimitsView(PowerwallBatteryOutputView):
    url = "/api/power_sync/powerwall/native_site_limits"
    name = "api:power_sync:powerwall:native_site_limits"

    def _entry_control(self, entry):
        control = self._hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("native_site_limits_control")
        if control is None:
            raise ValueError("Native site limits are unavailable")
        return control

    async def post(self, request):
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("Invalid native site limit request")
            user = request.get("hass_user")
            if data.get("operation") in ("approve", "rebaseline") and (user is None or not user.is_admin):
                return web.json_response({"success": False, "error": "administrator_approval_required"}, status=403)
            result = await self._control(data.get("entry_id")).execute(data, actor=user.id if user else None)
            return web.json_response(result)
        except (ValueError, HomeAssistantError) as error:
            return web.json_response({"success": False, "error": getattr(error, "code", "native_site_limits_failed"),
                                      "message": str(error)}, status=409)


class PowerwallBackupPreparationView(PowerwallBatteryOutputView):
    url = "/api/power_sync/powerwall/backup_preparation"
    name = "api:power_sync:powerwall:backup_preparation"

    def _entry_control(self, entry):
        control = self._hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get("backup_preparation_control")
        if control is None:
            raise ValueError("Backup preparation is unavailable")
        return control

    async def post(self, request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid backup request")
            user = request.get("hass_user")
            result = await self._control(body.get("entry_id")).execute(body, Context(user_id=user.id if user else None))
            return web.json_response(result)
        except (ValueError, HomeAssistantError) as error:
            return web.json_response({"success": False, "error": str(error)}, status=409)


def register_views(hass: HomeAssistant) -> None:
    """Wire up every Powerwall-local view onto the HA http app."""
    hass.http.register_view(PowerwallBatteryOutputView(hass))
    hass.http.register_view(PowerwallBatteryOutputStopView(hass))
    hass.http.register_view(PowerwallNativeSiteLimitsView(hass))
    hass.http.register_view(PowerwallBackupPreparationView(hass))
    hass.http.register_view(PowerwallPairStartView(hass))
    hass.http.register_view(PowerwallPairStatusView(hass))
    hass.http.register_view(PowerwallPairCancelView(hass))
    hass.http.register_view(PowerwallPairUnpairView(hass))
    hass.http.register_view(PowerwallSetGatewayIpView(hass))
    hass.http.register_view(PowerwallOffGridView(hass))
    hass.http.register_view(PowerwallLocalStatusView(hass))
    hass.http.register_view(PowerwallControlMethodView(hass))
    hass.http.register_view(PowerwallSafetyConfigView(hass))
    hass.http.register_view(PowerwallCurtailmentFallbackView(hass))
    hass.http.register_view(PowerwallDiscoverView(hass))
    hass.http.register_view(PowerwallGatewayInfoView(hass))
    hass.http.register_view(PowerwallCalibrationDelayView(hass))
    hass.http.register_view(PowerwallDebugConfigView(hass))
    hass.http.register_view(PowerwallDebugProbeView(hass))
    hass.http.register_view(PowerwallCloudProbeView(hass))


class PowerwallCalibrationDelayView(HomeAssistantView):
    """Read support/budget, or request exactly one user-authorized deferral."""
    url = "/api/power_sync/powerwall/calibration_delay"
    name = "api:power_sync:powerwall:calibration_delay"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        data = {"entry_id": request.query["entry_id"]} if request.query.get("entry_id") else {}
        try:
            result = await self._hass.services.async_call(DOMAIN, "powerwall_get_battery_calibration_delay_status", data,
                blocking=True, return_response=True)
            return self.json(result)
        except HomeAssistantError as error:
            return self.json({"supported": False, "reason": str(error)}, status_code=409)

    async def post(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
            request_id = data.get("request_id") if isinstance(data, dict) else None
            if not isinstance(request_id, str) or not 1 <= len(request_id) <= 80 or not all(c.isascii() and (c.isalnum() or c in "-_") for c in request_id):
                raise ValueError("request_id is required")
            validate_delay_hours(data.get("delay_hours"))
            if "entry_id" in data and not isinstance(data["entry_id"], str):
                raise ValueError("invalid entry_id")
            data = {key: value for key, value in data.items() if key in ("delay_hours", "request_id", "entry_id")}
        except (ValueError, TypeError):
            return self.json({"error": "invalid_calibration_delay_request"}, status_code=400)
        user = request.get("hass_user")
        if user is None:
            return self.json({"error": "authentication_required"}, status_code=401)
        try:
            result = await self._hass.services.async_call(DOMAIN, "powerwall_delay_battery_calibration", data,
                blocking=True, return_response=True, context=Context(user_id=user.id))
            if not isinstance(result, dict):
                return self.json({"error": "calibration_delay_response_unavailable", "retry_safe": False}, status_code=503)
            return self.json(result, status_code=200 if result.get("command_acknowledged") else 503)
        except HomeAssistantError as error:
            return self.json({"error": str(error), "retry_safe": False}, status_code=409)


class PowerwallDebugConfigView(HomeAssistantView):
    """TEMPORARY: dump gateway config.json for debugging islanding keys."""
    url = "/api/power_sync/powerwall/debug_config"
    name = "api:power_sync:powerwall:debug_config"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        entry = _get_entry(self._hass)
        if entry is None:
            return web.json_response({"error": "no entry"}, status=503)
        coordinator = await ensure_coordinator(self._hass, entry)
        if coordinator is None or coordinator.client is None:
            return web.json_response({"error": "no client"}, status=503)
        client = coordinator.client
        din = client.din
        if not din:
            return web.json_response({"error": f"no din={din}"}, status=503)
        config = await client._transport.read_config(din)
        if config is None:
            return web.json_response({"error": "read_config returned None"}, status=502)
        return web.json_response({"success": True, "config": config})


class PowerwallControlMethodView(HomeAssistantView):
    """Read/save the backend-owned Tesla actuator preference."""
    url = "/api/power_sync/powerwall/control_method"
    name = "api:power_sync:powerwall:control_method"
    requires_auth = True

    def __init__(self, hass):
        self._hass = hass

    def _entry(self, entry_id=None):
        entries = self._hass.config_entries.async_entries(DOMAIN)
        entries = [entry for entry in entries if
            {**entry.data, **entry.options}.get("battery_system", "tesla") == "tesla"]
        if entry_id:
            return next((entry for entry in entries if entry.entry_id == entry_id), None)
        return entries[0] if len(entries) == 1 else None

    def _status(self, entry):
        from .control_method import METHODS, control_method, runtime_route
        config = {**entry.data, **entry.options}
        runtime = self._hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
        paired = local_battery_dispatch_configured(config)
        active = next((runtime.get(key, {}) for key in ("force_charge_state", "force_discharge_state")
                       if runtime.get(key, {}).get("active")), {})
        return {"success": True, "method": control_method(config),
            "effective_method": ("local" if active.get("powerwall_local_dispatch") else "tariff") if active else None,
            "available_methods": list(METHODS) if paired else ["tariff", "auto"],
            "charge_method": runtime_route(runtime, config, "charge"),
            "discharge_method": runtime_route(runtime, config, "discharge"),
            "local_ceiling_w": 10000, "changing": bool(runtime.get("tesla_control_method_changing"))}

    async def get(self, request):
        entry = self._entry(request.query.get("entry_id"))
        if entry is None:
            return self.json({"success": False, "error": "Select a configured Tesla site"}, status_code=404)
        return self.json(self._status(entry))

    async def post(self, request):
        from .control_method import set_control_method, validate_method
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Expected a control method")
            method = validate_method(body.get("method"))
        except (ValueError, TypeError):
            return self.json({"success": False, "error": "Choose tariff, local or auto"}, status_code=400)
        entry = self._entry(body.get("entry_id"))
        if entry is None:
            return self.json({"success": False, "error": "Select a configured Tesla site"}, status_code=404)
        try:
            await set_control_method(self._hass, entry, method)
        except (HomeAssistantError, ValueError) as error:
            return self.json({"success": False, "error": str(error)}, status_code=409)
        return self.json(self._status(entry))
