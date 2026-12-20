"""Localvolts API client for PowerSync integration.

Localvolts is an Australian electricity retailer offering real-time wholesale
pricing via their API. Provides 5-minute NEM interval data with marginal
import/export prices.

Prices come from API version 2, which Localvolts recommend: one row per
circuit (Import, Export, controlled load), each with ``flexUp`` and a Buy or
Sell ``direction``. They are folded back into one site row per interval with
the version 1 names (``costsFlexUp``/``earningsFlexUp``) the coordinator
reads. When version 2 gives no complete import and export price for every
interval (for example a site with no export circuit), the version 1 call is
used instead, so no site loses prices it had before.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any

import aiohttp

from .const import LOCALVOLTS_API_BASE_URL

_LOGGER = logging.getLogger(__name__)

# Without ``from``/``to`` the interval endpoint is not documented to return
# any forecast, and every other Localvolts client (and PowerSync Cloud)
# requests an explicit window. Ask for the interval in progress through the
# next 24 hours, the forward limit Localvolts accept on their interval API.
FORECAST_HORIZON = timedelta(hours=24)
INTERVAL_MINUTES = 5
API_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _api_root() -> str:
    """The API host without a version, e.g. ``https://api.localvolts.com``."""
    return LOCALVOLTS_API_BASE_URL.rstrip("/").rsplit("/", 1)[0]


def interval_window(now: datetime, horizon: timedelta = FORECAST_HORIZON) -> tuple[str, str]:
    """Return ``from``/``to`` strings from now to just under ``horizon`` ahead.

    Matches the window long-running community clients use (``from`` = now,
    ``to`` = now + 24 h - 5 min), which Localvolts answer with the interval
    in progress and the forecast. The span stays under the API's 24 h limit.
    """
    now = now.astimezone(timezone.utc).replace(microsecond=0)
    to = now + horizon - timedelta(minutes=INTERVAL_MINUTES)
    return now.strftime(API_TIME_FORMAT), to.strftime(API_TIME_FORMAT)


def api_error(payload: Any) -> str | None:
    """Return the API's complaint when an HTTP 200 body is an error, not data.

    Localvolts report a bad request as ``[{"error": "..."}]`` with status 200.
    """
    if isinstance(payload, dict) and payload.get("error"):
        return str(payload["error"]).strip()
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        error = payload[0].get("error")
        if error:
            return str(error).strip()
    return None


def _normal_nmi(value: Any) -> str:
    return str(value or "").strip().upper()


def _same_nmi(row_nmi: str, wanted: str) -> bool:
    """Match NMIs, allowing one side to carry the 11th checksum digit."""
    if row_nmi == wanted:
        return True
    shorter, longer = sorted((row_nmi, wanted), key=len)
    return len(shorter) == 10 and len(longer) == 11 and longer.startswith(shorter)


def interval_rows(payload: Any, nmi: str) -> list[dict[str, Any]]:
    """Return the interval rows for ``nmi`` from a response body.

    When a key can see several meters, rows labelled with another NMI are
    dropped so their prices never mix. A response for a single meter is
    always kept: the request already named the NMI, and Localvolts may label
    rows differently from how the NMI was typed (e.g. with its checksum digit).
    """
    rows = payload.get("intervals") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    rows = [row for row in rows if isinstance(row, dict)]
    wanted = _normal_nmi(nmi)
    labels = {_normal_nmi(row.get("NMI", row.get("nmi"))) for row in rows} - {""}
    if wanted in ("", "*") or len(labels) <= 1:
        return rows
    return [
        row for row in rows
        if not _normal_nmi(row.get("NMI", row.get("nmi")))
        or _same_nmi(_normal_nmi(row.get("NMI", row.get("nmi"))), wanted)
    ]


# Fewer known figures first: a site row is only as certain as its least
# certain circuit.
_QUALITY_RANK = {"Fcst": 0, "Exp": 1, "Sub": 2, "FSub": 2, "Act": 3}


def _circuit_flex(row: dict[str, Any], earning: bool) -> float | None:
    """Return a circuit row's ``flexUp`` signed as a cost (or an earning).

    ``direction`` says which way a positive figure points: a cost for Buy,
    revenue for Sell. A missing direction is read as the circuit's usual one.
    """
    value = _finite(row.get("flexUp"))
    if value is None:
        return None
    direction = str(row.get("direction") or "").strip().lower()
    sell = direction == "sell" if direction else earning
    return value if sell == earning else -value


def site_rows_from_circuits(rows: Any) -> list[dict[str, Any]]:
    """Fold v2 per-circuit rows into v1-shaped site rows, or [] if incomplete.

    The Import circuit's ``flexUp`` becomes ``costsFlexUp`` and the Export
    circuit's becomes ``earningsFlexUp``, both in c/kWh with v1's signs.
    Other circuits (controlled load, secondary load) are not part of the
    battery's price. Returns [] unless every interval has both prices, so
    the caller can fall back to v1 rather than publish half a price.
    """
    if not isinstance(rows, list):
        return []
    # Keyed by meter and interval, so a key that sees several meters never
    # pairs one meter's import with another's export.
    by_site: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        circuit = str(row.get("circuit") or "").strip().lower()
        end = row.get("intervalEnd")
        if circuit not in ("import", "export") or not isinstance(end, str):
            continue
        nmi = row.get("NMI", row.get("nmi"))
        site = by_site.setdefault((_normal_nmi(nmi), end), {"intervalEnd": end})
        if nmi is not None:
            site["NMI"] = nmi
        if circuit == "import":
            site["costsFlexUp"] = _circuit_flex(row, earning=False)
        else:
            site["earningsFlexUp"] = _circuit_flex(row, earning=True)
        quality = str(row.get("quality") or "Fcst")
        held = site.get("quality")
        if held is None or _QUALITY_RANK.get(quality, 0) < _QUALITY_RANK.get(held, 0):
            site["quality"] = quality
    sites = list(by_site.values())
    if not sites or any(
        site.get("costsFlexUp") is None or site.get("earningsFlexUp") is None
        for site in sites
    ):
        return []
    return sorted(sites, key=lambda site: (site["intervalEnd"], str(site.get("NMI") or "")))


def _is_auth_failure(status: int, body: str) -> bool:
    """Localvolts send bad keys and partner IDs as HTTP 500 with a text reason."""
    if status in (401, 403):
        return True
    text = body.lower()
    return status == 500 and ("api key" in text or "partner" in text)


def p2p_by_circuit(rows: Any, interval_end: datetime) -> dict[str, dict[str, Any]]:
    """Return each circuit's peer-to-peer figures for one interval (v2 rows).

    ``proportionP2P`` is the 0-1 share of the interval's volume matched with
    peers. The matched rate is ``matchedCost / (volume x proportionP2P)``,
    published in c/kWh, and is absent when nothing matched. A field the API
    did not report is absent, never zero.
    """
    if not isinstance(rows, list):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        circuit = str(row.get("circuit") or "").strip().lower()
        end = row.get("intervalEnd")
        if not circuit or not isinstance(end, str):
            continue
        try:
            parsed = datetime.fromisoformat(end.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None or parsed != interval_end:
            continue
        share = _finite(row.get("proportionP2P"))
        if share is None:
            continue
        entry: dict[str, Any] = {
            "share": share,
            "quality": row.get("quality"),
            "interval_end": end,
        }
        matched_cost = _finite(row.get("matchedCost"))
        volume = _finite(row.get("volume"))
        if matched_cost is not None:
            entry["matched_cost"] = matched_cost
        if volume is not None:
            entry["volume_kwh"] = volume
        if matched_cost is not None and volume and share > 0:
            # matchedCost is in cents (matchedCostUnits) and volume in kWh.
            entry["matched_rate_c_per_kwh"] = round(
                matched_cost / (volume * share), 4,
            )
        result[circuit] = entry
    return result


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class LocalvoltsClient:
    """Client for the Localvolts API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        partner_id: str,
    ) -> None:
        """Initialize the client.

        Args:
            session: aiohttp client session
            api_key: Localvolts API key
            partner_id: Localvolts Partner ID
        """
        self.session = session
        self.api_key = api_key
        self.partner_id = partner_id
        # The last v2 per-circuit rows, so P2P figures need no second call.
        self._circuit_rows: list[dict[str, Any]] = []

    @property
    def _headers(self) -> dict[str, str]:
        """Return auth headers for API requests."""
        return {
            "Authorization": f"apikey {self.api_key}",
            "partner": self.partner_id,
        }

    async def get_intervals(
        self,
        nmi: str,
        from_dt: str | None = None,
        to_dt: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch interval prices, from v2 when it has them, else from v1.

        Args:
            nmi: National Meter Identifier (or * for all authorized NMIs)
            from_dt: Optional start datetime (ISO 8601). With neither bound
                given, the current interval through the next 24 hours; if
                Localvolts refuse or return nothing for that window, the
                request is repeated without one.
            to_dt: Optional end datetime (ISO 8601)

        Returns:
            Site rows with costsFlexUp, earningsFlexUp, intervalEnd and
            quality, in v1's names and signs whichever version answered.
        """
        default_window = from_dt is None and to_dt is None
        if default_window:
            from_dt, to_dt = interval_window(datetime.now(timezone.utc))
        params: dict[str, str] = {"NMI": nmi}
        if from_dt:
            params["from"] = from_dt
        if to_dt:
            params["to"] = to_dt
        if sites := await self._get_v2_site_rows(params, nmi):
            return sites
        return await self._get_v1_intervals(params, nmi, default_window)

    async def _get_v2_site_rows(
        self, params: dict[str, str], nmi: str,
    ) -> list[dict[str, Any]]:
        """Return v2 prices folded into site rows; [] sends the caller to v1."""
        # Rows from an earlier call must not stand in for this interval's P2P
        # figures if this call ends up on v1.
        self._circuit_rows = []
        status, data = await self._get_interval_body(
            params, timeout=30, version="v2", quiet=True,
        )
        if status != 200:
            return []
        if (error := api_error(data)) is not None:
            _LOGGER.debug("Localvolts v2 refused the request: %s", error[:200])
            return []
        rows = interval_rows(data, nmi)
        sites = site_rows_from_circuits(rows)
        if sites:
            self._circuit_rows = rows
        else:
            _LOGGER.debug(
                "Localvolts v2 had no complete import and export prices "
                "(%d rows); using v1", len(rows),
            )
        return sites

    async def _get_v1_intervals(
        self, params: dict[str, str], nmi: str, default_window: bool,
    ) -> list[dict[str, Any]]:
        """The v1 site rows, retrying without a window if it is refused."""
        status, data = await self._get_interval_body(params, timeout=30)
        if status != 200:
            return []
        error = api_error(data)
        rows = [] if error is not None else interval_rows(data, nmi)
        if rows or not default_window:
            if error is not None:
                _LOGGER.error("Localvolts API refused the request: %s", error[:200])
            return rows
        _LOGGER.warning(
            "Localvolts returned no prices for the forecast window (%s); "
            "retrying without a window",
            (error or "empty response")[:200],
        )
        status, data = await self._get_interval_body({"NMI": nmi}, timeout=30)
        if status != 200:
            return []
        if (error := api_error(data)) is not None:
            _LOGGER.error("Localvolts API refused the request: %s", error[:200])
            return []
        return interval_rows(data, nmi)

    async def _get_interval_body(
        self,
        params: dict[str, str],
        *,
        timeout: float,
        version: str = "v1",
        quiet: bool = False,
    ) -> tuple[int | None, Any]:
        """GET /<version>/customer/interval; return (status, JSON body) or (status, text).

        ``quiet`` logs failures at debug, for a call with a fallback behind it.
        """
        log = _LOGGER.debug if quiet else _LOGGER.error
        url = f"{_api_root()}/{version}/customer/interval"
        try:
            async with self.session.get(
                url,
                headers=self._headers,
                params=params,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                if response.status == 200:
                    return 200, await response.json()
                error_text = await response.text()
                log(
                    "Localvolts %s API error %s: %s",
                    version, response.status, error_text[:200],
                )
                return response.status, error_text
        except aiohttp.ClientError as err:
            log("Localvolts %s API network error: %s", version, err)
        except Exception as err:
            log("Localvolts %s API unexpected error: %s", version, err)
        return None, None

    async def get_circuit_intervals(
        self, nmi: str, from_dt: str, to_dt: str,
    ) -> list[dict[str, Any]]:
        """Fetch v2 per-circuit interval rows, which carry the P2P fields.

        Optional extra data: every failure is logged at debug and returns [].
        """
        params = {"NMI": nmi, "from": from_dt, "to": to_dt}
        status, data = await self._get_interval_body(
            params, timeout=10, version="v2", quiet=True,
        )
        if status != 200:
            return []
        if (error := api_error(data)) is not None:
            _LOGGER.debug("Localvolts v2 interval refused: %s", error[:200])
            return []
        return interval_rows(data, nmi)

    async def p2p_for_interval(
        self, nmi: str, interval_end: datetime,
    ) -> dict[str, dict[str, Any]]:
        """Return each circuit's P2P figures for the interval ending ``interval_end``.

        Uses the rows the last v2 price call returned when they cover the
        interval; asks Localvolts only when they don't (prices came from v1).
        """
        if figures := p2p_by_circuit(self._circuit_rows, interval_end):
            return figures
        start = interval_end - timedelta(minutes=2 * INTERVAL_MINUTES)
        rows = await self.get_circuit_intervals(
            nmi,
            start.astimezone(timezone.utc).strftime(API_TIME_FORMAT),
            interval_end.astimezone(timezone.utc).strftime(API_TIME_FORMAT),
        )
        return p2p_by_circuit(rows, interval_end)

    async def validate_credentials(
        self, nmi: str
    ) -> dict[str, Any]:
        """Validate API credentials by fetching current interval.

        Args:
            nmi: National Meter Identifier

        Returns:
            Dict with 'success' bool and optional 'error' string.
        """
        from_dt, to_dt = interval_window(datetime.now(timezone.utc))
        last_error = "localvolts_no_data"
        for params in (
            {"NMI": nmi, "from": from_dt, "to": to_dt},
            {"NMI": nmi},
        ):
            try:
                status, data = await self._get_interval_body(params, timeout=15)
            except Exception as err:  # pragma: no cover - _get_interval_body catches
                _LOGGER.exception("Unexpected error validating Localvolts credentials: %s", err)
                return {"success": False, "error": "unknown"}
            if status is None:
                return {"success": False, "error": "cannot_connect"}
            if status != 200:
                if _is_auth_failure(status, data if isinstance(data, str) else ""):
                    return {"success": False, "error": "invalid_auth"}
                return {"success": False, "error": "cannot_connect"}
            if (error := api_error(data)) is not None:
                _LOGGER.error("Localvolts rejected the NMI lookup: %s", error[:200])
                continue
            if interval_rows(data, nmi):
                return {"success": True}
        return {"success": False, "error": last_error}
