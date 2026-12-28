"""Async TEDAPI v1r signed transport for Powerwall 3.

Wraps outgoing protobuf messages in a ``RoutableMessage`` with an RSA-PKCS1v15
+ SHA-512 signature over a TLV-encoded payload, then POSTs to the gateway's
``/tedapi/v1r`` endpoint. The private key must have been pre-registered with
Tesla Fleet API (see ``pairing.py``); the matching public key is embedded in
every request as the signer identity.

Ported from jasonacox/pypowerwall's ``tedapi_v1r.py`` (requests -> aiohttp,
file-based key loading -> in-memory PEM). The TLV encoding and signing scheme
are unchanged; the gateway verifies both byte-for-byte.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import ipaddress
import json
import logging
import math
import re
import ssl
import struct
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .dispatch_timing import measure_renewal_step
from .energy_device import (
    authorization_types_pb2,
    device_pb2,
    filestore_api_pb2,
    signed_message_pb2,
    system_info_compat_pb2,
    transport_pb2,
)

from .exceptions import (
    PowerwallCommandExpired,
    PowerwallLocalError,
    PowerwallSignatureError,
    PowerwallUnreachableError,
    PowerwallWriteRejected,
)
from ..powerwall_host import normalize_powerwall_gateway_host

_LOGGER = logging.getLogger(__name__)

_SIGNATURE_TYPE_RSA = 7
_DOMAIN_ENERGY_DEVICE = 7
_TAG_END = 0xFF
_SIGNATURE_TTL_SECONDS = 12
# Typed gateway refusal of the latest battery dispatch request in this task.
_LAST_DISPATCH_REFUSAL: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "powerwall_last_dispatch_refusal", default=None)
# google.rpc PERMISSION_DENIED: "authorized client: operation 1770 not granted".
_PERMISSION_DENIED = 7
# Fleet relay answers that mean the command never reached the gateway.
# 402 is Teslemetry's "out of credits".
_RELAY_REJECTED_STATUSES = frozenset({400, 401, 402, 403, 404, 422})


def manual_backup_matches_window(snapshot, end_ts, fingerprint=None):
    """Only a valid native window ending at our immutable deadline is ours."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("manual_backup"), dict):
        return None
    event = snapshot["manual_backup"]
    start, seconds = event.get("start_time"), event.get("duration_seconds")
    if type(start) is not int or type(seconds) is not int or seconds <= 0:
        return None
    if fingerprint is not None and any(event.get(key) != fingerprint.get(key) for key in ("start_time", "duration_seconds", "priority")):
        return False
    priority = event.get("priority")
    return start + seconds == math.floor(end_ts) and (priority is None or priority == (1 << 64) - 1)


def manual_backup_is_absent(snapshot: Any) -> bool:
    """Accept only an explicit absence from a typed native backup-events read.

    Other scheduled backup events are distinct from the manual event. A
    present manual event remains present even if it is inactive or future.
    """
    return (type(snapshot) is dict and "manual_backup" in snapshot
            and snapshot["manual_backup"] is None
            and type(snapshot.get("backup_events")) is list)


def backup_window_available(snapshot, start, end):
    """Refuse unknown or active manual windows and overlapping scheduled events."""
    if not isinstance(snapshot, dict) or "manual_backup" not in snapshot or not isinstance(snapshot.get("backup_events"), list):
        return False
    manual = snapshot["manual_backup"]
    if manual is not None:
        if not isinstance(manual, dict):
            return False
        begins, duration = manual.get("start_time"), manual.get("duration_seconds")
        if type(begins) is not int or begins <= 0 or type(duration) is not int or duration <= 0 or begins + duration > start:
            return False
    for event in snapshot["backup_events"]:
        if not isinstance(event, dict):
            return False
        begins, duration = event.get("start_time"), event.get("duration_seconds")
        if type(begins) is not int or type(duration) is not int or duration <= 0:
            return False
        if begins < end and begins + duration > start:
            return False
    return True


# Status codes that mean the gateway did not apply a settings update: invalid
# argument, not found, already exists, permission denied, failed precondition,
# aborted, out of range, unimplemented and unauthenticated.
_CONFIG_WRITE_REJECTED_CODES = frozenset({3, 5, 6, 7, 9, 10, 11, 12, 16})


def _mutation_label(envelope_bytes: bytes) -> str | None:
    """Exempt proven read envelopes; unknown wire messages are mutations.

    Strict wire fields prevent protobuf's unknown/duplicate-field tolerance
    from disguising a write as one recognized read request.
    """
    from .calibration_delay import _strict_fields
    from .fleet_api_bms import build_device_controller_query_envelope, build_pw3_components_query_envelope
    try:
        fields = _strict_fields(envelope_bytes)
        payload_fields = set(fields) - {1, 2, 3}
        if len(payload_fields) != 1:
            return "mutation"
        payload_number = next(iter(payload_fields))
        if fields[payload_number][0] != 2:
            return "mutation"
        payload = fields[payload_number][1]
        if payload_number == 16:
            for build in (build_device_controller_query_envelope, build_pw3_components_query_envelope):
                if payload == _strict_fields(build(""))[16][1]:
                    return None
            return "mutation"
        envelope = transport_pb2.MessageEnvelope()
        envelope.ParseFromString(envelope_bytes)
        descriptor = envelope.DESCRIPTOR.fields_by_number.get(payload_number)
        reads = {
            "filestore": {"read_file_request"},
            "common": {"get_system_info_request", "get_networking_status_request", "check_internet_request"},
            "authorization": {"list_authorized_clients_request", "get_signed_commands_public_key_request"},
            "teg": {"get_backup_events_request", "get_delay_battery_calibration_status_request"},
        }
        if descriptor is None or descriptor.name not in reads:
            return "mutation"
        message = getattr(envelope, descriptor.name)
        child_fields = _strict_fields(payload)
        present = message.ListFields()
        if len(present) == 1:
            field, _ = present[0]
            if field.name in reads[descriptor.name] and set(child_fields) == {field.number}:
                return None
            if descriptor.name == "filestore" and field.name == "update_file_request":
                return "config"
            if descriptor.name == "teg" and field.name == "dispatch_battery_power_request":
                return "dispatch"
    except (ValueError, TypeError, KeyError):
        pass
    except Exception:
        # Malformed or future protocol payloads must not bypass serialization.
        pass
    return "mutation"


def _enum_suffix(enum_type: Any, value: int, prefix: str) -> str:
    """Return a stable short enum name for local API payloads."""
    try:
        name = enum_type.Name(value)
    except ValueError:
        return str(value)
    return name.removeprefix(prefix)


def _protobuf_text(value: Any) -> str | None:
    """Read text from either a scalar or a legacy protobuf wrapper."""
    if isinstance(value, str):
        return value or None
    wrapped = getattr(value, "value", None)
    return wrapped if isinstance(wrapped, str) and wrapped else None


def _ipv4(value: int) -> str | None:
    """Render Tesla's fixed32 IPv4 value without leaking raw binary data."""
    if not value:
        return None
    try:
        return str(ipaddress.IPv4Address(value))
    except ipaddress.AddressValueError:
        return None


def _network_interface_payload(interface: Any) -> dict[str, Any]:
    """Return the useful, credential-free subset of a network interface."""
    connectivity = interface.connectivity_status
    rssi = connectivity.rssi
    ipv4 = interface.ipv4_config
    return {
        "enabled": bool(interface.enabled),
        "active_route": bool(interface.active_route),
        "ipv4": {
            "dhcp_enabled": bool(ipv4.dhcp_enabled),
            "address": _ipv4(ipv4.address),
            "subnet_mask": _ipv4(ipv4.subnet_mask),
            "gateway": _ipv4(ipv4.gateway),
            "dns": [address for value in ipv4.dns if (address := _ipv4(value))],
        },
        "connectivity": {
            "physical": bool(connectivity.connected_physical),
            "internet": bool(connectivity.connected_internet),
            "tesla": bool(connectivity.connected_tesla),
            "rssi_dbm": rssi.value if connectivity.HasField("rssi") else None,
            "signal_strength_percent": (
                rssi.signal_strength_percent.value
                if connectivity.HasField("rssi")
                and rssi.HasField("signal_strength_percent")
                else None
            ),
            "snr_db": (
                connectivity.snr.value if connectivity.HasField("snr") else None
            ),
        },
    }


def _build_insecure_ssl_context() -> ssl.SSLContext:
    """Build an SSL context that accepts the gateway's self-signed cert.

    The gateway ships with a Tesla-issued self-signed cert tied to its DIN.
    There's no way to pre-trust it without shipping Tesla's CA bundle, so we
    disable verification on this specific connector. All sensitive auth
    happens inside the TLS session via RSA signatures, not cert pinning.

    Blocking — ``ssl.create_default_context()`` calls ``load_default_certs()``
    which reads from disk. Callers must invoke this via
    ``hass.async_add_executor_job`` to avoid blocking the HA event loop.
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# Module-level cache — context construction is expensive and the resulting
# object is safe to share across sessions (no per-request state). Built
# lazily on first use, always off the event loop.
_SSL_CONTEXT: ssl.SSLContext | None = None


async def get_insecure_ssl_context(hass: Any | None = None) -> ssl.SSLContext:
    """Return a cached insecure SSL context, building it off-loop on first use.

    When called with a HomeAssistant instance the build runs via
    ``async_add_executor_job`` so it doesn't trip HA's "blocking call in
    the event loop" detector. When called without hass (eg from tests)
    falls back to a sync build.
    """
    global _SSL_CONTEXT
    if _SSL_CONTEXT is not None:
        return _SSL_CONTEXT
    if hass is not None:
        _SSL_CONTEXT = await hass.async_add_executor_job(_build_insecure_ssl_context)
    else:
        _SSL_CONTEXT = _build_insecure_ssl_context()
    return _SSL_CONTEXT


def _insecure_ssl_context() -> ssl.SSLContext:
    """Sync helper retained for non-async call sites (client init).

    Prefer ``get_insecure_ssl_context(hass)`` when possible — this path
    will still trip the blocking-call detector on the event loop. The
    module-level cache means at most one expensive build per HA process.
    """
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        _SSL_CONTEXT = _build_insecure_ssl_context()
    return _SSL_CONTEXT


@dataclass
class TEDAPIResponse:
    """Parsed result from a v1r POST."""

    ok: bool
    inner_bytes: bytes | None
    fault_name: str | None = None
    http_status: int | None = None


class TEDAPIv1rTransport:
    """Async RSA-signed transport to ``/tedapi/v1r``."""

    def __init__(
        self,
        host: str,
        private_key_pem: bytes,
        *,
        din: str | None = None,
        timeout: float = 8.0,
    ) -> None:
        self._host = normalize_powerwall_gateway_host(host)
        # Bound the socket connect explicitly (not just the request total): a
        # connect to an unreachable gateway otherwise runs to the OS TCP timeout
        # (~100s) rather than the intended budget.
        self._timeout = aiohttp.ClientTimeout(
            total=timeout,
            connect=min(5.0, timeout),
            sock_connect=min(5.0, timeout),
        )

        try:
            self._private_key: rsa.RSAPrivateKey = serialization.load_pem_private_key(
                private_key_pem, password=None
            )
        except Exception as err:
            raise PowerwallLocalError(f"Invalid RSA private key: {err}") from err

        self._public_key_der = self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.PKCS1,
        )
        self._ssl = _insecure_ssl_context()
        # DIN is supplied by the caller from cloud pairing — no Bearer-authed
        # /tedapi/din fetch path remains.
        self._din: str | None = din
        # Optimiser subscribers only: a CloudDispatchRelay that sends battery
        # dispatch through Tesla's cloud when the gateway refuses it locally.
        self.cloud_relay: Any = None

    @property
    def din(self) -> str | None:
        return self._din

    @property
    def dispatch_route(self) -> str:
        """"cloud" while battery dispatch is relayed by Tesla's cloud, else "local"."""
        relay = getattr(self, "cloud_relay", None)
        return "cloud" if relay is not None and relay.active() else "local"

    @property
    def dispatch_signature_ttl_seconds(self) -> int:
        """How long after signing the gateway may still accept a dispatch.

        Whenever the cloud route could be used, a local refusal can be
        followed by a cloud send in the same request, so assume the longer one.
        """
        relay = getattr(self, "cloud_relay", None)
        if relay is not None and relay.available():
            from .cloud_dispatch import CLOUD_SIGNATURE_TTL_SECONDS
            return CLOUD_SIGNATURE_TTL_SECONDS
        return _SIGNATURE_TTL_SECONDS

    async def _session(self) -> aiohttp.ClientSession:
        # Fresh session per call keeps connection pooling scoped to the
        # caller; TEDAPI polling is low rate and the handshake is cheap.
        connector = aiohttp.TCPConnector(ssl=self._ssl, limit=4)
        return aiohttp.ClientSession(connector=connector, timeout=self._timeout)

    @staticmethod
    def _tlv(tag: int, value: bytes) -> bytes:
        return bytes([tag, len(value)]) + value

    def _build_tlv_payload(
        self, din: str, expires_at: int, inner_bytes: bytes
    ) -> bytes:
        return b"".join(
            [
                self._tlv(0, bytes([_SIGNATURE_TYPE_RSA])),  # TAG_SIGNATURE_TYPE
                self._tlv(1, bytes([_DOMAIN_ENERGY_DEVICE])),  # TAG_DOMAIN
                self._tlv(2, din.encode()),  # TAG_PERSONALIZATION
                self._tlv(4, struct.pack(">I", expires_at)),  # TAG_EXPIRES_AT
                bytes([_TAG_END]),
                inner_bytes,
            ]
        )

    def _sign(self, payload: bytes) -> bytes:
        return self._private_key.sign(
            data=payload,
            padding=padding.PKCS1v15(),
            algorithm=hashes.SHA512(),
        )

    async def post_v1r(self, envelope_bytes: bytes, din: str, *, before_send: Callable[[], None] | None = None,
                       before_submit: Callable[[int], Awaitable[None]] | None = None,
                       offload_signing: bool = False) -> TEDAPIResponse:
        """Wrap an envelope in a signed ``RoutableMessage`` and POST it."""
        routable = signed_message_pb2.RoutableMessage()
        routable.to_destination.domain = signed_message_pb2.DOMAIN_ENERGY_DEVICE
        routable.protobuf_message_as_bytes = envelope_bytes
        routable.uuid = str(uuid.uuid4()).encode()

        expires_at = math.ceil(time.time()) + _SIGNATURE_TTL_SECONDS
        tlv = self._build_tlv_payload(
            din, expires_at, routable.protobuf_message_as_bytes
        )
        with measure_renewal_step("signing"):
            if offload_signing:
                signature = await asyncio.to_thread(self._sign, tlv)
            else:
                signature = self._sign(tlv)

        routable.signature_data.signer_identity.public_key = self._public_key_der
        routable.signature_data.rsa_data.expires_at = expires_at
        routable.signature_data.rsa_data.signature = signature

        url = f"https://{self._host}/tedapi/v1r"
        payload = routable.SerializeToString()
        headers = {"Content-Type": "application/octet-stream"}

        _LOGGER.debug(
            "v1r POST to %s with DIN=%s, envelope=%d bytes",
            url, din, len(payload),
        )
        async def prepare():
            # Persist the actual signed acceptance deadline while serialized,
            # then repeat all final fences. No network submission precedes it.
            if before_submit is not None:
                await before_submit(expires_at)
            check_submission(include_before_send=False)

        def check_submission(*, include_before_send=True):
            if time.time() >= expires_at:
                raise PowerwallCommandExpired("Signed command expired before submission")
            current = getattr(self, "_control_current", None)
            if label is not None and current is not None and current() is not True:
                raise PowerwallLocalError("Powerwall pairing or setup generation changed")
            if include_before_send and before_send is not None:
                before_send()

        async def send():
            async with await self._session() as sess:
                if site is not None and label is not None:
                    site.current_fence()()
                check_submission()
                async with sess.post(url, data=payload, headers=headers) as resp:
                    http_status = resp.status
                    if http_status != 200:
                        body_text = await resp.text()
                        _LOGGER.warning(
                            "v1r POST non-200: %s — %s", http_status, body_text[:300]
                        )
                        return TEDAPIResponse(False, None, http_status=http_status)
                    return await resp.read()

        try:
            label = _mutation_label(envelope_bytes)
            site = getattr(self, "_site_control", None)
            if label is not None and site is not None:
                raw = await site.run_write(f"local_{label}", send, prepare=prepare,
                    is_current=getattr(self, "_control_current", None),
                    identity=getattr(self, "_control_identity", None),
                    entry_id=getattr(self, "_control_entry_id", None))
            else:
                # Unbound test/standalone transports retain their existing API;
                # production clients are bound by the single views factory.
                await prepare()
                raw = await send()
            if isinstance(raw, TEDAPIResponse):
                return raw
        except asyncio.TimeoutError as err:
            raise PowerwallUnreachableError(
                f"Timed out connecting to Powerwall gateway at {self._host}"
            ) from err
        except aiohttp.ClientError as err:
            raise PowerwallUnreachableError(str(err)) from err

        resp_msg = signed_message_pb2.RoutableMessage()
        try:
            resp_msg.ParseFromString(raw)
        except Exception as err:
            raise PowerwallLocalError(f"Malformed v1r response: {err}") from err

        fault = resp_msg.signed_message_status.message_fault
        if fault != signed_message_pb2.MESSAGEFAULT_ERROR_NONE:
            fault_name = signed_message_pb2.MessageFault_E.Name(fault)
            _LOGGER.warning("v1r response fault: %s (code %s)", fault_name, fault)
            if fault in (
                signed_message_pb2.MESSAGEFAULT_ERROR_UNKNOWN_KEY_ID,
                signed_message_pb2.MESSAGEFAULT_ERROR_INACTIVE_KEY,
            ):
                raise PowerwallSignatureError(
                    f"Gateway rejected our RSA key ({fault_name}) — re-pairing required"
                )
            return TEDAPIResponse(False, None, fault_name=fault_name)

        inner = resp_msg.protobuf_message_as_bytes
        return TEDAPIResponse(True, inner if inner else None)

    @staticmethod
    def check_signed_expiry(payload: bytes) -> None:
        """Recheck a cloud-relayed signature after waiting for the site gate."""
        message = signed_message_pb2.RoutableMessage()
        message.ParseFromString(payload)
        if time.time() >= message.signature_data.rsa_data.expires_at:
            raise PowerwallLocalError("Signed command expired before submission")

    def build_signed_bytes(
        self, envelope_bytes: bytes, din: str, *, ttl_seconds: int | None = None
    ) -> bytes:
        """Build a signed ``RoutableMessage`` and return the raw bytes.

        Same signing as ``post_v1r`` but returns the serialized protobuf
        instead of posting locally. The caller can base64-encode these
        bytes and send them through the cloud ``device_command`` endpoint
        as ``energy_device_message``.

        ``ttl_seconds`` overrides the default 12 s TTL. Use 300 for cloud
        relay calls where gateway round-trip latency is higher.
        """
        routable = signed_message_pb2.RoutableMessage()
        routable.to_destination.domain = signed_message_pb2.DOMAIN_ENERGY_DEVICE
        routable.protobuf_message_as_bytes = envelope_bytes
        routable.uuid = str(uuid.uuid4()).encode()

        expires_at = math.ceil(time.time()) + (ttl_seconds if ttl_seconds is not None else _SIGNATURE_TTL_SECONDS)
        tlv = self._build_tlv_payload(
            din, expires_at, routable.protobuf_message_as_bytes
        )
        signature = self._sign(tlv)

        routable.signature_data.signer_identity.public_key = self._public_key_der
        routable.signature_data.rsa_data.expires_at = expires_at
        routable.signature_data.rsa_data.signature = signature

        return routable.SerializeToString()

    def build_signed_raw_command(self, din: str, raw_bytes: bytes) -> bytes:
        """Wrap arbitrary raw bytes in a signed RoutableMessage.

        Used when the command protobuf format is different from the
        TEGMessages schema (e.g. the captured device_command protobufs
        from the Tesla app).
        """
        return self.build_signed_bytes(raw_bytes, din)

    def build_signed_trigger_islanding(self, din: str) -> bytes:
        """Build a signed ``triggerIslandingBlackStartRequest`` for cloud relay.

        This is the actual contactor-open command. ``setIslandModeRequest``
        sets the mode preference; this command physically opens the grid
        contactor.
        """
        from . import tesla_local_pb2 as tp

        env = tp.MessageEnvelope()
        env.deliveryChannel = 2  # HERMES_COMMAND
        env.sender.authorizedClient = 1  # CUSTOMER_MOBILE_APP
        env.recipient.din = din
        env.teg.triggerIslandingBlackStartRequest.SetInParent()

        return self.build_signed_bytes(env.SerializeToString(), din)

    def build_signed_island_mode(
        self, din: str, *, off_grid: bool, mode_override: int | None = None,
    ) -> bytes:
        """Build a signed island-mode ``RoutableMessage`` for cloud relay.

        Returns base64-ready bytes that can be sent as
        ``routable_message`` in a ``device_command`` call.

        Both PW2 and PW3: mode=6 off-grid, mode=1 reconnect.
        force=True is required for off-grid (without it the gateway
        acknowledges but does not physically open the contactor).
        Use mode_override to specify explicitly.
        """
        from . import tesla_local_pb2 as tp

        mode = mode_override if mode_override is not None else (6 if off_grid else 1)
        env = tp.MessageEnvelope()
        env.deliveryChannel = 2  # HERMES_COMMAND for cloud relay
        env.sender.authorizedClient = 1  # CUSTOMER_MOBILE_APP
        env.recipient.din = din
        env.teg.setIslandModeRequest.mode = mode
        env.teg.setIslandModeRequest.force = off_grid  # force=True for off-grid

        return self.build_signed_bytes(env.SerializeToString(), din)

    async def read_config(self, din: str, *, with_hash=False, strict_json=False) -> dict[str, Any] | None:
        """Read ``config.json`` from the gateway via FileStore readFileRequest."""
        envelope = transport_pb2.MessageEnvelope()
        envelope.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        envelope.sender.authorized_client = 1
        envelope.recipient.din = din
        req = envelope.filestore.read_file_request
        req.domain = filestore_api_pb2.FILE_STORE_API_DOMAIN_CONFIG_JSON
        req.name = "config.json"

        resp = await self.post_v1r(envelope.SerializeToString(), din)
        if not resp.ok or not resp.inner_bytes:
            return None
        try:
            env = transport_pb2.MessageEnvelope()
            env.ParseFromString(resp.inner_bytes)
            if env.HasField("filestore") and env.filestore.WhichOneof("message") == "read_file_response":
                blob = env.filestore.read_file_response.file.blob
                if strict_json:
                    from .native_site_limits import parse_config_json
                    config = parse_config_json(blob.decode("utf-8"))
                else:
                    config = json.loads(blob.decode("utf-8"))
                if with_hash and isinstance(config, dict):
                    return {"config": config, "hash": env.filestore.read_file_response.hash.hex()}
                return config if isinstance(config, dict) else None
        except Exception as err:
            _LOGGER.debug("read_config parse error: %s", err)
        return None

    async def write_config(self, din: str, updates: dict[str, Any], *, before_write: Callable[[], None] | None = None,
                           validate_config: Callable[[dict[str, Any]], bool] | None = None,
                           before_submit: Callable[[int], Awaitable[None]] | None = None,
                           validate_document=None, strict_json=False,
                           raise_rejected: bool = False) -> bool:
        """Serialize the full config read/merge/write across one physical site.

        With ``raise_rejected``, a gateway error that proves this update was
        not applied raises ``PowerwallWriteRejected`` instead of returning
        ``False``, so its caller can retire the pending submission.
        """
        rejected: list[int] = []
        async def transaction():
            return await self._write_config(din, updates, before_write=before_write,
                                           validate_config=validate_config, before_submit=before_submit,
                                           **({"validate_document": validate_document} if validate_document is not None else {}),
                                           **({"strict_json": True} if strict_json else {}),
                                           **({"rejected": rejected} if raise_rejected else {}))
        site = getattr(self, "_site_control", None)
        if site is not None:
            result = await site.run_write("local_config_transaction", transaction,
                                          is_current=getattr(self, "_control_current", None),
                                          identity=getattr(self, "_control_identity", None),
                                          entry_id=getattr(self, "_control_entry_id", None))
        else:
            result = await transaction()
        # Raised after the site receipt settles: a refusal is a known result.
        if rejected:
            raise PowerwallWriteRejected(f"Gateway error {rejected[0]}")
        return result

    async def _write_config(self, din: str, updates: dict[str, Any], *, before_write: Callable[[], None] | None = None,
                            validate_config: Callable[[dict[str, Any]], bool] | None = None,
                            before_submit: Callable[[int], Awaitable[None]] | None = None,
                            validate_document=None, strict_json=False,
                            rejected: list[int] | None = None) -> bool:
        """Read-modify-write ``config.json`` via FileStore updateFileRequest.

        ``updates`` keys use dotted paths, eg ``site_info.default_real_mode``.
        The gateway response determines whether the write was acknowledged.
        """
        read_env = transport_pb2.MessageEnvelope()
        read_env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        read_env.sender.authorized_client = 1
        read_env.recipient.din = din
        r = read_env.filestore.read_file_request
        r.domain = filestore_api_pb2.FILE_STORE_API_DOMAIN_CONFIG_JSON
        r.name = "config.json"

        read_resp = await self.post_v1r(read_env.SerializeToString(), din)
        if not read_resp.ok or not read_resp.inner_bytes:
            return False

        try:
            env = transport_pb2.MessageEnvelope()
            env.ParseFromString(read_resp.inner_bytes)
            if not env.HasField("filestore") or env.filestore.WhichOneof("message") != "read_file_response":
                return False
            blob = env.filestore.read_file_response.file.blob
            config_hash = env.filestore.read_file_response.hash
            if strict_json:
                from .native_site_limits import parse_config_json
                config = parse_config_json(blob.decode("utf-8"))
            else:
                config = json.loads(blob.decode("utf-8"))
        except Exception as err:
            _LOGGER.error("write_config read-phase parse error: %s", err)
            return False

        if not isinstance(config, dict) or not isinstance(config.get("site_info", {}), dict):
            return False
        if validate_config is not None and validate_config(config) is not True:
            return False
        if validate_document is not None and validate_document(config, config_hash) is not True:
            return False

        for dotted, value in updates.items():
            keys = dotted.split(".")
            node = config
            for k in keys[:-1]:
                if k not in node or not isinstance(node[k], dict):
                    node[k] = {}
                node = node[k]
            node[keys[-1]] = value

        w_env = transport_pb2.MessageEnvelope()
        w_env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        w_env.sender.authorized_client = 1
        w_env.recipient.din = din
        update_req = w_env.filestore.update_file_request
        update_req.domain = filestore_api_pb2.FILE_STORE_API_DOMAIN_CONFIG_JSON
        update_req.file.name = "config.json"
        update_req.file.blob = json.dumps(config).encode("utf-8")
        update_req.hash = config_hash

        write_resp = await self.post_v1r(w_env.SerializeToString(), din,
            **({"before_send": before_write} if before_write is not None else {}),
            **({"before_submit": before_submit} if before_submit is not None else {}))
        # Preserve explicit routing/validation rejection. Timeout, internal
        # faults and malformed/empty replies still have an unknown outcome.
        if write_resp.fault_name in {
            "MESSAGEFAULT_ERROR_BUSY", "MESSAGEFAULT_ERROR_INVALID_SIGNATURE",
            "MESSAGEFAULT_ERROR_INVALID_TOKEN_OR_COUNTER", "MESSAGEFAULT_ERROR_INSUFFICIENT_PRIVILEGES",
            "MESSAGEFAULT_ERROR_INVALID_DOMAINS", "MESSAGEFAULT_ERROR_INVALID_COMMAND",
            "MESSAGEFAULT_ERROR_DECODING", "MESSAGEFAULT_ERROR_WRONG_PERSONALIZATION",
            "MESSAGEFAULT_ERROR_BAD_PARAMETER", "MESSAGEFAULT_ERROR_KEYCHAIN_IS_FULL",
            "MESSAGEFAULT_ERROR_INCORRECT_EPOCH", "MESSAGEFAULT_ERROR_IV_INCORRECT_LENGTH",
            "MESSAGEFAULT_ERROR_TIME_EXPIRED", "MESSAGEFAULT_ERROR_NOT_PROVISIONED_WITH_IDENTITY",
            "MESSAGEFAULT_ERROR_COULD_NOT_HASH_METADATA", "MESSAGEFAULT_ERROR_TIME_TO_LIVE_TOO_LONG",
            "MESSAGEFAULT_ERROR_REMOTE_ACCESS_DISABLED", "MESSAGEFAULT_ERROR_REMOTE_SERVICE_REQUEST_NOT_SUPPORTED",
        }:
            raise PowerwallWriteRejected(write_resp.fault_name)
        if not write_resp.ok or not write_resp.inner_bytes:
            _LOGGER.warning(
                "Powerwall settings update reply had no result: ok=%s http=%s fault=%s",
                write_resp.ok, write_resp.http_status, write_resp.fault_name,
            )
            return False
        try:
            wenv = transport_pb2.MessageEnvelope()
            wenv.ParseFromString(write_resp.inner_bytes)
            if (wenv.HasField("filestore")
                    and wenv.filestore.WhichOneof("message") == "update_file_response"):
                return True
            status = (wenv.common.error_response.status
                      if wenv.HasField("common") and wenv.common.HasField("error_response") else None)
            code = status.code if status is not None else None
            message = (" ".join(status.message.replace(din, "[gateway]").split())[:160]
                       if status is not None else None)
            _LOGGER.warning(
                "Powerwall settings update not confirmed by gateway: envelope_fields=%s "
                "filestore_message=%s error_code=%s message=%r",
                [field.name for field, _value in wenv.ListFields()][:16],
                wenv.filestore.WhichOneof("message"), code, message,
            )
        except Exception:
            _LOGGER.warning("Powerwall settings update received a malformed gateway reply")
            return False
        # The gateway answered this exact request with an error that means it
        # was not applied (for example a changed config hash). Unknown,
        # timeout, internal and unavailable errors stay unresolved.
        if rejected is not None and code in _CONFIG_WRITE_REJECTED_CODES:
            rejected.append(code)
        return False

    async def set_island_mode(
        self,
        din: str,
        *,
        off_grid: bool,
        force: bool | None = None,
        mode_override: int | None = None,
    ) -> bool:
        """Send ``TEGAPISetIslandModeRequest`` to the gateway.

        This is the real islanding command — it physically opens or closes
        the grid contactor. Uses the ``teslapower`` proto schema (from
        pypowerwall's ``tesla_pb2.py``) because it defines
        ``setIslandModeRequest`` at field 3 in ``TEGMessages``, which this
        integration's own energy_device schema didn't include. The wire format is
        identical: same field numbers, same message layout. The gateway
        processes it the same way regardless of which proto package
        generated the bytes.

        Args:
            din: Full gateway DIN (part--serial)
            off_grid: True to island, False to reconnect
        """
        from . import tesla_local_pb2 as tp

        mode = mode_override if mode_override is not None else (6 if off_grid else 1)
        if force is None:
            force = off_grid
        env = tp.MessageEnvelope()
        env.deliveryChannel = 2  # HERMES_COMMAND, matching the Tesla app
        env.sender.authorizedClient = 1  # CUSTOMER_MOBILE_APP
        env.recipient.din = din
        env.teg.setIslandModeRequest.mode = mode
        env.teg.setIslandModeRequest.force = bool(force)

        _LOGGER.info(
            "set_island_mode: mode=%s force=%s (%s) din=%s",
            mode, force, "off_grid" if off_grid else "on_grid", din,
        )
        resp = await self.post_v1r(env.SerializeToString(), din)
        if not resp.ok or not resp.inner_bytes:
            _LOGGER.warning(
                "set_island_mode failed: ok=%s fault=%s http=%s",
                resp.ok, resp.fault_name, resp.http_status,
            )
            return False
        try:
            reply = tp.MessageEnvelope()
            reply.ParseFromString(resp.inner_bytes)
            _LOGGER.info(
                "set_island_mode: response envelope: deliveryChannel=%s "
                "has_teg=%s has_common=%s payload_case=%s raw_hex=%s",
                reply.deliveryChannel,
                reply.HasField("teg") if True else "?",
                reply.HasField("common") if True else "?",
                reply.WhichOneof("payload"),
                resp.inner_bytes[:200].hex(),
            )
            if reply.HasField("teg"):
                teg_field = reply.teg.WhichOneof("message")
                _LOGGER.info("set_island_mode: TEG oneof field = %s", teg_field)
                if teg_field == "setIslandModeResponse":
                    result = reply.teg.setIslandModeResponse.result
                    _LOGGER.info("set_island_mode response: result=%s", result)
                    # Tesla uses result=1 for success (protobuf default 0
                    # means "unset"). Accept any non-negative result as OK.
                    return result >= 0
            _LOGGER.warning(
                "set_island_mode: unexpected response payload (no setIslandModeResponse)"
            )
        except Exception as err:
            _LOGGER.warning("set_island_mode: response parse error: %s", err)
        return False

    async def trigger_islanding(self, din: str) -> bool:
        """Send ``triggerIslandingBlackStartRequest`` — the actual contactor-open command.

        ``setIslandModeRequest`` only sets the *desired* island mode preference
        but doesn't physically open the grid contactor. This command is what
        the Tesla app sends when the user taps "Go Off-Grid" — it triggers
        the full islanding transition including grid-frequency ramp-down,
        contactor open, and inverter restart in island mode.
        """
        from . import tesla_local_pb2 as tp

        env = tp.MessageEnvelope()
        env.deliveryChannel = 2  # HERMES_COMMAND
        env.sender.authorizedClient = 1
        env.recipient.din = din
        env.teg.triggerIslandingBlackStartRequest.SetInParent()

        _LOGGER.info("trigger_islanding: din=%s", din)
        resp = await self.post_v1r(env.SerializeToString(), din)
        if not resp.ok or not resp.inner_bytes:
            _LOGGER.warning(
                "trigger_islanding failed: ok=%s fault=%s http=%s",
                resp.ok, resp.fault_name, resp.http_status,
            )
            return False
        try:
            reply = tp.MessageEnvelope()
            reply.ParseFromString(resp.inner_bytes)
            _LOGGER.info(
                "trigger_islanding: response payload_case=%s raw_hex=%s",
                reply.WhichOneof("payload"),
                resp.inner_bytes[:200].hex(),
            )
            if reply.HasField("teg"):
                teg_field = reply.teg.WhichOneof("message")
                _LOGGER.info("trigger_islanding: TEG field = %s", teg_field)
                if teg_field == "triggerIslandingBlackStartResponse":
                    return True
            if reply.HasField("common"):
                _LOGGER.warning(
                    "trigger_islanding: common response (may be error): %s",
                    resp.inner_bytes[:200].hex(),
                )
        except Exception as err:
            _LOGGER.warning("trigger_islanding: response parse error: %s", err)
        return False

    async def dispatch_battery_power(
        self, din: str, power_watts: float, duration_seconds: int, *,
        before_write: Callable[[], None] | None = None,
        before_submit: Callable[[int], Awaitable[None]] | None = None,
    ) -> bool:
        """Request battery watts (positive discharge, negative charge) over LAN.

        Thanks to Scotty (cool.scotty) for identifying and testing this API.
        The typed response acknowledges the request; it is not power readback.
        """
        if isinstance(power_watts, bool) or not math.isfinite(power_watts):
            raise ValueError("power_watts must be finite")
        if type(duration_seconds) is not int or not 1 <= duration_seconds <= 86400:
            raise ValueError("duration_seconds must be an integer from 1 to 86400")
        env = self._battery_dispatch_envelope(din)
        command = env.teg.dispatch_battery_power_request.real_power
        command.power_watts = power_watts
        command.duration_seconds = duration_seconds
        return await self._send_battery_dispatch(din, env,
            **({"before_write": before_write} if before_write is not None else {}),
            **({"before_submit": before_submit} if before_submit is not None else {}))

    async def resume_battery_operation(self, din: str, *, before_write: Callable[[], None] | None = None,
                                       before_submit: Callable[[int], Awaitable[None]] | None = None) -> bool:
        """Release direct dispatch and resume the gateway's configured mode."""
        env = self._battery_dispatch_envelope(din)
        env.teg.dispatch_battery_power_request.resume_device_mode.SetInParent()
        return await self._send_battery_dispatch(din, env,
            **({"before_write": before_write} if before_write is not None else {}),
            **({"before_submit": before_submit} if before_submit is not None else {}))

    @staticmethod
    def _battery_dispatch_envelope(din: str) -> Any:
        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        return env

    async def _send_battery_dispatch(self, din: str, env: Any, *, before_write: Callable[[], None] | None = None,
                                     before_submit: Callable[[int], Awaitable[None]] | None = None) -> bool:
        request = env.teg.dispatch_battery_power_request
        is_power = request.HasField("real_power")
        operation = "power" if is_power else "resume"
        watts = request.real_power.power_watts if is_power else None
        seconds = request.real_power.duration_seconds if is_power else None
        # The typed refusal of this exact request, if the gateway sent one.
        # Task-local, so a concurrent dispatch caller cannot be misattributed.
        _LAST_DISPATCH_REFUSAL.set(None)
        relay = getattr(self, "cloud_relay", None)
        if relay is not None and relay.active():
            return await self._send_battery_dispatch_cloud(
                relay, din, env, operation, watts, seconds, is_power,
                before_write=before_write, before_submit=before_submit)
        resp = await self.post_v1r(env.SerializeToString(), din,
            **({"before_send": before_write} if before_write is not None else {}),
            **({"before_submit": before_submit} if before_submit is not None else {}))
        if not resp.ok or not resp.inner_bytes:
            _LOGGER.warning(
                "Battery dispatch %s not acknowledged: watts=%s seconds=%s ok=%s http=%s fault=%s inner=%s",
                operation, watts, seconds, resp.ok, resp.http_status,
                resp.fault_name, bool(resp.inner_bytes),
            )
            return False
        accepted = self._dispatch_reply_accepted(resp.inner_bytes, operation, watts, seconds, is_power)
        refusal = _LAST_DISPATCH_REFUSAL.get()
        if (not accepted and relay is not None and isinstance(refusal, dict)
                and refusal.get("code") == _PERMISSION_DENIED and relay.available()):
            # Firmware 27.2.0 refuses local dispatch but obeys the same signed
            # command relayed by Tesla's cloud. Remember it for later requests.
            _LOGGER.warning(
                "Gateway refused local battery dispatch as not permitted; sending it through "
                "Tesla's cloud instead")
            relay.local_refused = True
            _LAST_DISPATCH_REFUSAL.set(None)
            return await self._send_battery_dispatch_cloud(
                relay, din, env, operation, watts, seconds, is_power,
                before_write=before_write, before_submit=before_submit)
        return accepted

    async def _send_battery_dispatch_cloud(self, relay: Any, din: str, env: Any, operation: str,
                                           watts: float | None, seconds: int | None, is_power: bool, *,
                                           before_write: Callable[[], None] | None = None,
                                           before_submit: Callable[[int], Awaitable[None]] | None = None) -> bool:
        """Relay the signed dispatch through Fleet ``device_command``."""
        from .cloud_dispatch import CLOUD_SIGNATURE_TTL_SECONDS, envelope_from_reply

        # Firmware 27.2 obeys cloud dispatch only while Remote Service Access
        # is on: open a window first. Before signing, so the wait for it does
        # not eat into the dispatch signature.
        await self._ensure_remote_service(relay, din)
        signed = self.build_signed_bytes(env.SerializeToString(), din, ttl_seconds=CLOUD_SIGNATURE_TTL_SECONDS)
        expires_at = signed_message_pb2.RoutableMessage.FromString(signed).signature_data.rsa_data.expires_at
        if before_submit is not None:
            await before_submit(expires_at)

        def fence():
            self.check_signed_expiry(signed)
            if before_write is not None:
                before_write()

        try:
            status, text = await relay.send(signed, before_send=fence)
        except asyncio.TimeoutError as err:
            raise PowerwallUnreachableError("Timed out relaying battery dispatch through Tesla's cloud") from err
        except aiohttp.ClientError as err:
            raise PowerwallUnreachableError(f"Tesla cloud relay failed: {err}") from err
        inner = envelope_from_reply(status, text)
        if inner is None:
            _LOGGER.warning(
                "Battery dispatch %s through Tesla's cloud not acknowledged: watts=%s seconds=%s http=%s body=%s",
                operation, watts, seconds, status, (text or "")[:300])
            if status in _RELAY_REJECTED_STATUSES:
                # The relay refused the request before it reached the gateway
                # (for example a provider that does not pass signed commands
                # on). Pause the cloud route and report the local refusal, so
                # PowerSync uses Tariff as it would without it.
                relay.note_cloud_refused()
                _LAST_DISPATCH_REFUSAL.set({
                    "operation": operation, "code": _PERMISSION_DENIED, "route": "local",
                    "message": f"local dispatch not permitted; Tesla cloud relay refused it (HTTP {status})",
                })
            # Otherwise the gateway may have run it: an unacknowledged command
            # stays uncertain and keeps its lease bound.
            return False
        accepted = self._dispatch_reply_accepted(inner, operation, watts, seconds, is_power)
        refusal = _LAST_DISPATCH_REFUSAL.get()
        if accepted:
            relay.note_cloud_accepted()
            if not is_power:
                # The battery is handed back: close the window PowerSync opened.
                await self._close_remote_service(relay, din)
        elif isinstance(refusal, dict) and refusal.get("code") == _PERMISSION_DENIED:
            # Remote Service Access is off in the Tesla app.
            relay.note_cloud_refused(remote_access=True)
            _LAST_DISPATCH_REFUSAL.set({**refusal, "route": "cloud"})
            _LOGGER.warning(
                "Gateway refused battery dispatch through Tesla's cloud too; Remote Service Access "
                "is probably off in the Tesla app")
        return accepted

    def _remote_service_envelope(self, din: str, duration_seconds: int) -> Any:
        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        env.authorization.configure_remote_service_request.duration_seconds = duration_seconds
        return env

    @staticmethod
    def _remote_service_reply(inner_bytes: bytes | None) -> tuple[bool, float | None]:
        """(accepted, expiry epoch seconds) from a configure_remote_service reply."""
        if not inner_bytes:
            return False, None
        try:
            reply = transport_pb2.MessageEnvelope()
            reply.ParseFromString(inner_bytes)
        except Exception:  # noqa: BLE001 - a malformed reply is not an acknowledgement
            return False, None
        if not (reply.HasField("authorization") and reply.authorization.HasField(
                "configure_remote_service_response")):
            if reply.HasField("common") and reply.common.HasField("error_response"):
                status = reply.common.error_response.status
                _LOGGER.info("Remote Service Access request refused: code=%s message=%r",
                             status.code, status.message[:200])
            return False, None
        response = reply.authorization.configure_remote_service_response
        expiry = response.expiry_time.seconds if response.HasField("expiry_time") else 0
        return True, (float(expiry) if expiry > 0 else None)

    async def configure_remote_service(self, din: str, duration_seconds: int, *,
                                       relay: Any = None) -> tuple[bool, float | None]:
        """Open (or with 0, close) the gateway's Remote Service Access window.

        Signed with PowerSync's paired key, like battery dispatch. Tries the
        LAN first, then Tesla's cloud when ``relay`` is given. Returns
        (accepted, window expiry in epoch seconds if the gateway said).
        """
        if type(duration_seconds) is not int or not 0 <= duration_seconds <= 86400:
            raise ValueError("duration_seconds must be an integer from 0 to 86400")
        env = self._remote_service_envelope(din, duration_seconds)
        try:
            resp = await self.post_v1r(env.SerializeToString(), din)
            accepted, expiry = self._remote_service_reply(resp.inner_bytes if resp.ok else None)
            if accepted:
                return True, expiry
        except (PowerwallUnreachableError, PowerwallLocalError) as err:
            _LOGGER.debug("Remote Service Access request over the LAN failed: %s", err)
        if relay is None:
            return False, None
        from .cloud_dispatch import CLOUD_SIGNATURE_TTL_SECONDS, envelope_from_reply

        signed = self.build_signed_bytes(env.SerializeToString(), din, ttl_seconds=CLOUD_SIGNATURE_TTL_SECONDS)
        try:
            status, text = await relay.send(signed, before_send=lambda: self.check_signed_expiry(signed))
        except (asyncio.TimeoutError, aiohttp.ClientError, PowerwallLocalError) as err:
            _LOGGER.debug("Remote Service Access request through Tesla's cloud failed: %s", err)
            return False, None
        return self._remote_service_reply(envelope_from_reply(status, text))

    async def _ensure_remote_service(self, relay: Any, din: str) -> None:
        """Open an access window for cloud dispatch unless one is already open."""
        needed = getattr(relay, "remote_service_needed", None)
        if needed is None or not needed():
            return
        from .cloud_dispatch import REMOTE_SERVICE_WINDOW_SECONDS
        try:
            accepted, expiry = await self.configure_remote_service(
                din, REMOTE_SERVICE_WINDOW_SECONDS, relay=relay)
        except Exception as err:  # noqa: BLE001 - dispatch still tries, and reports a refusal
            _LOGGER.warning("Could not turn on Remote Service Access: %s", err)
            return
        if accepted:
            relay.note_remote_service_opened(expiry)
            _LOGGER.info("Turned on Remote Service Access for battery dispatch through Tesla's cloud")
        else:
            _LOGGER.warning("Powerwall did not accept PowerSync turning on Remote Service Access")

    async def prepare_dispatch_route(self, din: str) -> None:
        """Before telemetry is sampled: open Remote Service Access for the cloud route.

        Callers with a telemetry freshness budget call this first, so the
        toggle's network round trips don't age their sample.
        """
        relay = getattr(self, "cloud_relay", None)
        if relay is not None and relay.active():
            await self._ensure_remote_service(relay, din)

    async def close_remote_service(self, din: str) -> None:
        """Close a window PowerSync opened when dispatch ended without a resume."""
        relay = getattr(self, "cloud_relay", None)
        if relay is not None:
            await self._close_remote_service(relay, din)

    async def _close_remote_service(self, relay: Any, din: str) -> None:
        """Close the access window PowerSync opened; never the owner's own."""
        may_close = getattr(relay, "may_close_remote_service", None)
        if may_close is None or not may_close():
            return
        try:
            accepted, _expiry = await self.configure_remote_service(din, 0, relay=relay)
        except Exception as err:  # noqa: BLE001 - the window still expires on its own
            _LOGGER.debug("Could not turn off Remote Service Access: %s", err)
            return
        if accepted:
            relay.note_remote_service_closed()
            _LOGGER.info("Turned Remote Service Access off again after battery dispatch")

    def _dispatch_reply_accepted(self, inner_bytes: bytes, operation: str, watts: float | None,
                                 seconds: int | None, is_power: bool) -> bool:
        try:
            reply = transport_pb2.MessageEnvelope()
            reply.ParseFromString(inner_bytes)
            accepted = reply.HasField("teg") and reply.teg.HasField(
                "dispatch_battery_power_response"
            )
            if not accepted:
                if reply.HasField("common") and reply.common.HasField("error_response"):
                    status = reply.common.error_response.status
                    _LAST_DISPATCH_REFUSAL.set({
                        "operation": operation, "code": status.code, "message": status.message[:350],
                    })
                    _LOGGER.warning(
                        "Battery dispatch %s gateway error: watts=%s seconds=%s code=%s message=%r",
                        operation, watts, seconds, status.code, status.message[:350],
                    )
                # Only learn a LOWER device-specific ceiling from the exact
                # typed out-of-range reply for this exact signed power request.
                # A generic fault never authorizes retry or tariff fallback.
                if is_power and watts != 0 and reply.HasField("common") and reply.common.HasField("error_response"):
                    status = reply.common.error_response.status
                    match = re.fullmatch(r"power ([+\-]?\d+(?:\.\d+)?) exceeds (charge|discharge) limit ([+\-]?\d+(?:\.\d+)?)", status.message)
                    if status.code == 11 and match:
                        rejected, direction, limit = float(match[1]), match[2], float(match[3])
                        correct_sign = (direction == "charge" and watts < limit < 0) or (direction == "discharge" and 0 < limit < watts)
                        if correct_sign and math.isclose(rejected, watts, rel_tol=0, abs_tol=0.000001):
                            attr = f"dispatch_{direction}_limit_w"
                            previous = getattr(self, attr, math.inf)
                            setattr(self, attr, min(previous, abs(limit)))
                            _LOGGER.warning("Gateway reported battery dispatch %s ceiling: %.0f W", direction, abs(limit))
                _LOGGER.warning(
                    "Battery dispatch %s unexpected reply: watts=%s seconds=%s envelope_fields=%s teg_fields=%s",
                    operation, watts, seconds,
                    [field.name for field, _value in reply.ListFields()],
                    [field.name for field, _value in reply.teg.ListFields()],
                )
            return accepted
        except Exception:
            _LOGGER.warning("Battery dispatch %s malformed reply: watts=%s seconds=%s", operation, watts, seconds)
            return False

    async def schedule_manual_backup(self, din: str, duration_s: int, *, end_ts: float | None = None, replace_existing: bool = True, start_ts: int | None = None) -> bool:
        """Trigger Tesla's "Storm Watch Manual Backup" — holds SOC, stops export.

        This prepares and retains battery energy for a bounded backup window.
        It does not disconnect the house from the grid. Grid connection and
        manual backup events have separate commands and lifecycles.
        """
        if duration_s < 60:
            raise ValueError("duration_s must be at least 60")
        if end_ts is None:
            end_ts = time.time() + min(duration_s, 86400)

        def before_send():
            if time.time() >= end_ts:
                raise PowerwallLocalError("Max Backup request expired before submission")

        before_send()

        try:
            snapshot = await self.get_backup_events(din)
        except Exception as err:
            # A failed read is unknown; it cannot authorize skipping cancel.
            _LOGGER.debug("Manual backup status unavailable: %s", type(err).__name__)
            snapshot = None
        before_send()
        # A lost cancellation can arrive after a replacement start. Keep the
        # caller's staged cleanup ownership until cancellation is acknowledged.
        # A fresh explicit absence avoids issuing that cancellation at all.
        if not replace_existing:
            if not backup_window_available(snapshot, time.time(), end_ts):
                raise PowerwallLocalError("Native backup window is occupied or unavailable")
        elif not manual_backup_is_absent(snapshot) and await self.cancel_manual_backup(din) is not True:
            return False

        before_send()
        start_ts = int(time.time()) if start_ts is None else start_ts
        if type(start_ts) is not int or start_ts <= 0:
            raise ValueError("Invalid native backup start")
        seconds = min(duration_s, 86400)
        seconds = min(seconds, int(end_ts) - start_ts)
        if seconds < 1:
            raise PowerwallLocalError("Max Backup request expired before packet creation")

        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        teg_req = env.teg.schedule_manual_backup_event_request
        teg_req.scheduling_info.start_time.seconds = start_ts
        teg_req.scheduling_info.duration_seconds = seconds
        teg_req.scheduling_info.priority = (1 << 64) - 1

        resp = await self.post_v1r(env.SerializeToString(), din, before_send=before_send)
        if not resp.ok or not resp.inner_bytes:
            return False
        try:
            reply = transport_pb2.MessageEnvelope()
            reply.ParseFromString(resp.inner_bytes)
            return reply.HasField("teg") and reply.teg.HasField(
                "schedule_manual_backup_event_response"
            )
        except Exception:
            return False

    async def cancel_manual_backup(self, din: str) -> bool:
        """Cancel an active manual backup event."""
        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        env.teg.cancel_manual_backup_event_request.SetInParent()

        resp = await self.post_v1r(env.SerializeToString(), din)
        if not resp.ok or not resp.inner_bytes:
            _LOGGER.warning("Manual backup cancel not acknowledged: ok=%s http=%s fault=%s inner=%s",
                            resp.ok, resp.http_status, resp.fault_name, bool(resp.inner_bytes))
            return False
        try:
            reply = transport_pb2.MessageEnvelope()
            reply.ParseFromString(resp.inner_bytes)
            accepted = reply.HasField("teg") and reply.teg.HasField(
                "cancel_manual_backup_event_response"
            )
            if not accepted:
                status = (reply.common.error_response.status
                          if reply.HasField("common") and reply.common.HasField("error_response") else None)
                message = " ".join(status.message.split())[:160] if status is not None else None
                _LOGGER.warning("Manual backup cancel unexpected reply: envelope_fields=%s teg_fields=%s error_code=%s message=%r",
                    [field.name for field, _value in reply.ListFields()][:16],
                    [field.name for field, _value in reply.teg.ListFields()][:16],
                    status.code if status is not None else None, message)
            return accepted
        except Exception:
            _LOGGER.warning("Manual backup cancel malformed reply")
            return False

    async def get_backup_events(self, din: str) -> dict[str, Any] | None:
        """Return the active manual backup and scheduled backup events."""
        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        env.teg.get_backup_events_request.SetInParent()

        resp = await self.post_v1r(env.SerializeToString(), din)
        if not resp.ok or not resp.inner_bytes:
            return None
        try:
            reply = transport_pb2.MessageEnvelope()
            reply.ParseFromString(resp.inner_bytes)
            if not reply.HasField("teg") or not reply.teg.HasField(
                "get_backup_events_response"
            ):
                return None
            events = reply.teg.get_backup_events_response
            manual: dict[str, Any] | None = None
            if events.HasField("manual_backup_event"):
                scheduling = events.manual_backup_event.scheduling_info
                end_time = scheduling.start_time.seconds + scheduling.duration_seconds
                manual = {
                    "start_time": scheduling.start_time.seconds,
                    "duration_seconds": scheduling.duration_seconds,
                    "end_time": end_time,
                    "active": int(time.time()) < end_time,
                    "priority": scheduling.priority,
                }
            scheduled = [
                {
                    "id": event.id,
                    "name": event.name,
                    # `sheduling_info` (sic) — the field is misspelled upstream
                    # in the bundled energy_device.teg_api_pb2.BackupEvent.
                    "start_time": event.sheduling_info.start_time.seconds,
                    "duration_seconds": event.sheduling_info.duration_seconds,
                    "priority": event.sheduling_info.priority,
                }
                for event in events.backup_events
            ]
            return {"manual_backup": manual, "backup_events": scheduled}
        except Exception as err:
            _LOGGER.debug("get_backup_events parse error: %s", err)
            return None

    async def _read_common(
        self,
        din: str,
        request_field: str,
        response_field: str,
    ) -> Any | None:
        """Send a read-only Common API request and return its typed response."""
        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        getattr(env.common, request_field).SetInParent()

        resp = await self.post_v1r(env.SerializeToString(), din)
        if not resp.ok or not resp.inner_bytes:
            return None
        envelope_types = [transport_pb2.MessageEnvelope]
        if response_field == "get_system_info_response":
            envelope_types.insert(0, system_info_compat_pb2.PowerSyncSystemInfoEnvelope)
        for envelope_type in envelope_types:
            try:
                reply = envelope_type()
                reply.ParseFromString(resp.inner_bytes)
                if not reply.HasField("common") or not reply.common.HasField(
                    response_field
                ):
                    continue
                response = getattr(reply.common, response_field)
                if (
                    envelope_type is system_info_compat_pb2.PowerSyncSystemInfoEnvelope
                    and not response.HasField("device_type")
                ):
                    # The newer response moved device_type from tag 5 to 6.
                    # Require that marker before interpreting a legacy wrapped
                    # DIN as text; both formats use length-delimited tag 2.
                    continue
                if response_field == "get_system_info_response" and (
                    _protobuf_text(response.din) != din
                    or response.device_type == device_pb2.DEVICE_TYPE_INVALID
                ):
                    # Validate both projections: a future legacy tag 6 must
                    # not turn wrapped DIN bytes into a modern scalar identity.
                    continue
                return response
            except Exception as err:
                _LOGGER.debug("%s parse error: %s", response_field, err)
        return None

    async def get_system_info(self, din: str) -> dict[str, Any] | None:
        """Read gateway identity, model class, and firmware from Common API."""
        response = await self._read_common(
            din,
            "get_system_info_request",
            "get_system_info_response",
        )
        if response is None:
            return None
        firmware = getattr(response, "firmware_version", None)
        if firmware is None:
            # tesla-protocol <2.0.0 exposes the same wire field as the
            # historical ``firmare_version`` spelling.
            firmware = getattr(response, "firmare_version", None)
        githash = getattr(firmware, "githash", None)
        return {
            "part_number": response.device_id.part_number or None,
            "serial_number": response.device_id.serial_number or None,
            "din": _protobuf_text(response.din),
            "firmware_version": getattr(firmware, "version", None) or None,
            "firmware_githash": (
                githash.hex()
                if githash
                else None
            ),
            "device_type": _enum_suffix(
                device_pb2.DeviceType,
                response.device_type,
                "DEVICE_TYPE_",
            ),
        }

    async def get_networking_status(self, din: str) -> dict[str, Any] | None:
        """Read credential-free interface state from Common API field 22/23."""
        response = await self._read_common(
            din,
            "get_networking_status_request",
            "get_networking_status_response",
        )
        if response is None:
            return None
        return {
            name: _network_interface_payload(getattr(response, name))
            for name in ("wifi", "eth", "gsm")
            if response.HasField(name)
        }

    async def check_internet(self, din: str) -> dict[str, Any] | None:
        """Read live internet/Tesla reachability for each gateway interface."""
        response = await self._read_common(
            din,
            "check_internet_request",
            "check_internet_response",
        )
        if response is None:
            return None
        return {
            name: _network_interface_payload(getattr(response, name))
            for name in ("wifi", "eth", "gsm")
            if response.HasField(name)
        }

    async def list_authorized_clients(self, din: str) -> dict[str, Any] | None:
        """Read paired authorized clients directly from the gateway over LAN."""
        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        env.authorization.list_authorized_clients_request.SetInParent()

        resp = await self.post_v1r(env.SerializeToString(), din)
        if not resp.ok or not resp.inner_bytes:
            return None
        try:
            reply = transport_pb2.MessageEnvelope()
            reply.ParseFromString(resp.inner_bytes)
            if not reply.HasField("authorization") or not reply.authorization.HasField(
                "list_authorized_clients_response"
            ):
                return None
            records = reply.authorization.list_authorized_clients_response
            clients = [
                {
                    "public_key": base64.b64encode(record.public_key).decode("ascii"),
                    "state": _enum_suffix(
                        authorization_types_pb2.AuthorizedState,
                        record.state,
                        "AUTHORIZED_STATE_",
                    ),
                    "type": _enum_suffix(
                        authorization_types_pb2.AuthorizedClientType,
                        record.type,
                        "AUTHORIZED_CLIENT_TYPE_",
                    ),
                    "description": record.description,
                    "key_type": _enum_suffix(
                        authorization_types_pb2.AuthorizedKeyType,
                        record.key_type,
                        "AUTHORIZED_KEY_TYPE_",
                    ),
                    "roles": [
                        _enum_suffix(
                            authorization_types_pb2.AuthorizationRole,
                            role,
                            "AUTHORIZATION_ROLE_",
                        )
                        for role in record.roles
                    ],
                    "verification": _enum_suffix(
                        authorization_types_pb2.AuthorizedVerificationType,
                        record.verification,
                        "AUTHORIZED_VERIFICATION_TYPE_",
                    ),
                    "added_time": (
                        record.added_time.seconds
                        if record.HasField("added_time")
                        else None
                    ),
                    "identifier": (
                        record.identifier if record.HasField("identifier") else None
                    ),
                    "authorized_by_public_key": (
                        base64.b64encode(record.authorized_by_public_key).decode("ascii")
                        if record.HasField("authorized_by_public_key")
                        else None
                    ),
                }
                for record in records.clients
            ]
            return {
                "clients": clients,
                "enable_line_switch_off": records.enable_line_switch_off,
            }
        except Exception as err:
            _LOGGER.debug("list_authorized_clients parse error: %s", err)
            return None

    async def add_vehicle_client(self, din: str, vin: str, vehicle_key: bytes) -> bool | None:
        """Register a vehicle's key on the gateway for Charge on Solar.

        Sends ``add_authorized_client_by_trusted_signature_request`` signed
        with this installation's verified RSA key. Returns True when the
        gateway answered with the added client, False when it refused, and
        None when the outcome is unknown (the request may have been applied).
        Callers confirm with ``list_authorized_clients``.
        """
        if len(vehicle_key) != 65 or vehicle_key[0] != 0x04:
            raise ValueError("vehicle key must be an uncompressed P-256 point")
        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        request = env.authorization.add_authorized_client_by_trusted_signature_request
        request.type = authorization_types_pb2.AUTHORIZED_CLIENT_TYPE_VEHICLE
        request.description = "Vehicle"
        request.key_type = authorization_types_pb2.AUTHORIZED_KEY_TYPE_ECC
        request.public_key = bytes(vehicle_key)
        request.roles.append(authorization_types_pb2.AUTHORIZATION_ROLE_VEHICLE)
        request.identifier = vin

        resp = await self.post_v1r(env.SerializeToString(), din)
        if not resp.ok:
            # A signed-message fault is the gateway refusing the request; a
            # non-200 reply does not say whether it was applied.
            return False if resp.fault_name else None
        if not resp.inner_bytes:
            return None
        try:
            reply = transport_pb2.MessageEnvelope()
            reply.ParseFromString(resp.inner_bytes)
        except Exception as err:
            _LOGGER.debug("add_vehicle_client parse error: %s", err)
            return None
        if reply.HasField("authorization") and reply.authorization.HasField(
            "add_authorized_client_by_trusted_signature_response"
        ):
            return True
        return False

    async def get_signed_commands_public_key(self, din: str) -> bytes | None:
        """Read the gateway's own ECC key for signed commands over LAN.

        This is the key a vehicle trusts for Charge on Solar (its
        ROLE_CHARGING_MANAGER key and its managed charging site key). It is
        a read and changes nothing on the gateway.
        """
        env = transport_pb2.MessageEnvelope()
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
        env.sender.authorized_client = 1
        env.recipient.din = din
        env.authorization.get_signed_commands_public_key_request.SetInParent()

        resp = await self.post_v1r(env.SerializeToString(), din)
        if not resp.ok or not resp.inner_bytes:
            return None
        try:
            reply = transport_pb2.MessageEnvelope()
            reply.ParseFromString(resp.inner_bytes)
            if not reply.HasField("authorization") or not reply.authorization.HasField(
                "get_signed_commands_public_key_response"
            ):
                return None
            key = reply.authorization.get_signed_commands_public_key_response.pub_key_ecc
            return bytes(key) or None
        except Exception as err:
            _LOGGER.debug("get_signed_commands_public_key parse error: %s", err)
            return None
