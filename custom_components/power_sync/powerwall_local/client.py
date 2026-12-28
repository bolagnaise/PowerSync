"""Unified local Powerwall client for PW2 and PW3 over RSA-signed v1r.

Both generations now route all reads and writes through the signed protobuf
transport at ``/tedapi/v1r``. Live snapshots come from a single
``DeviceControllerQuery`` envelope plus a ``config.json`` read for the
operation mode and backup reserve — no Bearer login or customer password
required. Islanding commands use the same signed transport.

The RSA private key + DIN are established during cloud pairing (Fleet API);
without both, this client refuses to construct.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable

from .dispatch_timing import timed_renewal_read
from .exceptions import (
    PowerwallLocalError,
    PowerwallSignatureError,
    PowerwallUnreachableError,
)
from .fleet_api_bms import (
    build_device_controller_query_envelope,
    device_command_body,
    is_teslemetry_base,
    parse_device_controller_response,
)
from ..powerwall_host import normalize_powerwall_gateway_host
from .normalization import (
    native_grid_charging_reading,
    normalize_local_soc_percent,
)
from .pairing import _authorization_command_payload, _extract_teslemetry_client_state
from .signaling import TeslaSignalingClient
from .transport import TEDAPIv1rTransport

_LOGGER = logging.getLogger(__name__)

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_AUTHORIZED_STATE_CODES = {
    "PENDING_VERIFICATION": 1,
    "PENDING_VERIFICATION_TIMEOUT": 2,
    "VERIFIED": 3,
    "REMOVED": 4,
}
_CONNECTED_GRID_STATES = {"active", "systemgridconnected"}
_OFF_GRID_STATES = {
    "inactive",
    "islanded",
    "off-grid",
    "systemislandedactive",
}


def _grid_status_is_off_grid(value: Any) -> bool | None:
    """Classify only terminal grid states; preserve transitions as unknown."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in _CONNECTED_GRID_STATES:
        return False
    if normalized in _OFF_GRID_STATES:
        return True
    return None


def is_loopback_host(host: str | None) -> bool:
    """Return True for loopback placeholders that are not real gateway hosts."""
    return str(host or "").strip().lower() in _LOOPBACK_HOSTS


def _matching_authorized_client_state(
    clients: list[dict[str, Any]], public_key_b64: str
) -> int | None:
    """Return the numeric state for our key across local/cloud payload shapes."""
    for client in clients:
        public_key = client.get("public_key") or client.get("Public_key", "")
        if public_key != public_key_b64:
            continue
        state = client.get("state")
        if state is None:
            state = client.get("State")
        if isinstance(state, int):
            return state
        state_text = str(state or "").strip().upper()
        if state_text.startswith("AUTHORIZED_STATE_"):
            state_text = state_text.removeprefix("AUTHORIZED_STATE_")
        if state_text in _AUTHORIZED_STATE_CODES:
            return _AUTHORIZED_STATE_CODES[state_text]
        try:
            return int(state_text)
        except (TypeError, ValueError):
            return None
    return None


class PowerwallVersion(str, Enum):
    """Known Powerwall generations. Stored in the config entry."""

    PW2 = "pw2"
    PW3 = "pw3"


@dataclass
class PowerwallSnapshot:
    """Normalized local monitoring snapshot.

    Powers are in watts (positive = flowing in the named direction). SOC is
    0-100. ``grid_status`` uses Tesla's enum strings eg ``SystemGridConnected``
    / ``SystemIslandedActive``.
    """

    soc: float | None
    solar_w: float | None
    battery_w: float | None  # positive = discharge
    grid_w: float | None  # positive = import
    load_w: float | None
    grid_status: str | None
    operation_mode: str | None
    backup_reserve_percent: int | None
    raw: dict[str, Any]
    grid_charging_enabled: bool | None = None
    grid_export_rule: str | None = None
    # Best-effort fields from /api/system_status (PW2; may be None on PW3).
    # Keep None when the endpoint is unsupported so consumers know to skip.
    system_island_state: str | None = None
    pw_count: int | None = None
    total_pack_full_wh: float | None = None
    total_pack_remaining_wh: float | None = None
    battery_blocks: list[dict[str, Any]] | None = None
    alerts: list[dict[str, Any]] | None = None
    # Request start of this exact returned DCQ attempt; never persisted/rebased.
    observed_monotonic: float | None = None
    grid_charging_permission_source: str = "unknown"
    # Only an actual signed config read earns this provenance; DCQ-only
    # refreshes with supplied config leave it unknown.
    config_observed_monotonic: float | None = None
    v1r_components: dict[str, Any] | None = None
    solar_strings: dict[str, Any] | None = None


class PowerwallLocalClient:
    """RSA-signed local Powerwall client (both PW2 and PW3)."""

    def __init__(
        self,
        host: str,
        *,
        version: PowerwallVersion,
        private_key_pem: bytes,
        din: str,
        fleet_api_base: str | None = None,
        fleet_api_token: str | None = None,
        energy_site_id: int | str | None = None,
        signaling: TeslaSignalingClient | None = None,
        local_access_enabled: bool = True,
    ) -> None:
        if not private_key_pem:
            raise PowerwallLocalError(
                "PowerwallLocalClient requires the RSA private key from cloud pairing"
            )
        if not din:
            raise PowerwallLocalError(
                "PowerwallLocalClient requires the gateway DIN from cloud pairing"
            )

        self._host = normalize_powerwall_gateway_host(host)
        self._version = version
        self._din = din
        self._fleet_api_base = fleet_api_base
        self._fleet_api_token = fleet_api_token
        self._energy_site_id = energy_site_id
        self._signaling = signaling
        self._local_access_enabled = local_access_enabled

        # Saved pre-curtailment state so we can restore the user's actual
        # operation mode + backup reserve when curtailment ends.
        self._saved_real_mode: str | None = None
        self._saved_reserve_percent: int | None = None
        self._curtailment_active = False

        self._transport: TEDAPIv1rTransport = TEDAPIv1rTransport(
            self._host, private_key_pem, din=din,
        )

    @property
    def version(self) -> PowerwallVersion:
        return self._version

    @property
    def host(self) -> str:
        return self._host

    @property
    def local_access_enabled(self) -> bool:
        """Whether LAN TEDAPI calls should be attempted for this client."""
        return self._local_access_enabled

    @property
    def signaling(self) -> TeslaSignalingClient | None:
        return self._signaling

    @property
    def signaling_connected(self) -> bool:
        return self._signaling is not None and self._signaling.is_connected

    @property
    def din(self) -> str | None:
        return self._din or self._transport.din

    async def _fetch_dcq_local(self) -> dict[str, Any] | None:
        """Send a DeviceControllerQuery directly to the gateway over LAN.

        Builds the same protobuf envelope used by the Fleet-API cloud relay
        path but POSTs it through the signed v1r transport for sub-100ms
        latency. Returns the decoded JSON payload or None on any failure.
        """
        try:
            envelope = build_device_controller_query_envelope(self._din)
        except Exception as err:
            _LOGGER.error("DeviceControllerQuery encode failed: %s", err)
            return None

        try:
            resp = await self._transport.post_v1r(envelope, self._din)
        except PowerwallUnreachableError:
            raise
        except PowerwallSignatureError:
            # Preserve rejected/revoked-key semantics so the coordinator can
            # disable local polling and surface the re-pair workflow.
            raise
        except PowerwallLocalError as err:
            _LOGGER.warning("DeviceControllerQuery v1r POST failed: %s", err)
            return None
        if not resp.ok or not resp.inner_bytes:
            _LOGGER.debug(
                "DeviceControllerQuery returned no inner bytes (fault=%s, http=%s)",
                resp.fault_name, resp.http_status,
            )
            return None

        try:
            return parse_device_controller_response(resp.inner_bytes)
        except Exception as err:
            _LOGGER.warning("DeviceControllerQuery decode error: %s", err)
            return None

    async def get_pw3_components(self) -> dict[str, Any] | None:
        """Read fresh leader PCH/BMS/BAGGR telemetry over the paired LAN path.

        This does not provide independent follower PCH readings. A caller
        must verify signal timestamps before using topology for control.
        """
        if not self._local_access_enabled or is_loopback_host(self._host):
            raise PowerwallUnreachableError("Powerwall local access disabled")
        from .fleet_api_bms import build_pw3_components_query_envelope

        envelope = build_pw3_components_query_envelope(self._din)
        response = await self._transport.post_v1r(envelope, self._din, offload_signing=True)
        if not response.ok or not response.inner_bytes:
            return None
        return parse_device_controller_response(response.inner_bytes)

    async def get_snapshot(self) -> PowerwallSnapshot:
        """Read live DCQ/config together with one bounded incomplete-read retry."""
        return await self._read_snapshot()

    @staticmethod
    def native_grid_charging_reading(config):
        """Use native boolean defaults without a firmware query or cache."""
        return native_grid_charging_reading(config)

    async def get_control_snapshot(self, native_config: dict) -> PowerwallSnapshot:
        """Refresh only DCQ after a writer has read its hash-checked config.

        The supplied config keeps its own provenance. It is never marked as
        newly read by the DCQ timestamp; the writer still checks its native hash.
        """
        return await self._read_snapshot(native_config)

    async def _read_snapshot(self, native_config=None) -> PowerwallSnapshot:
        for attempt in range(2):
            if not self._local_access_enabled or is_loopback_host(self._host):
                raise PowerwallUnreachableError(
                    "Powerwall local access disabled; gateway IP is not configured"
                )

            started = time.monotonic()
            if native_config is None:
                dcq, cfg = await asyncio.gather(
                    timed_renewal_read("dcq", self._fetch_dcq_local),
                    timed_renewal_read("config", self._transport.read_config, self._din),
                    return_exceptions=True,
                )
            else:
                # No cached/last-good SOC: each attempt replaces the whole DCQ.
                dcq, cfg = (await asyncio.gather(timed_renewal_read("dcq", self._fetch_dcq_local),
                                               return_exceptions=True))[0], native_config

            if isinstance(dcq, BaseException):
                if not isinstance(dcq, Exception) or isinstance(
                    dcq, (PowerwallUnreachableError, PowerwallSignatureError)
                ):
                    raise dcq
                _LOGGER.warning("DeviceControllerQuery raised: %s", dcq)
                dcq = None
            if isinstance(cfg, BaseException):
                if not isinstance(cfg, Exception) or isinstance(cfg, PowerwallSignatureError):
                    raise cfg
                _LOGGER.debug("config.json read raised: %s", cfg)
                cfg = None

            if dcq:
                snapshot = _snapshot_from_dcq(dcq, cfg if isinstance(cfg, dict) else None)
                snapshot.observed_monotonic = started
                snapshot.config_observed_monotonic = (
                    started if native_config is None and isinstance(cfg, dict) else None
                )
                required = (snapshot.soc, snapshot.battery_w, snapshot.grid_w,
                            snapshot.load_w, snapshot.solar_w)
                if attempt or all(type(v) in (int, float) and math.isfinite(v) for v in required):
                    return snapshot
            if attempt == 0:
                _LOGGER.debug("DeviceControllerQuery was empty or incomplete; retrying a fresh snapshot once")
                await asyncio.sleep(0.25)

        raise PowerwallUnreachableError(
            "Gateway returned no DeviceControllerQuery data"
        )

    async def verify_pairing(self) -> int | None:
        """Check our key's state on the gateway via list_authorized_clients.

        Returns the state integer (2=pending, 3=verified) or None if
        we couldn't determine it. Matches on our specific public key.
        """
        our_pubkey_b64 = base64.b64encode(
            self._transport._public_key_der
        ).decode()

        if self._local_access_enabled and not is_loopback_host(self._host):
            try:
                payload = await self.list_authorized_clients()
            except Exception as err:
                _LOGGER.warning(
                    "verify_pairing: local authorized-client read failed; "
                    "falling back to Fleet API: %s",
                    err,
                )
            else:
                if payload is not None:
                    state = _matching_authorized_client_state(
                        payload.get("clients") or [], our_pubkey_b64
                    )
                    if state is not None:
                        _LOGGER.info(
                            "verify_pairing: found our key locally — state=%s",
                            state,
                        )
                        return state
                    _LOGGER.warning(
                        "verify_pairing: our key not found in %d local clients",
                        len(payload.get("clients") or []),
                    )
                    return None

        return await self._verify_pairing_cloud(our_pubkey_b64)

    async def _verify_pairing_cloud(self, our_pubkey_b64: str) -> int | None:
        """Fall back to the existing Fleet API authorized-client lookup."""
        if not self._fleet_api_base or not self._fleet_api_token or not self._energy_site_id:
            return None

        import aiohttp

        url = (
            f"{self._fleet_api_base}/api/1/energy_sites/"
            f"{self._energy_site_id}/command"
        )
        headers = {
            "Authorization": f"Bearer {self._fleet_api_token}",
            "Content-Type": "application/json",
        }
        payload = _authorization_command_payload(
            "list_authorized_clients_request",
            {"list_authorized_clients_request": {}},
        )
        teslemetry = is_teslemetry_base(self._fleet_api_base)

        try:
            async with aiohttp.ClientSession() as sess:
                timeout = aiohttp.ClientTimeout(total=15)
                # Teslemetry has its own decoded route for this read.
                request = (
                    sess.get(f"{url}/authorized_clients", headers=headers, timeout=timeout)
                    if teslemetry
                    else sess.post(url, json=payload, headers=headers, timeout=timeout)
                )
                async with request as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json()
        except Exception as err:
            _LOGGER.warning("verify_pairing: request failed: %s", err)
            return None

        if teslemetry:
            state = _extract_teslemetry_client_state(data, base64.b64decode(our_pubkey_b64))
            _LOGGER.info("verify_pairing: our key via Teslemetry — state=%s", state)
            return state

        # Extract clients list from response
        clients: list[dict] = []
        try:
            msg = data["response"]["message"]["Payload"]["Authorization"]["Message"]
            for key in ("ListAuthorizedClientsResponse", "list_authorized_clients_response"):
                if key in msg:
                    clients = msg[key].get("clients") or msg[key].get("Clients") or []
                    break
        except (KeyError, TypeError):
            try:
                msg = data["response"]["message"]["payload"]["authorization"]["message"]
                for key in ("ListAuthorizedClientsResponse", "list_authorized_clients_response"):
                    if key in msg:
                        clients = msg[key].get("clients") or msg[key].get("Clients") or []
                        break
            except (KeyError, TypeError):
                return None

        state = _matching_authorized_client_state(clients, our_pubkey_b64)
        if state is not None:
            _LOGGER.info("verify_pairing: found our key via cloud — state=%s", state)
            return state

        _LOGGER.warning("verify_pairing: our key not found in %d clients", len(clients))
        return None

    async def set_grid_import_export(
        self,
        *,
        customer_preferred_export_rule: str | None = None,
        disallow_charge_from_grid_with_solar_installed: bool | None = None,
    ) -> bool:
        """Write local export and/or grid-charge policy in one config update."""
        updates: dict[str, Any] = {}
        if customer_preferred_export_rule is not None:
            if customer_preferred_export_rule not in ("battery_ok", "pv_only", "never"):
                raise ValueError(
                    "customer_preferred_export_rule must be battery_ok, pv_only, or never"
                )
            updates["site_info.customer_preferred_export_rule"] = (
                customer_preferred_export_rule
            )
        if disallow_charge_from_grid_with_solar_installed is not None:
            updates["site_info.disallow_charge_from_grid_with_solar_installed"] = bool(
                disallow_charge_from_grid_with_solar_installed
            )
        if not updates:
            raise ValueError("at least one grid import/export setting is required")
        return await self._transport.write_config(self._din, updates)

    async def dispatch_battery_power(self, power_watts: float, duration_seconds: int, *,
            before_write: Callable[[], None] | None = None,
            before_submit: Callable[[int], Awaitable[None]] | None = None) -> bool:
        """Request bounded local battery power without changing stored settings."""
        if not self._local_access_enabled or is_loopback_host(self._host):
            raise PowerwallUnreachableError("Powerwall LAN access is disabled")
        return await self._transport.dispatch_battery_power(
            self._din, power_watts, duration_seconds,
            **({"before_write": before_write} if before_write is not None else {}),
            **({"before_submit": before_submit} if before_submit is not None else {}))

    async def get_battery_calibration_delay_status(self) -> dict[str, Any]:
        """Read the gateway's deferral budget; never infer it from an alert."""
        from .calibration_delay import calibration_envelope, parse_calibration_status
        if not self._transport or not self._din:
            return {"supported": False, "reason": "paired_gateway_unavailable"}
        try:
            response = await self._transport.post_v1r(calibration_envelope(self._din).SerializeToString(), self._din)
        except (PowerwallLocalError, asyncio.TimeoutError):
            return {"supported": False, "reason": "calibration_delay_status_unavailable"}
        return {**parse_calibration_status(response.inner_bytes if response.ok else None), "read_at": time.time()}

    async def delay_battery_calibration(self, delay_hours: int, *, before_write: Callable[[], None] | None = None,
        before_command: Callable[[], Awaitable[None]] | None = None) -> dict[str, Any]:
        """Request one deferral, with fresh allowance and typed acknowledgement.

        Never replay after an uncertain write; a deferral may consume a limited
        gateway allowance. This is not a cancellation or a calibration reset.
        """
        from .calibration_delay import calibration_envelope, calibration_delay_acknowledged, validate_delay_hours
        validate_delay_hours(delay_hours)
        if before_write is not None:
            before_write()
        status = await self.get_battery_calibration_delay_status()
        if not status.get("supported"):
            raise PowerwallLocalError("Calibration delay status is unavailable on this gateway")
        if status["calibration_delays_left"] <= 0:
            raise PowerwallLocalError("The gateway reports no calibration deferrals remaining")
        if before_command is not None:
            await before_command()
        if before_write is not None:
            before_write()
        try:
            response = await self._transport.post_v1r(
                calibration_envelope(self._din, delay_hours).SerializeToString(), self._din,
                **({"before_send": before_write} if before_write is not None else {}),
            )
            acknowledged = response.ok and calibration_delay_acknowledged(response.inner_bytes)
        except (PowerwallLocalError, asyncio.TimeoutError):
            acknowledged = False
        observed = await self.get_battery_calibration_delay_status()
        return {"command_acknowledged": acknowledged, "requested_delay_hours": delay_hours,
            "status": observed, "retry_safe": False}

    async def set_on_grid_solar_curtailment(self, enabled: bool, *, before_write: Callable[[], None] | None = None) -> bool:
        """Allow gateway-managed solar reduction while connected to the grid.

        This is a persistent permission, not a PV power setpoint. An export
        restriction must also be configured to request zero/limited export.
        Disabling normally removes the key from the gateway's config.
        Only a fresh, structured config readback confirms the setting; this
        says nothing about measured PV production or third-party inverters.
        There is no Fleet API equivalent or fallback for this setting.
        """
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        if not self._transport or not self._din:
            return False
        if before_write is not None:
            before_write()
        if not await self._transport.write_config(
            self._din,
            {"site_info.on_grid_solar_curtailment_enabled": enabled},
            **({"before_write": before_write} if before_write is not None else {}),
        ):
            return False
        return await self.get_on_grid_solar_curtailment() is enabled

    async def get_on_grid_solar_curtailment(self) -> bool | None:
        """Read the persistent permission; unknown is not disabled."""
        if not self._transport or not self._din or not self._local_access_enabled:
            return None
        config = await self._transport.read_config(self._din)
        info = config.get("site_info") if isinstance(config, dict) else None
        if not isinstance(info, dict):
            return None
        observed = info.get("on_grid_solar_curtailment_enabled", False)
        return observed if isinstance(observed, bool) else None

    @property
    def dispatch_charge_limit_w(self) -> float | None:
        """Charging ceiling observed in a typed dispatch rejection."""
        return getattr(self._transport, "dispatch_charge_limit_w", None)

    @property
    def dispatch_discharge_limit_w(self) -> float | None:
        """Device-specific ceiling observed in a typed dispatch rejection."""
        return getattr(self._transport, "dispatch_discharge_limit_w", None)

    @property
    def dispatch_route(self) -> str:
        """"cloud" while battery dispatch goes through Tesla's cloud, else "local"."""
        return getattr(self._transport, "dispatch_route", "local")

    @property
    def dispatch_signature_ttl_seconds(self) -> int:
        return getattr(self._transport, "dispatch_signature_ttl_seconds", 12)

    async def prepare_dispatch_route(self) -> None:
        """Open Remote Service Access for cloud dispatch before sampling telemetry."""
        prepare = getattr(self._transport, "prepare_dispatch_route", None)
        if prepare is not None:
            await prepare(self._din)

    async def close_remote_service(self) -> None:
        """Close a Remote Service Access window PowerSync opened, if any."""
        close = getattr(self._transport, "close_remote_service", None)
        if close is not None:
            await close(self._din)

    @property
    def last_dispatch_refusal(self) -> dict[str, Any] | None:
        """The gateway's typed refusal of the latest dispatch request, if any."""
        from .transport import _LAST_DISPATCH_REFUSAL
        return _LAST_DISPATCH_REFUSAL.get()

    async def resume_battery_operation(self, *, before_write: Callable[[], None] | None = None,
                                       before_submit: Callable[[int], Awaitable[None]] | None = None) -> bool:
        """Release local dispatch; never substitute a cloud tariff write."""
        if not self._local_access_enabled or is_loopback_host(self._host):
            raise PowerwallUnreachableError("Powerwall LAN access is disabled")
        return await self._transport.resume_battery_operation(self._din,
            **({"before_write": before_write} if before_write is not None else {}),
            **({"before_submit": before_submit} if before_submit is not None else {}))

    async def schedule_max_backup(self, duration_seconds: int = 7200, *, end_ts: float | None = None, replace_existing: bool = True, start_ts: int | None = None) -> bool:
        """Schedule a local manual max-backup event."""
        return await self._transport.schedule_manual_backup(
            self._din, duration_seconds, **({"end_ts": end_ts} if end_ts is not None else {}),
            **({"replace_existing": False} if not replace_existing else {}),
            **({"start_ts": start_ts} if start_ts is not None else {})
        )

    async def cancel_max_backup(self) -> bool:
        """Cancel the active local manual max-backup event."""
        return await self._transport.cancel_manual_backup(self._din)

    async def get_backup_events(self) -> dict[str, Any] | None:
        """Read local manual and scheduled backup events."""
        return await self._transport.get_backup_events(self._din)

    async def get_v1r_diagnostics(self) -> dict[str, Any]:
        """Read the safe Common API diagnostics published by the gateway."""
        results = await asyncio.gather(
            self._transport.get_system_info(self._din),
            self._transport.get_networking_status(self._din),
            self._transport.check_internet(self._din),
            return_exceptions=True,
        )
        diagnostics: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for key, result in zip(
            ("system_info", "networking", "internet"),
            results,
            strict=True,
        ):
            if isinstance(result, Exception):
                diagnostics[key] = None
                errors[key] = str(result)
            else:
                diagnostics[key] = result
                if result is None:
                    errors[key] = "Gateway returned no usable response"
        diagnostics["errors"] = errors
        return diagnostics

    async def list_authorized_clients(self) -> dict[str, Any] | None:
        """Read authorized clients directly from the local gateway."""
        return await self._transport.list_authorized_clients(self._din)

    async def add_vehicle_client(self, vin: str, vehicle_key: bytes) -> bool | None:
        """Register a vehicle key on the gateway for Charge on Solar over LAN."""
        return await self._transport.add_vehicle_client(self._din, vin, vehicle_key)

    async def get_signed_commands_public_key(self) -> bytes | None:
        """Read the gateway's signed-commands ECC key directly over LAN."""
        return await self._transport.get_signed_commands_public_key(self._din)

    async def trigger_islanding(self) -> bool:
        """Send the explicit local black-start/islanding trigger."""
        return await self._transport.trigger_islanding(self._din)

    async def _wait_for_grid_state(
        self, *, off_grid: bool, timeout: float = 12.0
    ) -> bool:
        """Confirm a local island command from fresh gateway telemetry."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                snapshot = await self.get_snapshot()
            except Exception as err:
                _LOGGER.debug("grid-state readback failed while waiting: %s", err)
            else:
                is_off_grid = _grid_status_is_off_grid(
                    getattr(snapshot, "grid_status", None)
                )
                if is_off_grid is not None and is_off_grid == off_grid:
                    return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(1.0)

    async def go_off_grid(self, *, mode_override: int | None = None) -> bool:
        """Physically disconnect from the grid (contactor open).

        Tries the local V1R set-island + black-start sequence first and accepts
        it only after fresh local telemetry confirms the contactor state. A
        gateway acknowledgement without actuation therefore falls through to
        the proven Fleet ``device_command`` relay path.

        Default mode=6 works for both PW2 and PW3. Use ``mode_override``
        to test alternative values.
        """
        # Verify our key is state=3 (verified) before attempting off-grid
        key_state = await self.verify_pairing()
        if key_state is not None and key_state != 3:
            _LOGGER.error(
                "go_off_grid: pairing key state=%d (not verified). "
                "Toggle the DC isolator to complete pairing.",
                key_state,
            )
            return False
        if key_state is None:
            _LOGGER.warning(
                "go_off_grid: could not verify pairing state — proceeding anyway"
            )

        # Determine default mode — mode=6 works for both PW2 and PW3
        if mode_override is not None:
            mode = mode_override
            _LOGGER.info("go_off_grid: using mode_override=%d", mode)
        else:
            mode = 6

        if not self._din:
            _LOGGER.warning("go_off_grid: no DIN")
            return False

        if self._local_access_enabled and not is_loopback_host(self._host):
            try:
                set_ok = await self._transport.set_island_mode(
                    self._din,
                    off_grid=True,
                    force=True,
                    mode_override=mode,
                )
                trigger_ok = await self.trigger_islanding() if set_ok else False
                if (set_ok or trigger_ok) and await self._wait_for_grid_state(
                    off_grid=True
                ):
                    _LOGGER.info("go_off_grid: confirmed via local V1R")
                    return True
                _LOGGER.warning(
                    "go_off_grid: local V1R did not confirm islanding; "
                    "falling back to cloud"
                )
            except Exception as err:
                _LOGGER.warning(
                    "go_off_grid: local V1R failed; falling back to cloud: %s",
                    err,
                )

        _LOGGER.info("go_off_grid: cloud signed device_command fallback (mode=%d)", mode)
        return await self._send_signed_device_command(
            off_grid=True, mode_override=mode,
        )

    async def reconnect_grid(self) -> bool:
        """Reconnect to the grid (contactor close)."""
        if not self._din:
            return False

        if self._local_access_enabled and not is_loopback_host(self._host):
            try:
                local_ok = await self._transport.set_island_mode(
                    self._din, off_grid=False, force=False
                )
                if local_ok and await self._wait_for_grid_state(off_grid=False):
                    _LOGGER.info("reconnect_grid: confirmed via local V1R")
                    return True
                _LOGGER.warning(
                    "reconnect_grid: local V1R did not confirm reconnection; "
                    "falling back to cloud"
                )
            except Exception as err:
                _LOGGER.warning(
                    "reconnect_grid: local V1R failed; falling back to cloud: %s",
                    err,
                )

        _LOGGER.info("reconnect_grid: cloud signed device_command fallback (mode=1)")
        return await self._send_signed_device_command(off_grid=False)

    async def curtail_via_backup_mode(self) -> bool:
        """Stop grid export by switching to backup mode + 100% reserve.

        Uses local TEDAPI config.json write — no contactor cycling, no
        inverter restart, no solar dropout. Takes ~90s for the gateway
        to apply the config change. Saves the user's current operation
        mode + reserve so ``restore_from_curtailment`` can put them back.

        This is the mechanism for automated curtailment (negative pricing,
        demand charge windows). For manual off-grid use ``go_off_grid``.
        """
        if not self._transport or not self._din:
            _LOGGER.warning("curtail_via_backup_mode: no transport/din")
            return False

        # Read current config to save the user's values
        try:
            config = await self._transport.read_config(self._din)
            if config:
                self._saved_real_mode = config.get("default_real_mode", "self_consumption")
                si = config.get("site_info", {})
                self._saved_reserve_percent = int(si.get("backup_reserve_percent", 5))
                _LOGGER.info(
                    "curtail: saved mode=%s reserve=%s%%",
                    self._saved_real_mode, self._saved_reserve_percent,
                )
        except Exception as err:
            _LOGGER.warning("curtail: failed to read pre-curtailment config: %s", err)
            if self._saved_real_mode is None:
                self._saved_real_mode = "self_consumption"
            if self._saved_reserve_percent is None:
                self._saved_reserve_percent = 5

        ok = await self._transport.write_config(self._din, {
            "default_real_mode": "backup",
            "site_info.backup_reserve_percent": 100,
        })
        if ok:
            self._curtailment_active = True
            _LOGGER.info("curtail: config write succeeded — backup/100%%")
        else:
            _LOGGER.warning("curtail: config write failed")
        return ok

    async def restore_from_curtailment(self) -> bool:
        """Restore the user's operation mode + reserve after curtailment.

        Writes back the values captured by ``curtail_via_backup_mode``.
        """
        if not self._transport or not self._din:
            return False

        mode = self._saved_real_mode or "self_consumption"
        reserve = self._saved_reserve_percent if self._saved_reserve_percent is not None else 5

        _LOGGER.info("restore: writing mode=%s reserve=%s%%", mode, reserve)
        ok = await self._transport.write_config(self._din, {
            "default_real_mode": mode,
            "site_info.backup_reserve_percent": reserve,
        })
        if ok:
            self._curtailment_active = False
            _LOGGER.info("restore: config write succeeded")
        else:
            _LOGGER.warning("restore: config write failed")
        return ok

    @property
    def curtailment_active(self) -> bool:
        return self._curtailment_active

    async def _send_signed_device_command(
        self, *, off_grid: bool, mode_override: int | None = None,
    ) -> bool:
        """Send a signed island-mode command via cloud ``device_command``.

        Builds an RSA-signed ``RoutableMessage`` and sends through the
        cloud ``device_command`` endpoint as ``routable_message``. The
        gateway verifies our RSA signature from the paired key.
        """
        if not self._fleet_api_base or not self._fleet_api_token or not self._energy_site_id:
            return False
        if not self._transport or not self._din:
            return False

        import aiohttp

        action = "off_grid" if off_grid else "on_grid"
        url = (
            f"{self._fleet_api_base}/api/1/energy_sites/"
            f"{self._energy_site_id}/device_command"
        )
        headers = {
            "Authorization": f"Bearer {self._fleet_api_token}",
            "Content-Type": "application/json",
        }

        # Both PW2 and PW3: mode=6 off-grid (force=True), mode=1 reconnect
        try:
            signed_bytes = self._transport.build_signed_island_mode(
                self._din, off_grid=off_grid, mode_override=mode_override,
            )
        except Exception as err:
            _LOGGER.error("signed_device_command: failed to build signed bytes: %s", err)
            return False

        actual_mode = mode_override if mode_override is not None else (6 if off_grid else 1)
        _LOGGER.info(
            "signed_device_command: %s — setIslandMode(mode=%d) %d bytes",
            action, actual_mode, len(signed_bytes),
        )

        # Use "routable_message" field (NOT "energy_device_message").
        # Discovered via mitmproxy capture of Tesla app — the gateway
        # processes signed RoutableMessage bytes when sent via this field
        # and verifies the RSA signature from the paired key.
        payload = device_command_body(self._fleet_api_base, self._din, signed_bytes)

        try:
            async with aiohttp.ClientSession() as sess:
                control_session = getattr(self, "_control_session", None)
                if control_session is not None:
                    sess = control_session(sess, before_send=lambda: self._transport.check_signed_expiry(signed_bytes))
                async with sess.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=35),
                ) as resp:
                    body = await resp.text()
                    _LOGGER.info(
                        "signed_device_command %s: HTTP %d — %s",
                        action, resp.status, body[:500],
                    )
                    if resp.status != 200:
                        return False

                    return resp.status == 200 and "response" in body

        except Exception as err:
            _LOGGER.error("signed_device_command %s error: %s", action, err)
            return False

    async def post_cloud_routable_message(
        self, signed_bytes: bytes, *, fleet_base: str, fleet_token: str, site_id: int,
        before_send: Callable[[], None] | None = None,
    ) -> tuple[int | None, str]:
        """Relay one signed mutation through Fleet ``device_command``.

        Used by the cloud dispatch route and its diagnostic. It goes through the
        same site control fence as the off-grid relay, so another owner or a
        pending recovery refuses it before anything is sent. ``before_send``
        is the caller's final fence; by default the signature expiry is checked.
        """
        import aiohttp

        url = f"{fleet_base}/api/1/energy_sites/{site_id}/device_command"
        headers = {"Authorization": f"Bearer {fleet_token}", "Content-Type": "application/json"}
        payload = device_command_body(fleet_base, self._din, signed_bytes)
        async with aiohttp.ClientSession() as sess:
            control_session = getattr(self, "_control_session", None)
            if control_session is not None:
                sess = control_session(sess, before_send=before_send or (
                    lambda: self._transport.check_signed_expiry(signed_bytes)))
            elif before_send is not None:
                before_send()
            async with sess.post(url, json=payload, headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=35)) as resp:
                return resp.status, await resp.text()

    async def fetch_device_controller_json(self) -> dict | None:
        """Fetch Tesla BMS JSON via signed DeviceControllerQuery + Fleet API relay.

        Builds a signed RoutableMessage wrapping the DeviceControllerQuery envelope,
        posts it to the Fleet API device_command endpoint, and returns the decoded
        JSON payload from the gateway response. Returns None on any failure.
        """
        if not (self._fleet_api_base and self._fleet_api_token and self._energy_site_id):
            return None
        if not (self._transport and self._din):
            return None

        import base64
        import aiohttp

        from .fleet_api_bms import (
            build_device_controller_query_envelope,
            parse_device_controller_response,
        )

        try:
            envelope = build_device_controller_query_envelope(self._din)
            # Use 300 s TTL to absorb Cloudflare → Tesla → Gateway round-trip latency.
            signed = self._transport.build_signed_bytes(
                envelope, self._din, ttl_seconds=300
            )
        except Exception as err:
            _LOGGER.error("fetch_device_controller_json: failed to build signed bytes: %s", err)
            return None

        url = (
            f"{self._fleet_api_base}/api/1/energy_sites/"
            f"{self._energy_site_id}/device_command"
        )
        headers = {
            "Authorization": f"Bearer {self._fleet_api_token}",
            "Content-Type": "application/json",
        }
        payload = device_command_body(self._fleet_api_base, self._din, signed)

        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=35),
                ) as resp:
                    if resp.status != 200:
                        body_text = await resp.text()
                        _LOGGER.warning(
                            "fetch_device_controller_json: HTTP %d — %s",
                            resp.status, body_text[:400],
                        )
                        return None
                    body = await resp.json()
        except Exception as err:
            _LOGGER.error("fetch_device_controller_json: request error: %s", err)
            return None

        envelope_b64 = (body.get("response") or {}).get("message_envelope_as_bytes")
        if not envelope_b64:
            _LOGGER.warning(
                "fetch_device_controller_json: no message_envelope_as_bytes in response: %s",
                str(body)[:400],
            )
            return None

        try:
            result = parse_device_controller_response(base64.b64decode(envelope_b64))
            if result is None:
                _LOGGER.warning("fetch_device_controller_json: failed to extract text from envelope")
            return result
        except Exception as err:
            _LOGGER.warning("fetch_device_controller_json: decode error: %s", err)
            return None

    async def verify_paired(self) -> bool:
        """Best-effort check that the RSA key is still accepted.

        Sends a trivial TEDAPI read; if the gateway replies with
        MESSAGEFAULT_ERROR_UNKNOWN_KEY_ID the transport raises
        ``PowerwallSignatureError`` which we surface as "not paired".
        """
        try:
            config = await self._transport.read_config(self._din)
        except PowerwallLocalError:
            return False
        return config is not None


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _dcq_grid_status(islanding: Any) -> str | None:
    """Report terminal connection state from contactor and health readback.

    customerIslandMode is a requested policy, not contactor position: a healthy
    connected gateway reports BACKUP too. Utility gridOK alone is also not proof
    of connection, since intentional islanding can leave the utility healthy.
    """
    if not isinstance(islanding, dict):
        return None
    closed = islanding.get("contactorClosed")
    grid_ok = islanding.get("gridOK")
    microgrid_ok = islanding.get("microGridOK")
    if not isinstance(closed, bool) or not isinstance(grid_ok, bool):
        return None
    if microgrid_ok is not True:
        return None
    if closed:
        return "SystemGridConnected" if grid_ok else None
    return "SystemIslandedActive"


def _snapshot_from_dcq(
    dcq: dict[str, Any],
    cfg: dict[str, Any] | None,
) -> PowerwallSnapshot:
    """Map a DeviceControllerQuery JSON + config.json into a PowerwallSnapshot.

    DCQ shape (see ``fleet_api_bms.DEVICE_CONTROLLER_QUERY``):
      control.meterAggregates: [{location: "site"|"battery"|"solar"|"load",
                                 realPowerW: float}, ...]
      control.systemStatus.{nominalFullPackEnergyWh, nominalEnergyRemainingWh}
      control.islanding.{customerIslandMode, contactorClosed, microGridOK,
                         gridOK, disableReasons}
      control.alerts.active: [str, ...]
      control.batteryBlocks: [{din, disableReasons}, ...]
      control.siteShutdown.{isShutDown, reasons}
    """
    control = dcq.get("control") or {}

    # Per-location power readings (watts).
    meters = {}
    for m in control.get("meterAggregates") or []:
        if not isinstance(m, dict) or not m.get("location"):
            continue
        meters[str(m["location"]).strip().lower()] = m

    def _watts(location: str) -> float | None:
        m = meters.get(location.strip().lower())
        if not isinstance(m, dict):
            return None
        return _float_or_none(m.get("realPowerW"))

    # SOC % from energy ratios. Either field missing → leave SOC None.
    # The Powerwall protects a 5% low-SOE reserve for cell health and won't
    # discharge past it. The Tesla app and Tesla cloud apps both report
    # operational SOC scaled across the usable 5–100% range; report the
    # same so PowerSync's reading matches the Tesla app exactly.
    sys_status = control.get("systemStatus") or {}
    full_wh = _float_or_none(sys_status.get("nominalFullPackEnergyWh"))
    rem_wh = _float_or_none(sys_status.get("nominalEnergyRemainingWh"))
    if full_wh and full_wh > 0 and rem_wh is not None:
        soc_pct = normalize_local_soc_percent((rem_wh / full_wh) * 100.0)
    else:
        soc_pct = None

    grid_status = _dcq_grid_status(control.get("islanding"))

    # Operation mode + backup reserve from config.json (RSA-read, same
    # transport, fired in parallel).
    site_info = (cfg or {}).get("site_info") or {}
    # default_real_mode lives at the TOP LEVEL of config.json (confirmed by the
    # write path in __init__.py::handle_set_operation_mode, which writes and
    # reads it back undotted). Some gateways may also mirror it under
    # site_info, so keep that as a fallback.
    operation_mode = (cfg or {}).get("default_real_mode") or (
        site_info.get("default_real_mode") if isinstance(site_info, dict) else None
    )
    # Raw config reserve includes a device-specific hidden reserve. There is no
    # authoritative conversion in this response; don't publish a guessed target.
    # The raw value remains in snapshot.raw["config"] for diagnostics.
    backup_reserve_percent = None
    permission = native_grid_charging_reading(cfg)
    disallow_grid_charging = permission.disallowed
    grid_charging_enabled = (
        not disallow_grid_charging
        if isinstance(disallow_grid_charging, bool)
        else None
    )
    grid_export_rule = (
        site_info.get("customer_preferred_export_rule")
        if isinstance(site_info, dict)
        else None
    )
    if grid_export_rule not in ("battery_ok", "pv_only", "never"):
        grid_export_rule = None

    # Alerts: DCQ flat list of names; coerce to dict shape consumers expect.
    alerts_active = control.get("alerts", {}).get("active") if isinstance(control.get("alerts"), dict) else None
    alerts: list[dict[str, Any]] | None = None
    if isinstance(alerts_active, list):
        alerts = [
            {"name": a} if isinstance(a, str) else a
            for a in alerts_active
            if isinstance(a, (str, dict))
        ]

    # Battery blocks — DCQ exposes per-pack DINs and disable reasons; SOC
    # data is via dedicated BMS path (`fetch_device_controller_json`) which
    # returns the richer cloud-relay payload. The local snapshot keeps the
    # raw block list for downstream consumers that just need a count.
    blocks_raw = control.get("batteryBlocks")
    battery_blocks = (
        [b for b in blocks_raw if isinstance(b, dict)]
        if isinstance(blocks_raw, list)
        else None
    )
    pw_count = len(battery_blocks) if battery_blocks else None

    # Shutting down the power electronics does not prove the grid contactor
    # opened. Both status surfaces must follow the same physical readback.
    system_island_state = grid_status

    return PowerwallSnapshot(
        soc=soc_pct,
        solar_w=_watts("solar"),
        battery_w=_watts("battery"),
        grid_w=_watts("site"),
        load_w=_watts("load"),
        grid_status=grid_status,
        operation_mode=operation_mode,
        backup_reserve_percent=backup_reserve_percent,
        raw={"dcq": dcq, "config": cfg},
        grid_charging_enabled=grid_charging_enabled,
        grid_charging_permission_source=permission.source,
        grid_export_rule=grid_export_rule,
        system_island_state=system_island_state,
        pw_count=pw_count,
        total_pack_full_wh=full_wh,
        total_pack_remaining_wh=rem_wh,
        battery_blocks=battery_blocks,
        alerts=alerts,
    )
