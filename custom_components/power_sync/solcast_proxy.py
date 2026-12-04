"""Solcast endpoint and caching-proxy helpers.

The Solcast hobbyist API allows only a handful of calls per day, so several
consumers of one rooftop site can share a caching proxy (for example the
reference Solcast Cloudflare proxy used by the Solcast Solar integration since
v4.7.0). A compatible proxy marks its responses with ``x-solcast-proxy: true``
and describes its collection schedule and per-resource state in ``x-proxy-*``
headers.

This module is pure Python (no Home Assistant imports) so the parsing and
scheduling rules can be tested directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

SOLCAST_DEFAULT_URL = "https://api.solcast.com.au"
SOLCAST_DEFAULT_HOST = "api.solcast.com.au"

# Proxy follow timing. Reads from a proxy cache cost no Solcast quota, so the
# limits only keep PowerSync responsive without hammering a small proxy.
DEFAULT_POLL_DELAY_SECONDS = 30
MIN_POLL_INTERVAL = timedelta(seconds=30)
MAX_POLL_INTERVAL = timedelta(hours=1)
UNSCHEDULED_POLL_INTERVAL = timedelta(minutes=15)
IN_PROGRESS_POLL_INTERVAL = timedelta(seconds=45)
DISCOVERY_RETRY_INTERVAL = timedelta(minutes=5)

# x-proxy-last-fetch-status values that mean the proxy cannot currently
# refresh the forecast from Solcast.
STATUS_BUDGET_EXHAUSTED = "budget_exhausted"
STATUS_PERMANENT_ERROR = "permanent_error"
STATUS_RETRYING = "retrying"
STATUS_GIVE_UP = "give_up"
STATUS_NOT_FETCHED = "not_fetched"
_HEALTHY_STATUSES = {"clean_success", "retry_success"}


class SolcastUrlError(ValueError):
    """Raised for a Solcast endpoint that cannot be used."""


def normalize_solcast_api_url(value: Any) -> str:
    """Return a canonical custom endpoint, or ``""`` for Solcast itself.

    Accepts ``host``, ``host:port`` or a full ``http(s)://host[:port][/path]``
    URL. A missing scheme means HTTPS. Credentials, query strings and
    fragments are refused because the API key is sent separately.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as err:
        raise SolcastUrlError("Enter a valid URL, for example https://solcast-proxy.example.workers.dev") from err
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        raise SolcastUrlError("Enter an http:// or https:// URL with a host name")
    if parts.username or parts.password:
        raise SolcastUrlError("Do not put credentials in the URL; enter the API key in its own field")
    if parts.query or parts.fragment:
        raise SolcastUrlError("Remove the ? query or # fragment from the URL")
    if any(ch.isspace() for ch in text):
        raise SolcastUrlError("The URL cannot contain spaces")
    path = parts.path.rstrip("/")
    if (
        scheme == "https"
        and host == SOLCAST_DEFAULT_HOST
        and port in (None, 443)
        and not path
    ):
        return ""
    netloc = host if ":" not in host else f"[{host}]"
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, path, "", ""))


def endpoint_host(url: str) -> str:
    """Return ``host[:port]`` for display without any path."""
    if not url:
        return SOLCAST_DEFAULT_HOST
    try:
        parts = urlsplit(url)
        return parts.netloc or url
    except ValueError:
        return url


def _header(headers: Mapping[str, Any] | None, name: str) -> str | None:
    if not headers:
        return None
    value = headers.get(name)
    if value is None:
        # aiohttp's CIMultiDictProxy is case-insensitive; plain dicts are not.
        lowered = name.lower()
        for key, candidate in headers.items():
            if str(key).lower() == lowered:
                value = candidate
                break
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _bool_header(headers: Mapping[str, Any] | None, name: str) -> bool:
    return (_header(headers, name) or "").lower() in ("true", "1", "yes", "on")


def _int_header(headers: Mapping[str, Any] | None, name: str) -> int | None:
    text = _header(headers, name)
    if text is None:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _float_header(headers: Mapping[str, Any] | None, name: str) -> float | None:
    text = _header(headers, name)
    if text is None:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO 8601 timestamp into an aware UTC datetime."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_proxy_response(headers: Mapping[str, Any] | None) -> bool:
    """Return whether a response came from a Solcast-compatible proxy."""
    return _bool_header(headers, "x-solcast-proxy")


def _parse_hhmm_list(text: str | None) -> list[tuple[int, int]]:
    times: list[tuple[int, int]] = []
    for item in (text or "").split(","):
        item = item.strip()
        if not item:
            continue
        hour_text, _, minute_text = item.partition(":")
        try:
            hour = int(hour_text)
            minute = int(minute_text or "0")
        except ValueError:
            continue
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            times.append((hour, minute))
    return sorted(set(times))


@dataclass
class ProxySchedule:
    """The proxy's forecast collection schedule (all times UTC)."""

    name: str | None = None
    version: str | None = None
    status_url: str | None = None
    forecast_mode: str | None = None
    forecast_times_utc: list[tuple[int, int]] = field(default_factory=list)
    forecast_crons: list[str] = field(default_factory=list)
    poll_delay_seconds: int | None = None
    schedule_day_utc: str | None = None
    estimated_actuals_enabled: bool | None = None

    @property
    def has_schedule(self) -> bool:
        return bool(self.forecast_times_utc or self.forecast_crons)

    def as_dict(self) -> dict[str, Any]:
        return {
            "proxy_name": self.name,
            "proxy_version": self.version,
            "forecast_mode": self.forecast_mode,
            "forecast_times_utc": [f"{h:02d}:{m:02d}" for h, m in self.forecast_times_utc],
            "forecast_crons": list(self.forecast_crons),
            "poll_delay_seconds": self.poll_delay_seconds,
            "estimated_actuals_enabled": self.estimated_actuals_enabled,
        }


def parse_schedule_headers(
    headers: Mapping[str, Any] | None,
    previous: ProxySchedule | None = None,
) -> ProxySchedule:
    """Merge schedule headers over a previous schedule.

    Schedule refreshes may omit headers that discovery established (for
    example ``x-proxy-forecast-mode``), so absent headers keep prior values.
    """
    base = previous or ProxySchedule()
    times_header = _header(headers, "x-proxy-forecast-times-utc")
    cron_header = _header(headers, "x-proxy-forecast-cron")
    actuals_enabled = _header(headers, "x-proxy-estimated-actuals-enabled")
    mode = _header(headers, "x-proxy-forecast-mode")
    schedule = ProxySchedule(
        name=_header(headers, "x-proxy-name") or base.name,
        version=_header(headers, "x-proxy-version") or base.version,
        status_url=_header(headers, "x-proxy-status-url") or base.status_url,
        forecast_mode=(mode.lower() if mode else base.forecast_mode),
        forecast_times_utc=(
            _parse_hhmm_list(times_header)
            if times_header is not None
            else list(base.forecast_times_utc)
        ),
        forecast_crons=(
            [part.strip() for part in cron_header.split(";") if part.strip()]
            if cron_header is not None
            else list(base.forecast_crons)
        ),
        poll_delay_seconds=(
            _int_header(headers, "x-proxy-poll-delay-seconds")
            if _header(headers, "x-proxy-poll-delay-seconds") is not None
            else base.poll_delay_seconds
        ),
        schedule_day_utc=_header(headers, "x-proxy-schedule-day-utc") or base.schedule_day_utc,
        estimated_actuals_enabled=(
            actuals_enabled.lower() in ("true", "1", "yes", "on")
            if actuals_enabled is not None
            else base.estimated_actuals_enabled
        ),
    )
    # A cron-mode proxy follows its cron expressions; time lists describe the
    # adaptive modes. Keep only the representation that matches the mode.
    if schedule.forecast_mode == "cron":
        schedule.forecast_times_utc = []
    elif schedule.forecast_mode in ("daylight", "all_day"):
        schedule.forecast_crons = []
    return schedule


@dataclass
class ProxyResourceState:
    """Per-resource collection state reported by the proxy."""

    http_status: int | None = None
    upstream_status: int | None = None
    last_fetch_status: str | None = None
    last_fetch_at: datetime | None = None
    last_success_at: datetime | None = None
    next_attempt_at: datetime | None = None
    consecutive_failures: int | None = None
    give_up: bool = False
    halted: bool = False
    fetch_in_progress: bool = False
    collection_deferred: bool = False
    cache_hours: float | None = None
    hours_truncated: bool = False

    @property
    def budget_exhausted(self) -> bool:
        return (
            self.last_fetch_status == STATUS_BUDGET_EXHAUSTED
            or self.upstream_status == 429
            or self.http_status == 429
        )

    @property
    def permanently_failed(self) -> bool:
        return self.halted or self.last_fetch_status == STATUS_PERMANENT_ERROR

    @property
    def healthy(self) -> bool:
        return self.last_fetch_status in _HEALTHY_STATUSES

    def as_dict(self) -> dict[str, Any]:
        def _iso(value: datetime | None) -> str | None:
            return value.isoformat() if value else None

        return {
            "http_status": self.http_status,
            "upstream_status": self.upstream_status,
            "last_fetch_status": self.last_fetch_status,
            "last_fetch_at": _iso(self.last_fetch_at),
            "last_success_at": _iso(self.last_success_at),
            "next_attempt_at": _iso(self.next_attempt_at),
            "consecutive_failures": self.consecutive_failures,
            "give_up": self.give_up,
            "halted": self.halted,
            "fetch_in_progress": self.fetch_in_progress,
            "collection_deferred": self.collection_deferred,
            "cache_hours": self.cache_hours,
            "hours_truncated": self.hours_truncated,
        }


def parse_resource_headers(
    headers: Mapping[str, Any] | None,
    http_status: int | None = None,
) -> ProxyResourceState:
    """Parse the proxy's per-resource state headers."""
    status = _header(headers, "x-proxy-last-fetch-status")
    return ProxyResourceState(
        http_status=http_status,
        upstream_status=_int_header(headers, "x-proxy-upstream-status"),
        last_fetch_status=status.lower() if status else None,
        last_fetch_at=parse_iso_utc(_header(headers, "x-proxy-last-fetch-at")),
        last_success_at=parse_iso_utc(_header(headers, "x-proxy-last-success-at")),
        next_attempt_at=parse_iso_utc(_header(headers, "x-proxy-next-attempt-at")),
        consecutive_failures=_int_header(headers, "x-proxy-consecutive-failures"),
        give_up=_bool_header(headers, "x-proxy-give-up"),
        halted=_bool_header(headers, "x-proxy-halted"),
        fetch_in_progress=_bool_header(headers, "x-proxy-fetch-in-progress"),
        collection_deferred=_bool_header(headers, "x-proxy-collection-deferred"),
        cache_hours=_float_header(headers, "x-proxy-cache-hours"),
        hours_truncated=_bool_header(headers, "x-proxy-hours-truncated"),
    )


def _parse_cron_field(text: str, low: int, high: int) -> set[int] | None:
    """Parse one cron field into its allowed values (``None`` = any)."""
    text = text.strip()
    if text in ("*", "?"):
        return None
    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty cron list item")
        range_text, _, step_text = part.partition("/")
        step = int(step_text) if step_text else 1
        if step <= 0:
            raise ValueError("cron step must be positive")
        if range_text in ("*", "?"):
            start, end = low, high
        elif "-" in range_text:
            start_text, end_text = range_text.split("-", 1)
            start, end = int(start_text), int(end_text)
        else:
            start = int(range_text)
            end = high if step_text else start
        if start < low or end > high or start > end:
            raise ValueError("cron value out of range")
        values.update(range(start, end + 1, step))
    return values


def _cron_slots_for_day(expression: str, day: datetime) -> list[datetime]:
    """Return UTC datetimes on ``day`` matched by a five-field cron expression."""
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError("cron expression needs five fields")
    minutes = _parse_cron_field(fields[0], 0, 59)
    hours = _parse_cron_field(fields[1], 0, 23)
    days = _parse_cron_field(fields[2], 1, 31)
    months = _parse_cron_field(fields[3], 1, 12)
    weekdays = _parse_cron_field(fields[4], 0, 7)
    if weekdays is not None and 7 in weekdays:
        weekdays = (weekdays - {7}) | {0}

    if months is not None and day.month not in months:
        return []
    cron_weekday = (day.weekday() + 1) % 7  # cron: Sunday = 0
    day_match = days is None or day.day in days
    weekday_match = weekdays is None or cron_weekday in weekdays
    if days is not None and weekdays is not None:
        # Standard cron: when both are restricted, either may match.
        if not (day_match or weekday_match):
            return []
    elif not (day_match and weekday_match):
        return []

    midnight = day.replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        midnight + timedelta(hours=hour, minutes=minute)
        for hour in sorted(hours if hours is not None else range(24))
        for minute in sorted(minutes if minutes is not None else range(60))
    ]


def scheduled_collections(
    schedule: ProxySchedule,
    now_utc: datetime,
    days: int = 2,
) -> list[datetime]:
    """Return forecast collection times from today (UTC) for ``days`` days."""
    now_utc = now_utc.astimezone(timezone.utc)
    start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    slots: set[datetime] = set()
    for offset in range(days):
        day = start + timedelta(days=offset)
        for hour, minute in schedule.forecast_times_utc:
            slots.add(day + timedelta(hours=hour, minutes=minute))
        for expression in schedule.forecast_crons:
            try:
                slots.update(_cron_slots_for_day(expression, day))
            except ValueError:
                continue
    return sorted(slots)


def next_scheduled_read(schedule: ProxySchedule, now_utc: datetime) -> datetime | None:
    """Return when to read the proxy after its next forecast collection."""
    delay = timedelta(
        seconds=(
            schedule.poll_delay_seconds
            if schedule.poll_delay_seconds is not None and schedule.poll_delay_seconds >= 0
            else DEFAULT_POLL_DELAY_SECONDS
        )
    )
    now_utc = now_utc.astimezone(timezone.utc)
    for slot in scheduled_collections(schedule, now_utc):
        read_at = slot + delay
        if read_at > now_utc:
            return read_at
    return None


def next_poll_interval(
    schedule: ProxySchedule | None,
    states: list[ProxyResourceState],
    now_utc: datetime,
) -> timedelta:
    """Choose how long to wait before reading the proxy again.

    Follows the proxy's retry advice while a shared collection is retrying or
    in flight, otherwise reads just after the next scheduled collection. The
    result is clamped so PowerSync still checks in at least hourly.
    """
    now_utc = now_utc.astimezone(timezone.utc)
    schedule = schedule or ProxySchedule()
    delay_seconds = (
        schedule.poll_delay_seconds
        if schedule.poll_delay_seconds is not None and schedule.poll_delay_seconds >= 0
        else DEFAULT_POLL_DELAY_SECONDS
    )

    candidates: list[timedelta] = []
    if any(state.fetch_in_progress for state in states):
        candidates.append(IN_PROGRESS_POLL_INTERVAL)
    for state in states:
        if state.permanently_failed:
            continue
        if (
            state.last_fetch_status == STATUS_RETRYING or state.collection_deferred
        ) and state.next_attempt_at is not None:
            candidates.append(
                state.next_attempt_at + timedelta(seconds=delay_seconds) - now_utc
            )
        elif state.collection_deferred:
            candidates.append(IN_PROGRESS_POLL_INTERVAL)

    scheduled = next_scheduled_read(schedule, now_utc)
    if scheduled is not None:
        candidates.append(scheduled - now_utc)
    elif not candidates:
        candidates.append(UNSCHEDULED_POLL_INTERVAL)

    interval = min(candidates) if candidates else UNSCHEDULED_POLL_INTERVAL
    return max(MIN_POLL_INTERVAL, min(MAX_POLL_INTERVAL, interval))


def worst_state(states: list[ProxyResourceState]) -> ProxyResourceState | None:
    """Return the least healthy resource state for a combined summary."""
    if not states:
        return None

    def rank(state: ProxyResourceState) -> int:
        if state.permanently_failed:
            return 0
        if state.http_status in (401, 403):
            return 0
        if state.budget_exhausted:
            return 1
        if state.last_fetch_status in (STATUS_GIVE_UP, STATUS_RETRYING):
            return 2
        if state.last_fetch_status == STATUS_NOT_FETCHED or state.http_status == 503:
            return 3
        if state.healthy:
            return 5
        return 4

    return min(states, key=rank)


def describe_state(state: ProxyResourceState | None) -> str | None:
    """Return a short, user-facing explanation for an unhealthy state."""
    if state is None:
        return None
    if state.http_status in (401, 403):
        return "The proxy rejected the Solcast API key. Check the key matches the one the proxy uses."
    if state.http_status == 404:
        return "The proxy does not list this resource ID for the API key. Check the Solcast resource ID."
    if state.permanently_failed:
        return "The proxy stopped collecting this site after a permanent Solcast error. Check the proxy status page."
    if state.budget_exhausted:
        return "The proxy has used today's Solcast API quota. Cached forecasts are used until the quota resets."
    if state.last_fetch_status == STATUS_RETRYING:
        return "The proxy is retrying a failed Solcast collection. Cached forecasts are used meanwhile."
    if state.last_fetch_status == STATUS_GIVE_UP:
        return "The proxy's last Solcast collection failed. It will try again at the next scheduled time."
    if state.last_fetch_status == STATUS_NOT_FETCHED or state.http_status == 503:
        return "The proxy has not collected a forecast for this site yet. It will appear after the next scheduled collection."
    return None
