"""One-off diagnostic: send a battery dispatch through Tesla's cloud relay.

Firmware 27.2.0 refuses the signed ``dispatch_battery_power_request`` when it
arrives over the LAN ("operation 1770 not granted"). Reports say the same
signed command still works when Tesla's cloud relays it through the Fleet
``device_command`` endpoint, as the off-grid and BMS paths already do. This
module sends one short request that way, samples the Powerwall's measured
battery power, then sends ``resume_device_mode`` the same way and reports
what happened. It never touches the optimiser, tariff or operation mode.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import statistics
import time
from typing import Any, Awaitable, Callable

from .energy_device import transport_pb2

_LOGGER = logging.getLogger(__name__)

# Tesla's cloud adds seconds of latency; the off-grid and BMS relays use 300 s.
CLOUD_SIGNATURE_TTL_SECONDS = 300
# A watts change smaller than this is indistinguishable from load noise.
OBEYED_TOLERANCE_W = 750.0
SETTLE_SECONDS = 15
SAMPLE_INTERVAL_SECONDS = 5


def build_dispatch_envelope(din: str, power_watts: float | None, duration_seconds: int | None,
                            *, hermes_channel: bool = False) -> bytes:
    """Return the dispatch envelope for power or resume.

    By default ``delivery_channel`` stays unset, matching the envelope other
    clients relay successfully through Tesla's cloud. ``hermes_channel``
    reproduces PowerSync's LAN envelope (HERMES_COMMAND).
    """
    env = transport_pb2.MessageEnvelope()
    if hermes_channel:
        env.delivery_channel = transport_pb2.DELIVERY_CHANNEL_HERMES_COMMAND
    env.sender.authorized_client = 1
    env.recipient.din = din
    request = env.teg.dispatch_battery_power_request
    if power_watts is None:
        request.resume_device_mode.SetInParent()
    else:
        request.real_power.power_watts = power_watts
        request.real_power.duration_seconds = duration_seconds
    return env.SerializeToString()


def describe_reply(body: Any) -> dict[str, Any]:
    """Decode a Fleet ``device_command`` body into accepted/refused facts."""
    result: dict[str, Any] = {"accepted": False}
    response = body.get("response") if isinstance(body, dict) else None
    if not isinstance(response, dict):
        result["detail"] = str(body)[:300]
        return result
    envelope_b64 = response.get("message_envelope_as_bytes")
    if not envelope_b64:
        result["detail"] = f"no gateway envelope; response keys {sorted(response)}"
        return result
    try:
        reply = transport_pb2.MessageEnvelope()
        reply.ParseFromString(base64.b64decode(envelope_b64))
    except Exception as err:  # noqa: BLE001 - diagnostic only
        result["detail"] = f"undecodable gateway envelope: {err}"
        return result
    if reply.HasField("teg") and reply.teg.HasField("dispatch_battery_power_response"):
        result["accepted"] = True
        return result
    if reply.HasField("common") and reply.common.HasField("error_response"):
        status = reply.common.error_response.status
        result["gateway_error_code"] = status.code
        result["gateway_error"] = status.message[:300]
        return result
    result["detail"] = "unexpected gateway reply: " + ",".join(
        field.name for field, _value in reply.ListFields())
    return result


def judge(target_w: float, baseline_w: float | None, samples: list[float]) -> str:
    """Return obeyed, not_obeyed or unknown from measured battery watts."""
    if not samples or baseline_w is None:
        return "unknown"
    if abs(baseline_w - target_w) <= OBEYED_TOLERANCE_W:
        # Baseline already matched the request, so the readings prove nothing.
        return "unknown"
    during = statistics.median(samples)
    if abs(during - target_w) <= OBEYED_TOLERANCE_W:
        return "obeyed"
    moved = abs(baseline_w - target_w) - abs(during - target_w)
    return "obeyed" if moved >= OBEYED_TOLERANCE_W else "not_obeyed"


async def run_cloud_dispatch_test(
    *,
    din: str,
    sign: Callable[[bytes], Awaitable[bytes]],
    send: Callable[[bytes], Awaitable[tuple[int | None, str]]],
    read_battery_w: Callable[[], Awaitable[float | None]],
    power_watts: float,
    duration_seconds: int,
    hermes_channel: bool = False,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Send one cloud-relayed dispatch, sample, resume, and report.

    ``send`` relays signed bytes through the site's control fence and returns
    (HTTP status, body text).
    """
    if not math.isfinite(power_watts):
        raise ValueError("power_watts must be finite")

    async def post(envelope: bytes) -> dict[str, Any]:
        started = monotonic()
        try:
            status, text = await send(await sign(envelope))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - reported to the caller
            return {"accepted": False, "http_status": None, "detail": f"request error: {err}"}
        outcome: dict[str, Any] = {"http_status": status, "round_trip_s": round(monotonic() - started, 1)}
        if status != 200:
            outcome.update(accepted=False, detail=text[:300])
            return outcome
        try:
            body = json.loads(text)
        except ValueError:
            outcome.update(accepted=False, detail=text[:300])
            return outcome
        outcome.update(describe_reply(body))
        return outcome

    report: dict[str, Any] = {"requested_battery_w": power_watts, "duration_seconds": duration_seconds,
                              "delivery_channel": "hermes" if hermes_channel else "unset"}
    report["baseline_battery_w"] = await read_battery_w()
    samples: list[float] = []
    trace: list[float | None] = []
    report["battery_w_during"] = trace
    submitted_at = monotonic()
    try:
        report["dispatch"] = await post(build_dispatch_envelope(din, power_watts, duration_seconds, hermes_channel=hermes_channel))
        _LOGGER.warning("Cloud dispatch test: request %.0f W for %d s -> %s",
                        power_watts, duration_seconds, report["dispatch"])
        if "gateway_error" not in report["dispatch"]:
            # Sample unless the gateway explicitly refused: a timeout or an
            # undecodable reply can still mean the command was applied.
            # Stop sampling well before the request can expire on its own.
            deadline = submitted_at + duration_seconds - SAMPLE_INTERVAL_SECONDS
            await sleep(SETTLE_SECONDS)
            while monotonic() < deadline:
                watts = await read_battery_w()
                if monotonic() >= deadline:
                    break
                trace.append(watts)
                if watts is not None:
                    samples.append(watts)
                await sleep(SAMPLE_INTERVAL_SECONDS)
    finally:
        # Always hand control back, even when the request looked refused or
        # this task is being cancelled.
        resume = asyncio.ensure_future(post(build_dispatch_envelope(din, None, None, hermes_channel=hermes_channel)))
        try:
            report["resume"] = await asyncio.shield(resume)
        except asyncio.CancelledError:
            _LOGGER.warning("Cloud dispatch test cancelled; resume still being sent")
            raise
        _LOGGER.warning("Cloud dispatch test: resume -> %s", report["resume"])
    measured = judge(power_watts, report["baseline_battery_w"], samples)
    if report["dispatch"].get("accepted"):
        report["result"] = measured
    elif "gateway_error" in report["dispatch"]:
        report["result"] = "refused"
    else:
        # Tesla's reply was inconclusive; report the measurement separately.
        report["result"] = "unknown"
        report["measured"] = measured
    _LOGGER.warning("Cloud dispatch test result: %s (baseline %s W, during %s)",
                    report["result"], report["baseline_battery_w"], trace)
    return report
